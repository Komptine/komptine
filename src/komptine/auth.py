"""Authentication for komptine -- login with session cookies, Basic Auth, and Bearer tokens."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import sqlite3
import tempfile
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Request
from starlette.routing import Match

from komptine.branding import display_name, session_cookie

# ---------------------------------------------------------------------------
# Password hashing (PBKDF2-SHA256, stdlib only)
# ---------------------------------------------------------------------------

_HASH_ITERATIONS = 600_000


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), _HASH_ITERATIONS)
    return f"pbkdf2:sha256:{_HASH_ITERATIONS}${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        header, salt, dk_hex = stored_hash.split("$")
        _, _, iterations_str = header.split(":")
        iterations = int(iterations_str)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations)
        return hmac.compare_digest(dk.hex(), dk_hex)
    except (ValueError, AttributeError):
        return False


# ---------------------------------------------------------------------------
# User store (JSON file)
#
# Format: {"username": {"password": "pbkdf2:...", "role": "superuser|user"}}
# Backward-compat: a bare string value is treated as superuser with that hash.
# ---------------------------------------------------------------------------


def _users_file_path() -> Path:
    return Path(os.environ.get("KOMPTINE_USERS_FILE", "users.json"))


def _normalize_entry(entry: str | dict) -> dict:
    """Normalize a user entry to the dict format."""
    if isinstance(entry, str):
        return {"password": entry, "role": "superuser"}
    return entry


def load_users(path: Path | None = None) -> dict[str, str]:
    """Load users file. Returns raw JSON (may contain dicts or strings).

    ``path`` defaults to the configured users file (``KOMPTINE_USERS_FILE``).
    """
    path = path or _users_file_path()
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_users(users: dict, path: Path | None = None) -> None:
    """Write the users file whole or not at all, readable by its owner alone.

    Through a temporary file beside it, then a rename: a crash or a second writer never
    leaves half a file, which would lock everyone out. Mode 0600 where the system has
    modes: the file holds the password hashes.
    """
    path = path or _users_file_path()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(users, f, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def get_user_role(username: str) -> str:
    """Return the role for a user ('superuser' or 'user'). Defaults to 'superuser'."""
    users = load_users()
    entry = users.get(username)
    if entry is None:
        return "user"
    return _normalize_entry(entry).get("role", "superuser")


# The roles komptine knows. Any other role in users.json -- a retired role
# included -- gets no access at all: login refuses it, and the
# auth middleware refuses its sessions, Basic credentials and API tokens before
# any other check. Without this, an unknown role would fall through every
# ``is_*`` test and be served as an ordinary 'user', API writes included. A new
# role takes a new name, as 'lecteur' did: reviving a retired
# name would re-admit a leftover user.
KNOWN_ROLES = frozenset({"superuser", "user", "fiscaliste", "lecteur"})


def has_known_role(username: str | None) -> bool:
    """Whether ``username`` exists in users.json with a role komptine knows.

    A legacy bare-hash entry is a superuser and a dict entry without a
    ``role`` key is a superuser (both as ``get_user_role``). A missing user,
    a malformed entry, a non-string role, or a role outside ``KNOWN_ROLES``
    is not known. Fail-closed: this never raises on a malformed entry.
    """
    if username is None:
        return False
    entry = load_users().get(username)
    if isinstance(entry, str):
        return True
    if not isinstance(entry, dict):
        return False
    role = entry.get("role", "superuser")
    return isinstance(role, str) and role in KNOWN_ROLES


def is_superuser(username: str | None) -> bool:
    """Check if a username has superuser privileges. None (auth disabled) = superuser."""
    if username is None:
        return True
    return get_user_role(username) == "superuser"


def is_fiscaliste(username: str | None) -> bool:
    """Check if a username has the 'fiscaliste' role (annual-accounts-only viewer)."""
    if username is None:
        return False
    return get_user_role(username) == "fiscaliste"


def is_lecteur(username: str | None) -> bool:
    """Check if a username has the 'lecteur' role: the read-only API reader of
    ``_API_LECTEUR_ROUTES``, with no dashboard page."""
    if username is None:
        return False
    return get_user_role(username) == "lecteur"


def authenticate_user(username: str, password: str) -> bool:
    """Authenticate a user against the JSON user store."""
    users = load_users()
    entry = users.get(username)
    if entry is None:
        hash_password("dummy-constant-time-guard")
        return False
    stored_hash = _normalize_entry(entry)["password"]
    return verify_password(password, stored_hash)


# ---------------------------------------------------------------------------
# Sessions (DB-backed, opaque tokens -- one row per login, listable/revocable)
#
# Formerly stateless HMAC-signed tokens: those could be neither listed nor
# revoked (a copied cookie stayed valid 30 days and a password change did not
# invalidate anything). The cookie now carries an opaque random token; only
# its SHA-256 hash is stored (same posture as api_tokens).
# ---------------------------------------------------------------------------

_SESSION_MAX_AGE = 30 * 24 * 3600  # 30 days

# Throttle for last_seen_at refreshes: steady-state request auth must stay a
# single SELECT (remote DB round trips ~85 ms), so the UPDATE is issued only
# when the stored last_seen_at is at least this stale.
_LAST_SEEN_REFRESH_SECONDS = 60


def create_session(
    conn: sqlite3.Connection,
    username: str,
    *,
    ip: str | None = None,
    user_agent: str | None = None,
) -> str:
    """Create a session row for a successful login. Returns the plaintext token.

    The plaintext goes into the cookie and is never stored -- only its hash.
    """
    plaintext = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO sessions (username, token_hash, expires_at, last_seen_at, ip, user_agent) "
        "VALUES (?, ?, datetime('now', ?), CURRENT_TIMESTAMP, ?, ?)",
        (username, _hash_token(plaintext), f"+{_SESSION_MAX_AGE} seconds", ip, user_agent),
    )
    conn.commit()
    return plaintext


def verify_session(conn: sqlite3.Connection, plaintext: str) -> str | None:
    """Validate a session cookie token. Returns username or None.

    Rejects revoked/expired sessions and sessions whose user no longer exists
    in the user store (mirrors validate_bearer_token). Refreshes last_seen_at
    on a throttle so the hot path stays a single SELECT.
    """
    row = conn.execute(
        "SELECT id, username, last_seen_at FROM sessions "
        "WHERE token_hash = ? AND revoked_at IS NULL AND expires_at > datetime('now')",
        (_hash_token(plaintext),),
    ).fetchone()
    if row is None:
        return None
    if row["username"] not in load_users():
        return None
    stale = row["last_seen_at"] is None
    if not stale:
        try:
            seen = datetime.strptime(row["last_seen_at"], "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
            stale = (datetime.now(timezone.utc) - seen).total_seconds() > _LAST_SEEN_REFRESH_SECONDS
        except ValueError:
            stale = True
    if stale:
        conn.execute(
            "UPDATE sessions SET last_seen_at = CURRENT_TIMESTAMP WHERE id = ?", (row["id"],)
        )
        conn.commit()
    return row["username"]


def get_session_id(conn: sqlite3.Connection, plaintext: str) -> int | None:
    """Resolve a cookie token to its active session row id (None if not live)."""
    row = conn.execute(
        "SELECT id FROM sessions "
        "WHERE token_hash = ? AND revoked_at IS NULL AND expires_at > datetime('now')",
        (_hash_token(plaintext),),
    ).fetchone()
    return row["id"] if row is not None else None


def revoke_session(
    conn: sqlite3.Connection, session_id: int, *, username: str | None = None
) -> None:
    """Revoke one session by id. With ``username``, enforce ownership (raise if not theirs)."""
    if username is None:
        row = conn.execute("SELECT id FROM sessions WHERE id = ?", (session_id,)).fetchone()
    else:
        row = conn.execute(
            "SELECT id FROM sessions WHERE id = ? AND username = ?", (session_id, username)
        ).fetchone()
    if row is None:
        raise ValueError(f"Session not found: {session_id}")
    conn.execute(
        "UPDATE sessions SET revoked_at = CURRENT_TIMESTAMP WHERE id = ? AND revoked_at IS NULL",
        (session_id,),
    )
    conn.commit()


def revoke_session_by_token(conn: sqlite3.Connection, plaintext: str) -> None:
    """Revoke the session behind a cookie token (logout). No error if absent."""
    conn.execute(
        "UPDATE sessions SET revoked_at = CURRENT_TIMESTAMP "
        "WHERE token_hash = ? AND revoked_at IS NULL",
        (_hash_token(plaintext),),
    )
    conn.commit()


def revoke_all_sessions(
    conn: sqlite3.Connection, username: str, *, except_id: int | None = None
) -> int:
    """Revoke every active session of ``username`` (optionally sparing one), and its unused links.

    Called on a password change or reset, on "sign out all other sessions", and
    when a user is removed: a new password must cut off anyone holding
    the old credential, and a login link not used yet is a session waiting to be
    opened, so it goes too (the session sparing ``except_id`` is a session, not a
    link). Returns the number of sessions revoked.

    The links go first, and both in one transaction where the connection has them:
    a link used meanwhile has either opened its session already, which the second
    statement revokes, or finds itself revoked, and :func:`sign_in_with_link` then
    revokes the session it opened. No link redeemed during a reset survives it.
    """
    conn.execute(
        f"UPDATE login_links SET revoked_at = CURRENT_TIMESTAMP WHERE username = ? AND {_UNUSED}",
        (username,),
    )
    if except_id is None:
        cursor = conn.execute(
            "UPDATE sessions SET revoked_at = CURRENT_TIMESTAMP "
            "WHERE username = ? AND revoked_at IS NULL",
            (username,),
        )
    else:
        cursor = conn.execute(
            "UPDATE sessions SET revoked_at = CURRENT_TIMESTAMP "
            "WHERE username = ? AND revoked_at IS NULL AND id != ?",
            (username, except_id),
        )
    revoked = cursor.rowcount
    conn.commit()
    return revoked


def revoke_user_tokens(conn: sqlite3.Connection, username: str) -> int:
    """Revoke every API token of ``username``; returns how many were still live.

    Called when the user leaves the users file: a token is refused while its user
    is absent, and would work again for whoever is added under the same name.
    """
    cursor = conn.execute(
        "UPDATE api_tokens SET revoked_at = CURRENT_TIMESTAMP "
        "WHERE username = ? AND revoked_at IS NULL",
        (username,),
    )
    conn.commit()
    return cursor.rowcount


def list_sessions(conn: sqlite3.Connection, username: str) -> list[dict]:
    """List the active (non-revoked, non-expired) sessions of ``username``."""
    rows = conn.execute(
        "SELECT id, created_at, last_seen_at, expires_at, ip, user_agent "
        "FROM sessions "
        "WHERE username = ? AND revoked_at IS NULL AND expires_at > datetime('now') "
        "ORDER BY COALESCE(last_seen_at, created_at) DESC",
        (username,),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "created_at": r["created_at"],
            "last_seen_at": r["last_seen_at"],
            "expires_at": r["expires_at"],
            "ip": r["ip"],
            "user_agent": r["user_agent"],
        }
        for r in rows
    ]


def active_credentials(conn: sqlite3.Connection, username: str) -> dict[str, list[dict]]:
    """What can still sign in as ``username``: its live sessions, API tokens and unused links.

    Read when a name is added to a users file (`komptine auth add-user`), which revokes
    none of them: they work wherever a users file holds the name, and the file written
    need not be the one the server reads.
    """
    return {
        "sessions": list_sessions(conn, username),
        "api_tokens": [t for t in list_tokens(conn, username) if t["revoked_at"] is None],
        "login_links": unused_login_links(conn, username),
    }


def set_password(username: str, new_password: str) -> None:
    """Set a user's password in the JSON user store, preserving the role.

    Callers must follow up with revoke_all_sessions() -- a password change
    that leaves old sessions or unused login links alive defeats its purpose.
    """
    users = load_users()
    if username not in users:
        raise ValueError(f"User not found: {username}")
    entry = _normalize_entry(users[username])
    entry["password"] = hash_password(new_password)
    users[username] = entry
    save_users(users)


# ---------------------------------------------------------------------------
# One-time login links
#
# `komptine serve` (local mode) and `komptine auth login-link` print a URL that signs
# its holder in once, without a password: the hand-over to a human who never
# chose one. Only the token's SHA-256 hash is stored, as for sessions; a link is
# consumed by its first use and expires unused.
# ---------------------------------------------------------------------------

LOGIN_LINK_PATH = "/login/link/"
LOGIN_LINK_MAX_HOURS = 30 * 24

#: A login link that can still sign someone in: not used, not revoked, not expired.
_UNUSED = "used_at IS NULL AND revoked_at IS NULL AND expires_at > datetime('now')"

#: The address `komptine serve` binds, which it records for the app it starts: the
#: plain-http allowances of local mode hold only on this computer's loopback.
SERVE_HOST_ENV = "KOMPTINE_SERVE_HOST"

#: The host names a local server admits when ``KOMPTINE_ALLOWED_HOSTS`` names none.
LOCAL_ALLOWED_HOSTS = "127.0.0.1,localhost"


def is_loopback_host(host: str | None) -> bool:
    """Whether ``host`` is this computer's loopback: ``localhost``, 127.0.0.0/8 or ``::1``.

    Only a server bound there, and reached by such names only
    (:func:`reachable_on_loopback_only`), is out of reach of other computers, so only
    it may set a session cookie without ``Secure`` or print a login link on its
    output. An empty or unknown value is not loopback.
    """
    name = (host or "").strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def local_allowed_hosts() -> list[str]:
    """The host names a local server admits: ``KOMPTINE_ALLOWED_HOSTS``, else the loopback's."""
    raw = os.environ.get("KOMPTINE_ALLOWED_HOSTS", LOCAL_ALLOWED_HOSTS)
    return [name.strip() for name in raw.split(",") if name.strip()]


def reachable_on_loopback_only(bind_host: str | None, allowed_hosts: list[str]) -> bool:
    """Whether a server bound to ``bind_host`` and admitting ``allowed_hosts`` answers this
    computer alone: a loopback bind, and loopback names only.

    A dashboard served to other computers through a reverse proxy (HTTPS, a tunnel) to
    127.0.0.1 is reached under the proxy's public name, which ``KOMPTINE_ALLOWED_HOSTS`` must
    admit; that name, or a wildcard, says it is reached from elsewhere.
    """
    return is_loopback_host(bind_host) and all(is_loopback_host(name) for name in allowed_hosts)


def issue_login_link(conn: sqlite3.Connection, username: str, *, hours: int) -> str:
    """Create a one-time login link for ``username``. Returns the plaintext token.

    Refused for a user the users file does not hold, for a role komptine does not
    know, and for a lifetime outside 1 hour to 30 days.
    """
    if username not in load_users():
        raise ValueError(f"User not found: {username}")
    if not has_known_role(username):
        raise ValueError(f"User {username} has a role {display_name()} does not know")
    if not 1 <= hours <= LOGIN_LINK_MAX_HOURS:
        raise ValueError(f"A login link lives 1 to {LOGIN_LINK_MAX_HOURS} hours, not {hours}")
    plaintext = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO login_links (username, token_hash, expires_at) "
        "VALUES (?, ?, datetime('now', ?))",
        (username, _hash_token(plaintext), f"+{hours} hours"),
    )
    conn.commit()
    return plaintext


def sign_in_with_link(
    conn: sqlite3.Connection, plaintext: str, *, ip: str | None, user_agent: str | None
) -> str | None:
    """Sign in with a login link: the token of the session it opens, or None.

    None when the link is unknown, already used, revoked or expired, or when its
    user has since left the users file or holds a role komptine does not know (the
    link is consumed all the same).

    The session is opened first, then the link consumed by one UPDATE that finds it
    still unused — else the session just opened is revoked: two clicks never both
    sign in, and a reset (:func:`revoke_all_sessions`, which revokes the links
    before the sessions) either finds the session or has revoked the link first.
    Consuming the link before opening the session left a gap a reset could fall
    into: the link already used, its session not yet written.
    """
    token_hash = _hash_token(plaintext)
    row = conn.execute(
        f"SELECT username FROM login_links WHERE token_hash = ? AND {_UNUSED}", (token_hash,)
    ).fetchone()
    if row is None:
        return None
    username = row["username"]
    session = (
        create_session(conn, username, ip=ip, user_agent=user_agent)
        if username in load_users() and has_known_role(username)
        else None
    )
    cursor = conn.execute(
        f"UPDATE login_links SET used_at = CURRENT_TIMESTAMP, used_ip = ? "
        f"WHERE token_hash = ? AND {_UNUSED}",
        (ip, token_hash),
    )
    consumed = cursor.rowcount == 1
    conn.commit()
    if not consumed and session is not None:
        revoke_session_by_token(conn, session)
    return session if consumed else None


def unused_login_links(conn: sqlite3.Connection, username: str | None = None) -> list[dict]:
    """The login links that can still sign someone in, of ``username`` or of every user."""
    if username is None:
        where, params = _UNUSED, ()
    else:
        where, params = f"{_UNUSED} AND username = ?", (username,)
    rows = conn.execute(
        f"SELECT id, username, created_at, expires_at FROM login_links WHERE {where} ORDER BY id",
        params,
    ).fetchall()
    return [
        {
            "id": r["id"],
            "username": r["username"],
            "created_at": r["created_at"],
            "expires_at": r["expires_at"],
        }
        for r in rows
    ]


def revoke_login_links(
    conn: sqlite3.Connection, *, holder: str | None, username: str, reason: str
) -> list[dict]:
    """Revoke the unused login links of ``holder`` (every user's when None); audited.

    ``username`` is who revokes them and ``reason`` why, both required. Returns the
    links revoked (none is an answer too, and is recorded as one). A revoked link is
    kept, with its ``revoked_at``, and never signs anyone in.
    """
    from komptine.audit import log_audit, require_audit_identity

    who, why = require_audit_identity("revoke_login_links", username=username, reason=reason)
    links = unused_login_links(conn, holder)
    ids = [link["id"] for link in links]
    if ids:
        conn.execute(
            f"UPDATE login_links SET revoked_at = CURRENT_TIMESTAMP "
            f"WHERE id IN ({','.join('?' * len(ids))}) AND {_UNUSED}",
            ids,
        )
    log_audit(
        conn,
        who,
        "revoke",
        "login_links",
        holder or "*",
        {"revoked": {"old": None, "new": ids}, "reason": why},
    )
    conn.commit()
    return links


# ---------------------------------------------------------------------------
# Auth check: returns username or None
# ---------------------------------------------------------------------------


def basic_auth_enabled() -> bool:
    """Whether HTTP Basic credentials are accepted: only when ``KOMPTINE_BASIC_AUTH=1``.

    Off by default.  The dashboard signs in through its form, which is rate
    limited, and integrations use Bearer tokens.  A Basic header is the password
    itself on every request: it can be guessed without the form's limit, and a
    browser that meets a Basic challenge keeps replaying the password after
    logout, with no session to revoke.
    """
    return os.environ.get("KOMPTINE_BASIC_AUTH", "0") == "1"


def _check_basic_auth(request: Request) -> str | None:
    if not basic_auth_enabled():
        return None
    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("basic "):
        return None
    try:
        decoded = base64.b64decode(auth_header[6:]).decode("utf-8")
        username, password = decoded.split(":", 1)
        if authenticate_user(username, password):
            return username
    except Exception:
        pass
    return None


def _check_session_cookie(request: Request, conn: sqlite3.Connection | None = None) -> str | None:
    token = request.cookies.get(session_cookie())
    if not token:
        return None
    if conn is not None:
        return verify_session(conn, token)
    # Stray call sites without a connection (e.g. the root redirect on a
    # public path): open one just for the lookup.
    from komptine.db import get_connection

    tmp = get_connection()
    try:
        return verify_session(tmp, token)
    finally:
        tmp.close()


def _check_bearer_token(request: Request, conn: sqlite3.Connection | None) -> str | None:
    """Check Authorization: Bearer header against api_tokens table."""
    if conn is None:
        return None
    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer "):
        return None
    plaintext = auth_header[7:]
    return validate_bearer_token(conn, plaintext)


def get_authenticated_user(request: Request, conn: sqlite3.Connection | None = None) -> str | None:
    """Returns username from session cookie, Bearer token, or Basic auth when enabled.

    The auth middleware verifies the credential once per request (a DB lookup
    for session cookies) and caches the result on ``request.state.auth_user``;
    downstream calls (require_authenticated_user, _base_context, ...) reuse it
    here instead of re-querying -- sessions are stateful, so every uncached
    check would cost a remote round trip.
    """
    cached = getattr(request.state, "auth_user", None)
    if cached is not None:
        return cached
    return (
        _check_session_cookie(request, conn)
        or _check_basic_auth(request)
        or _check_bearer_token(request, conn)
    )


def require_authenticated_user(request: Request) -> str:
    """Return the authenticated username, raising if auth is enabled but no user is found.

    When auth is disabled (dev/test), returns 'system' — the only case where
    a non-user-attributed action is acceptable.
    """
    user = get_authenticated_user(request)
    if user is not None:
        return user
    if not auth_enabled():
        return "system"
    raise ValueError("Authentication required but no user found")


# ---------------------------------------------------------------------------
# API token management (tokens stored in SQLite, users in JSON)
# ---------------------------------------------------------------------------


def _hash_token(plaintext: str) -> str:
    """SHA-256 hash of a token for storage."""
    return hashlib.sha256(plaintext.encode()).hexdigest()


def issue_token(conn: sqlite3.Connection, username: str, label: str) -> tuple[dict, str]:
    """Issue a new API token. Returns (token_record, plaintext).

    The plaintext is shown once -- only the SHA-256 hash is stored.
    """
    users = load_users()
    if username not in users:
        raise ValueError(f"User not found: {username}")
    if not label or not label.strip():
        raise ValueError("Label must not be empty")
    plaintext = secrets.token_urlsafe(32)
    token_hash = _hash_token(plaintext)
    cursor = conn.execute(
        "INSERT INTO api_tokens (username, label, token_hash) VALUES (?, ?, ?)",
        (username.strip(), label.strip(), token_hash),
    )
    conn.commit()
    return {
        "id": cursor.lastrowid,
        "username": username,
        "label": label.strip(),
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "last_used_at": None,
        "revoked_at": None,
    }, plaintext


def validate_bearer_token(conn: sqlite3.Connection, plaintext: str) -> str | None:
    """Validate a Bearer token. Returns username or None."""
    token_hash = _hash_token(plaintext)
    row = conn.execute(
        "SELECT id, username FROM api_tokens WHERE token_hash = ? AND revoked_at IS NULL",
        (token_hash,),
    ).fetchone()
    if row is None:
        return None
    users = load_users()
    if row["username"] not in users:
        return None
    conn.execute(
        "UPDATE api_tokens SET last_used_at = CURRENT_TIMESTAMP WHERE id = ?",
        (row["id"],),
    )
    conn.commit()
    return row["username"]


def revoke_token(conn: sqlite3.Connection, token_id: int, *, username: str | None = None) -> None:
    """Revoke an API token by ID. With ``username``, enforce ownership (raise if not theirs)."""
    if username is None:
        row = conn.execute("SELECT id FROM api_tokens WHERE id = ?", (token_id,)).fetchone()
    else:
        row = conn.execute(
            "SELECT id FROM api_tokens WHERE id = ? AND username = ?", (token_id, username)
        ).fetchone()
    if row is None:
        raise ValueError(f"Token not found: {token_id}")
    conn.execute(
        "UPDATE api_tokens SET revoked_at = CURRENT_TIMESTAMP WHERE id = ?",
        (token_id,),
    )
    conn.commit()


def list_tokens(conn: sqlite3.Connection, username: str | None = None) -> list[dict]:
    """List API tokens, optionally filtered by username."""
    if username is not None:
        rows = conn.execute(
            "SELECT id, username, label, created_at, last_used_at, revoked_at "
            "FROM api_tokens WHERE username = ? ORDER BY id",
            (username,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, username, label, created_at, last_used_at, revoked_at "
            "FROM api_tokens ORDER BY id"
        ).fetchall()
    return [
        {
            "id": r["id"],
            "username": r["username"],
            "label": r["label"],
            "created_at": r["created_at"],
            "last_used_at": r["last_used_at"],
            "revoked_at": r["revoked_at"],
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Auth enabled check
# ---------------------------------------------------------------------------


def auth_enabled() -> bool:
    """Whether requests must authenticate.

    ``KOMPTINE_AUTH=0`` turns auth off explicitly.  With users in the users file it
    is on.  With no user at all it fails closed when ``KOMPTINE_AUTH=1`` says auth
    is required (a server): every request is refused, rather than every caller
    becoming a superuser because the file went missing or empty.  Only a
    process that was never told auth is required (a dev or test setup) runs
    open without users.
    """
    flag = os.environ.get("KOMPTINE_AUTH")
    if flag == "0":
        return False
    if load_users():
        return True
    return flag == "1"


def keep_auth_on() -> None:
    """Pin ``KOMPTINE_AUTH=1`` for this process when it starts with users.

    :func:`auth_enabled` reads the users file on every request: without the flag, a server
    whose users file later went missing or empty would let every caller in as a superuser.
    Pinned, every request is refused instead. ``KOMPTINE_AUTH=0``,
    an open development server, is left as it is.
    """
    if os.environ.get("KOMPTINE_AUTH") != "0" and load_users():
        os.environ["KOMPTINE_AUTH"] = "1"


# ---------------------------------------------------------------------------
# Paths that don't require authentication
# ---------------------------------------------------------------------------

PUBLIC_PATHS = {"/", "/health", "/login", "/logout"}


def is_public_path(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(("/static/", LOGIN_LINK_PATH))


# ---------------------------------------------------------------------------
# Role-based dashboard authorization
# ---------------------------------------------------------------------------

# Dashboard path prefixes accessible to normal (non-superuser) users.
_NORMAL_USER_PREFIXES = (
    "/dashboard/explications",
    "/dashboard/documents",
    "/dashboard/document/",
    "/dashboard/entities",
    "/dashboard/entity/",
    "/dashboard/bank",
    "/dashboard/feedback",
    "/dashboard/matching",
    # Standing document-coverage page (+ its /dashboard/coverage.xlsx export).
    "/dashboard/coverage",
    # Form 275F tax-haven-payments declaration (+ its .xlsx export).
    "/dashboard/form-275f",
    # Relevé 275U (déduction pour investissement).
    "/dashboard/form-275u",
    # Self-service account page: change own password, list/revoke own sessions.
    "/dashboard/account",
    # Fixed-asset register — READ-ONLY for normal users.  The prefix also
    # covers the three write POSTs (/register, /rename, /deregister), which
    # are therefore gated in-route on ``is_superuser`` (dashboard.py); the
    # template likewise renders their forms for superusers only.
    "/dashboard/fixed-assets",
    # The tax advice of the year (« Conseil fiscal »).
    "/dashboard/tax-advice",
)

# Exact dashboard paths accessible to the 'fiscaliste' role (annual-accounts viewer).
# Matched exactly (not by prefix) so that e.g. /dashboard/pnl-by-entity and the
# /dashboard/ledger/{code} drill-downs remain blocked.
_FISCALISTE_ALLOWED_PATHS = frozenset(
    {
        "/dashboard/pnl-by-year",
        "/dashboard/pnl",
        "/dashboard/balance-sheet",
    }
)


def is_dashboard_allowed(path: str, username: str | None) -> bool:
    """Check if a user may access a given dashboard path."""
    if not path.startswith("/dashboard"):
        return True
    if is_superuser(username):
        return True
    # 'lecteur' reads the API only: no page, not even the root redirect.
    if is_lecteur(username):
        return False
    # /dashboard/ root redirects — allow it (it redirects to explications or
    # pnl, which will be caught on the next request)
    if path == "/dashboard/" or path == "/dashboard":
        return True
    if is_fiscaliste(username):
        return path in _FISCALISTE_ALLOWED_PATHS
    return any(path.startswith(prefix) for prefix in _NORMAL_USER_PREFIXES)


# ---------------------------------------------------------------------------
# Role-based JSON API authorization
#
# ``is_dashboard_allowed`` judges /dashboard pages only.  Every other route --
# the JSON API, the exports, the file downloads, the API docs -- is judged by
# the tables below, so the read-only 'fiscaliste' viewer and the ordinary 'user'
# cannot reach through the API what their dashboard keeps from them.
#
# Each route is filed, as "METHOD /path-template" exactly as FastAPI registers
# it, under the least-privileged role that may call it.  On the API the roles
# nest: 'fiscaliste' < 'user' < 'superuser'.  The superuser calls every route and is
# never looked up.  A request is judged by the route the
# router will dispatch it to (``dispatched_route_template``), never by a
# filed template its path happens to fit.  A route missing from the tables is
# refused to 'user' and 'fiscaliste': a new endpoint stays closed to them until it is
# filed here, and tests/test_api_role_matrix.py fails until it is.  Every PR
# that adds a route files it here in the same commit.
# ---------------------------------------------------------------------------

# 'fiscaliste': the read-only annual-accounts viewer.  Its three dashboard pages
# (balance sheet, P&L, P&L by year) render server-side; on the API it reads the
# balance sheet and downloads the two exports those pages link to.  The JSON
# P&L is not fiscaliste's: its ``tax_details`` carry the texts of the recorded BizTax
# decisions (the loss-deduction block's basis and reference, the libéralités
# attest, the art. 218 exemption basis), which no fiscaliste page shows.
_API_FISCALISTE_ROUTES = frozenset(
    {
        "GET /reports/balance-sheet",
        "GET /export/balance-sheet.xlsx",
        "GET /export/pnl.xlsx",
    }
)

# 'user': the bookkeeper.  It reads every API route, as it always could, and
# writes in the domains its dashboard pages cover: documents and the files
# behind them, bank transactions, matching, entities and booking rules, the
# entry page's document links, feedback, its own API tokens (ownership
# enforced in the token routes), and the tax advice of the year (« Conseil
# fiscal », a user page).  Inside these routes a few fields stay the
# superuser's and are refused in-route: ``vat_lines`` on PATCH
# /documents/{doc_id} and POST /documents/{doc_id}/apply-reparse, ``force``
# on PATCH /bank/transactions/{tx_id}.
_API_USER_ROUTES = frozenset(
    {
        # -- Reads -----------------------------------------------------------
        "GET /docs",
        "GET /docs/oauth2-redirect",
        "GET /openapi.json",
        "GET /redoc",
        "GET /guide",
        "GET /companies",
        "GET /company-info/{key}",
        "GET /auth/tokens",
        "GET /audit",
        "GET /audit-log/{entity_type}/{entity_id}",
        "GET /doctor",
        "GET /accounts",
        "GET /accounts/{code}",
        "GET /documents",
        "GET /documents/parsing-prompt",
        "GET /documents/{doc_id}",
        "GET /documents/{doc_id}/file",
        "GET /documents/{doc_id}/notes",
        "GET /documents/{doc_id}/parse-history",
        "GET /files",
        "GET /files/hashes",
        "GET /files/unparsed",
        "GET /files/{file_id}",
        "GET /files/{file_id}/parse-data",
        "GET /bank/accounts",
        "GET /bank/transactions",
        "GET /bank/transactions/{tx_id}",
        "GET /bank/transactions/{tx_id}/implied-vat",
        "GET /bank/transactions/{tx_id}/notes",
        "GET /bank/transactions/{tx_id}/offsets",
        "GET /match/audit",
        "GET /match/matchable-entities",
        "GET /match/report",
        "GET /match/unmatched-by-entity",
        "GET /entities",
        "GET /entities/categories",
        "GET /entities/export",
        "GET /entities/iban-conflicts",
        "GET /entities/structured-comm-conflicts",
        "GET /entities/{entity_id}",
        "GET /entities/{entity_id}/aliases",
        "GET /entities/{entity_id}/ibans",
        "GET /entities/{entity_id}/vat-numbers",
        "GET /rules",
        "GET /rules/audit",
        "GET /journal/entries",
        "GET /journal/entries/{entry_id}",
        "GET /journal/entries/{entry_id}/linked-documents",
        "GET /reports/dna",
        "GET /reports/ledger/{account_code}",
        "GET /reports/pnl",
        "GET /reports/pnl-by-entity",
        "GET /reports/trial-balance",
        "GET /export/bank.xlsx",
        "GET /export/entities.xlsx",
        "GET /export/fiches.xml",
        "GET /export/journal.xlsx",
        "GET /export/ledger.xlsx",
        "GET /export/ledger/{account_code}.xlsx",
        "GET /export/releve-325-50.xlsx",
        "GET /export/saft.xml",
        "GET /export/trial-balance.xlsx",
        "GET /export/workbook.xlsx",
        "GET /export/workbook.zip",
        "GET /vat/accrual-comparison",
        "GET /vat/reconcile",
        "GET /vat/reconcile-summary",
        "GET /vat/return",
        "GET /vat/filing-mode",
        "GET /vat/prepare",
        "GET /vat/export.xml",
        "GET /vat/client-listing",
        "GET /vat/client-listing.xml",
        "GET /vat/intra-listing",
        "GET /vat/intra-listing.xml",
        "GET /fiscal-periods/filing-status",
        "GET /fiscal-periods/integrity-check",
        "GET /fiscal-periods/readiness-check",
        "GET /fiscal-periods/snapshots",
        "GET /bnb/debt-maturity",
        "GET /bnb/status",
        "GET /biztax/filing-data",
        "GET /biztax/fill-sheet",
        "GET /biztax/return",
        "GET /biztax/facts",
        "GET /tax-advice/{year}",
        "GET /accruals",
        "GET /accruals/audit",
        "GET /wage-reconciliation",
        "GET /wage-redistribution",
        "GET /fixed-assets",
        "GET /fixed-assets/pending",
        "GET /fixed-assets/{asset_id}",
        "GET /vehicles",
        "GET /vehicles/dna",
        "GET /vehicles/{vehicle_id}",
        "GET /vehicles/{vehicle_id}/assets",
        "GET /vehicles/{vehicle_id}/expense-accounts",
        "GET /positions",
        "GET /positions/carrying",
        "GET /positions/{position_id}",
        "GET /fx/rates",
        "GET /intercompany/mappings",
        "GET /intercompany/reconcile",
        # -- Writes: own API tokens, feedback --------------------------------
        "POST /auth/tokens",
        "DELETE /auth/tokens/{token_id}",
        "POST /issues",
        # -- Writes: documents and the files behind them ---------------------
        "POST /documents",
        "POST /documents/import",
        "POST /documents/parse",
        "POST /documents/detect-duplicates",
        "POST /documents/dedup-void",
        "PATCH /documents/{doc_id}",
        "POST /documents/{doc_id}/void",
        "POST /documents/{doc_id}/unvoid",
        "POST /documents/{doc_id}/mark-duplicate",
        "POST /documents/{doc_id}/reparse",
        "POST /documents/{doc_id}/apply-reparse",
        "POST /documents/{doc_id}/notes",
        "POST /documents/{doc_id}/file",
        "POST /files",
        "POST /files/{file_id}/parse",
        "POST /files/{file_id}/parse-and-create",
        # -- Writes: bank transactions ---------------------------------------
        "POST /bank/import",
        "PATCH /bank/transactions/{tx_id}",
        "POST /bank/transactions/{tx_id}/book",
        "DELETE /bank/transactions/{tx_id}/book",
        "PUT /bank/transactions/{tx_id}/rebook",
        "PUT /bank/transactions/{tx_id}/lock",
        "POST /bank/transactions/{tx_id}/notes",
        "PUT /bank/transactions/{tx_id}/implied-vat",
        "DELETE /bank/transactions/{tx_id}/implied-vat",
        "POST /bank/transactions/{tx_id}/offset",
        "DELETE /bank/offsets/{offset_id}",
        "POST /bank/bulk-book",
        "POST /bank/bulk-lock",
        "POST /bank/bulk-rebook",
        "POST /journal/auto-book-bank-to-account",
        # -- Writes: a document linked to an OD entry (the entry page's Link /
        #    Unlink, both audited) ------------------------------------------
        "POST /journal/entries/{entry_id}/link-document",
        "DELETE /journal/entries/{entry_id}/link-document/{document_id}",
        # -- Writes: matching ------------------------------------------------
        "POST /match/auto",
        "POST /match/auto-stream",
        "POST /match/manual",
        "POST /match/apply-selected",
        "DELETE /match/allocation/{allocation_id}",
        # -- Writes: entities and booking rules ------------------------------
        "POST /entities",
        "POST /entities/aggregate",
        "POST /entities/recheck-links",
        "POST /entities/apply-recheck-selection",
        "POST /entities/bulk-delete",
        "PUT /entities/{entity_id}",
        "PATCH /entities/{entity_id}",
        "DELETE /entities/{entity_id}",
        "POST /entities/{entity_id}/aliases",
        "DELETE /entities/aliases/{alias_id}",
        "POST /entities/{entity_id}/ibans",
        "DELETE /entities/ibans/{iban_id}",
        "POST /entities/{entity_id}/vat-numbers",
        "DELETE /entities/vat-numbers/{vat_number_id}",
        "POST /entities/{entity_id}/map-name",
        "POST /entities/{entity_id}/merge",
        "POST /rules",
        "PATCH /rules/{rule_id}",
        "DELETE /rules/{rule_id}",
        # -- Writes: the tax advice of the year (« Conseil fiscal », a user page;
        #    refused to the fiscaliste in-route, audited with the earlier text) -----
        "PUT /tax-advice/{year}",
    }
)

# Superuser only: the writes whose dashboard pages are the superuser's (chart
# of accounts, company settings, journal, VAT, year-end and the filings,
# BizTax, BNB, fixed-asset register, vehicles, positions, FX, intercompany),
# and inside the user's own domains the actions no user page offers: VAT lines
# typed by hand (the document page's superuser-only edit form), the stored-file
# pool (skip / notes / page counts, a superuser page), the hard deletion of a
# stored file (no page offers it, and a pièce justificative cannot come back),
# the bank-account register (it creates and removes 55xx accounts), and the
# cross-company entity import (bulk entities, IBANs and booking rules, with no
# username and no audit row; no page offers it).
_API_SUPERUSER_ROUTES = frozenset(
    {
        "PUT /company-info/{key}",
        "POST /accounts",
        "POST /accounts/seed",
        "PUT /documents/{doc_id}/vat-lines",
        "DELETE /documents/{doc_id}/file",
        "PATCH /files/{file_id}",
        "DELETE /files/{file_id}",
        "POST /files/backfill-page-counts",
        "POST /bank/accounts",
        "PATCH /bank/accounts/{iban}",
        "DELETE /bank/accounts/{iban}",
        "POST /entities/import",
        "POST /journal/entries",
        "PUT /journal/entries/{entry_id}",
        "DELETE /journal/entries/{entry_id}",
        "POST /journal/recalculate-vat",
        "POST /opening/import",
        "POST /vat/submission",
        "PATCH /vat/submission/{year}/{period}",
        "POST /vat/submissions/import-csv",
        "POST /vat/filing-mode",
        "POST /vat/filing-mode/end",
        "DELETE /vat/filing-mode",
        "POST /vat/filings",
        "POST /vat/regularisations",
        "DELETE /vat/regularisations/{regularisation_id}",
        "POST /fiscal-periods/close-year",
        "POST /fiscal-periods/reopen-year",
        "POST /fiscal-periods/integrity-waiver",
        "DELETE /fiscal-periods/integrity-waiver/{waiver_id}",
        "POST /fiscal-periods/bnb/mark-filed",
        "POST /fiscal-periods/bnb/mark-unfiled",
        "POST /fiscal-periods/biztax/mark-filed",
        "POST /fiscal-periods/biztax/mark-unfiled",
        "PUT /bnb/debt-maturity",
        "PUT /biztax/filing-data/{section}",
        "POST /accruals",
        "DELETE /accruals/{accrual_id}",
        "POST /wage-redistribution",
        "DELETE /wage-redistribution/{year}",
        "POST /wage-reconciliation/waiver",
        "DELETE /wage-reconciliation/waiver/{waiver_id}",
        "POST /wage-reconciliation/no-payroll",
        "DELETE /wage-reconciliation/no-payroll/{year}",
        "POST /fixed-assets",
        "POST /fixed-assets/from-booking",
        "POST /fixed-assets/import-csv",
        "PATCH /fixed-assets/{asset_id}",
        "PUT /fixed-assets/{asset_id}/disposal-proceeds",
        "POST /fixed-assets/{asset_id}/void",
        "POST /vehicles",
        "PATCH /vehicles/{vehicle_id}",
        "DELETE /vehicles/{vehicle_id}",
        "POST /vehicles/{vehicle_id}/assets",
        "DELETE /vehicles/{vehicle_id}/assets/{asset_id}",
        "POST /vehicles/{vehicle_id}/expense-accounts",
        "DELETE /vehicles/{vehicle_id}/expense-accounts/{account_code}",
        "POST /positions",
        "PATCH /positions/{position_id}",
        "POST /positions/{position_id}/void",
        "POST /positions/{position_id}/close",
        "POST /fx/rates/seed",
        "POST /intercompany/mappings",
        "DELETE /intercompany/mappings/{local_code}/{remote_code}",
    }
)

# 'lecteur': a read-only API reader for an external assistant. Not
# in the nesting above: a default-deny list of its own, these 20 reads and
# nothing else -- no write, no route that runs a model, no statement, no tax
# computation, and of VAT only the reads (a return, its reconciliation,
# the filing mode, a prepared return): no VAT listing, submission or filing, no
# export, no token route, no dashboard page. Deliberately
# minimal: a route outside it answers 403 by design. Widening it is one line
# here plus its copy in tests/test_api_role_matrix.py, by a pull request the
# maintainer approves. Its token is issued by a superuser (`komptine token issue`).
_API_LECTEUR_ROUTES = frozenset(
    {
        "GET /entities",
        "GET /entities/{entity_id}",
        "GET /bank/transactions",
        "GET /bank/transactions/{tx_id}",
        "GET /reports/pnl-by-entity",
        "GET /journal/entries",
        "GET /journal/entries/{entry_id}",
        "GET /reports/ledger/{account_code}",
        "GET /accounts",
        "GET /documents",
        "GET /documents/{doc_id}",
        "GET /documents/{doc_id}/parse-history",
        "GET /documents/{doc_id}/file",
        "GET /files/hashes",
        # VAT returns and whether they were filed; an entry's linked documents.
        "GET /vat/return",
        "GET /vat/reconcile",
        "GET /vat/reconcile-summary",
        "GET /vat/filing-mode",
        "GET /vat/prepare",
        "GET /journal/entries/{entry_id}/linked-documents",
    }
)

_API_ROLE_RANK = {"fiscaliste": 0, "user": 1, "superuser": 2}

# "METHOD /template" -> least role.  Built in rank order, so a route filed
# twice keeps its most restrictive filing; tests/test_api_role_matrix.py
# refuses the duplicate itself.
_API_ROUTE_ROLES = {
    route: role
    for role, routes in (
        ("fiscaliste", _API_FISCALISTE_ROUTES),
        ("user", _API_USER_ROUTES),
        ("superuser", _API_SUPERUSER_ROUTES),
    )
    for route in routes
}


def api_route_least_role(method: str, template: str) -> str | None:
    """The least-privileged role filed for the route ``method template``; None if unfiled.

    ``template`` is a route's path template as registered
    (``/documents/{doc_id}``) -- what ``dispatched_route_template`` resolves a
    request to -- never a request path: ``/entities/purge-all`` is its own
    route, not an ``/entities/{entity_id}``.  HEAD is judged as GET.
    """
    method = method.upper()
    if method == "HEAD":
        method = "GET"
    return _API_ROUTE_ROLES.get(f"{method} {template}")


try:  # FastAPI keeps each include_router as one lazy object in app.routes
    from fastapi.routing import iter_route_contexts as _route_contexts
except ImportError:  # an older FastAPI copies the included routes into app.routes

    def _route_contexts(routes: Iterable) -> Iterable:
        return iter(routes)


def dispatch_order(routes: Iterable) -> list:
    """Every route the router can hand a request to, in the order it tries them.

    FastAPI 0.139 stores each ``include_router`` as one ``_IncludedRouter`` in
    ``app.routes``; FastAPI's own ``iter_route_contexts`` (the walk its
    OpenAPI schema uses) yields the included routes in its place, the include
    prefix applied, nested includes included.  Each item answers ``matches``
    like the route the router dispatches to; read its template and methods
    with ``route_template`` / ``route_methods``.
    """
    return list(_route_contexts(routes))


def _dispatched_form(route):
    # A plain Starlette route (or Mount) inside an included router is rebuilt
    # under the include prefix as ``starlette_route``; an API route's context
    # carries the prefixed path itself.
    return getattr(route, "starlette_route", None) or route


def route_template(route) -> str:
    """The path template of a ``dispatch_order`` item, include prefix applied."""
    return _dispatched_form(route).path


def route_methods(route) -> frozenset[str]:
    """The methods of a ``dispatch_order`` item (empty for a Mount)."""
    return frozenset(getattr(_dispatched_form(route), "methods", None) or ())


def dispatched_route_template(routes: Iterable, scope: dict) -> str | None:
    """The template of the route the router will dispatch this request to.

    Resolved the way the router resolves it: the routes in order, each one's
    own ``matches``, the first FULL match (path and method) wins.  None when
    no route matches FULL -- then no handler runs: the router answers 405
    (the path exists under another method), redirects to the trailing-slash
    variant, or answers 404.  Matching runs on a copy of the scope, so the
    request the router receives is untouched.
    """
    probe = {**scope, "fastapi": dict(scope.get("fastapi") or {})}
    for route in _route_contexts(routes):
        match, _child_scope = route.matches(probe)
        if match == Match.FULL:
            return route_template(route)
    return None


def is_api_allowed(method: str, template: str, username: str | None) -> bool:
    """Whether ``username`` may call the non-dashboard route ``method template``.

    ``template`` is the route the request is dispatched to
    (``dispatched_route_template``).  The superuser may call every
    route (None = auth disabled = superuser).  'user' and 'fiscaliste' may call what
    the tables above grant their role, and nothing else: a route the tables do
    not file is refused.  'lecteur' may call exactly ``_API_LECTEUR_ROUTES`` (HEAD
    as GET).  Any other role, and a user missing from users.json, are answered
    False.
    """
    if username is None:
        return True
    if not has_known_role(username):
        return False
    role = get_user_role(username)
    if role == "superuser":
        return True
    if role == "lecteur":
        method = "GET" if method.upper() == "HEAD" else method.upper()
        return f"{method} {template}" in _API_LECTEUR_ROUTES
    if role not in ("user", "fiscaliste"):
        return False
    least = api_route_least_role(method, template)
    return least is not None and _API_ROLE_RANK[role] >= _API_ROLE_RANK[least]
