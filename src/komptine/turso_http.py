"""Turso HTTP transport for hosts without the native libsql extension.

Implements the raw connection/cursor surface consumed by :mod:`komptine.db`'s
wrapper over the official ``/v3/pipeline`` protocol.  One server-side stream
(the *baton*) carries the connection and its transactions across calls, and a
``get_autocommit`` probe rides along with every request so ``in_transaction``
is the server's answer, never a guess.

Failure policy (see ``design/db-transport.md``):

* an ambiguous outcome — transport failure, non-200 reply, unreadable body —
  is never retried and marks the connection unusable: the command must be
  restarted after checking the remote state;
* the one exception is a pipeline the server rejected because its idle stream
  had been reaped **while no transaction was open**: nothing ran and nothing
  is lost, so a fresh stream is opened and the request resent once;
* error messages deliberately avoid the wording ``komptine.db`` classifies as a
  protocol error (``stream expired``, ``baton``, ``hrana`` …): that wrapper
  would otherwise rebuild the connection and *replay* the statement — a
  double write when a transaction was lost.  The server's error code is
  logged, never interpolated into the message.

Reference: https://docs.turso.tech/sdk/http/reference
"""

from __future__ import annotations

import base64
import contextlib
import logging
import re
import sqlite3
from urllib.parse import urlsplit, urlunsplit

import httpx

log = logging.getLogger(__name__)

# Result-level codes that describe the statement, not the connection.
_STATEMENT_ERROR_CODES = {"SQL_INPUT_ERROR", "BLOCKED", "ARGS_INVALID", ""}

# How the server words a rejected pipeline whose stream was reaped or unknown.
_STREAM_LOST_SIGNATURES = ("stream has expired", "stream expired", "stream not found", "baton")


def _stream_lost(text: str) -> bool:
    text = text.lower()
    return any(signature in text for signature in _STREAM_LOST_SIGNATURES)


def _encode(value):
    if value is None:
        return {"type": "null"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(int(value))}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, str):
        return {"type": "text", "value": value}
    if isinstance(value, bytes):
        return {"type": "blob", "base64": base64.b64encode(value).decode("ascii")}
    raise TypeError(f"Unsupported SQL parameter type: {type(value).__name__}")


def _decode(value):
    kind = value["type"]
    if kind == "null":
        return None
    if kind == "blob":
        return base64.b64decode(value["base64"])
    if kind == "integer":
        return int(value["value"])
    if kind == "float":
        return float(value["value"])
    if kind == "text":
        return value["value"]
    raise ValueError(f"Unsupported SQL response type: {kind}")


class Cursor:
    def __init__(self, result):
        self.description = [(c["name"], None, None, None, None, None, None) for c in result["cols"]]
        self._rows = iter(tuple(_decode(v) for v in row) for row in result["rows"])
        last = result["last_insert_rowid"]
        self.lastrowid = int(last) if last is not None else None
        self.rowcount = result["affected_row_count"] if not self.description else -1

    def fetchone(self):
        return next(self._rows, None)

    def fetchall(self):
        return list(self._rows)

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._rows)


class _ConnectionCursor:
    """DB-API style cursor: ``execute`` on the connection, then fetch the result."""

    def __init__(self, conn: Connection):
        self._conn = conn
        self._result: Cursor | None = None

    def execute(self, sql, params=()):
        self._result = self._conn.execute(sql, params)
        return self

    def executemany(self, sql, params_list):
        self._result = self._conn.executemany(sql, params_list)
        return self

    def executescript(self, sql):
        self._result = None
        self._conn.executescript(sql)
        return self

    @property
    def description(self):
        return self._result.description if self._result else None

    @property
    def lastrowid(self):
        return self._result.lastrowid if self._result else None

    @property
    def rowcount(self):
        return self._result.rowcount if self._result else -1

    def fetchone(self):
        return self._result.fetchone() if self._result else None

    def fetchall(self):
        return self._result.fetchall() if self._result else []

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def close(self):
        self._result = None


class Connection:
    def __init__(self, database: str, auth_token: str = ""):
        url = urlsplit(database)
        if url.scheme not in {"libsql", "https"} or not url.hostname or url.username:
            raise ValueError("Turso HTTP requires a libsql:// or https:// database URL")
        if url.query or url.fragment:
            raise ValueError("Pass the Turso token separately from the database URL")
        self._url = urlunsplit(("https", url.netloc, "/v3/pipeline", "", ""))
        self._client = httpx.Client(
            headers={"Authorization": f"Bearer {auth_token}"},
            timeout=30.0,
        )
        self._baton = None
        self.in_transaction = False
        self._closed = False
        self._broken = False

    @property
    def unusable(self) -> bool:
        """Closed, or broken by an ambiguous outcome: every later call raises."""
        return self._closed or self._broken

    def _post(self, operation):
        """Send one pipeline; reopen the stream once if the server reaped it idle."""
        requests = [operation, {"type": "get_autocommit"}]
        for resend in (False, True):
            try:
                # Always the original authenticated endpoint: routing uses the
                # baton, credentials never follow a host named in a response.
                response = self._client.post(
                    self._url, json={"baton": self._baton, "requests": requests}
                )
            except httpx.HTTPError as exc:
                self._broken = True
                raise sqlite3.OperationalError(
                    "Turso response unavailable; operation outcome is unconfirmed"
                ) from exc
            if response.status_code == 200:
                return response
            if not resend and not self.in_transaction and _stream_lost(response.text):
                # The whole pipeline was refused because the idle stream was
                # reaped: nothing executed and no transaction was open, so a
                # fresh stream loses nothing.
                log.info("Turso idle stream was reaped; reopening")
                self._baton = None
                continue
            self._broken = True
            if _stream_lost(response.text):
                raise sqlite3.OperationalError(
                    "Turso transaction lost: the idle connection timed out; restart command"
                )
            raise sqlite3.OperationalError(
                f"Turso HTTP {response.status_code}; operation outcome is unconfirmed"
            )
        raise AssertionError("unreachable")

    def _request(self, operation):
        if self._closed or self._broken:
            raise sqlite3.OperationalError(
                "Turso connection is closed or unusable; restart command"
            )
        response = self._post(operation)
        try:
            body = response.json()
            self._baton = body["baton"]
            result, state = body["results"]
            if state["type"] != "ok":
                self._broken = True
                raise sqlite3.OperationalError(
                    "Turso connection state unavailable; restart command"
                )
            self.in_transaction = not state["response"]["is_autocommit"]
            if result["type"] == "error":
                self._raise_server_error(result["error"])
            return result["response"]
        except (ValueError, KeyError, TypeError) as exc:
            self._broken = True
            raise sqlite3.OperationalError(
                "Turso response unreadable; operation outcome is unconfirmed"
            ) from exc

    def _raise_server_error(self, error):
        code = error.get("code") or ""
        message = error.get("message") or "unknown error"
        if code.startswith("SQLITE_CONSTRAINT"):
            raise sqlite3.IntegrityError(message)
        if code.startswith("SQLITE_") or code in _STATEMENT_ERROR_CODES:
            raise sqlite3.OperationalError(message)
        self._broken = True
        log.warning("Turso connection lost: %s (%s)", code, message)
        raise sqlite3.OperationalError("Turso connection lost; restart command")

    def _execute(self, sql, params=()):
        stmt = {"sql": sql, "args": [_encode(p) for p in params], "want_rows": True}
        return Cursor(self._request({"type": "execute", "stmt": stmt})["result"])

    def execute(self, sql, params=()):
        # Match sqlite/libsql legacy implicit transaction behavior for DML.
        head = re.sub(r"(?s)^(?:\s|--[^\n]*(?:\n|$)|/\*.*?\*/)*", "", sql)
        if re.match(r"(?i)(INSERT|UPDATE|DELETE|REPLACE)\b", head) and not self.in_transaction:
            self._execute("BEGIN DEFERRED")
        return self._execute(sql, params)

    def executemany(self, sql, params_list):
        params_list = list(params_list)
        if not params_list:
            return Cursor(
                {"cols": [], "rows": [], "last_insert_rowid": None, "affected_row_count": 0}
            )
        if not self.in_transaction:
            self._execute("BEGIN DEFERRED")
        steps = []
        for i, params in enumerate(params_list):
            step = {"stmt": {"sql": sql, "args": [_encode(p) for p in params], "want_rows": False}}
            if i:
                step["condition"] = {"type": "ok", "step": i - 1}
            steps.append(step)
        result = self._request({"type": "batch", "batch": {"steps": steps}})["result"]
        for error in result["step_errors"]:
            if error:
                self._raise_server_error(error)
        results = result["step_results"]
        cursor = Cursor(results[-1])
        cursor.rowcount = sum(r["affected_row_count"] for r in results)
        return cursor

    def executescript(self, sql):
        self.commit()
        self._request({"type": "sequence", "sql": sql})

    def cursor(self):
        return _ConnectionCursor(self)

    def commit(self):
        if self._broken:
            raise sqlite3.OperationalError(
                "Turso transaction outcome is unconfirmed; restart command"
            )
        if self.in_transaction:
            self._execute("COMMIT")

    def rollback(self):
        if self._broken:
            raise sqlite3.OperationalError(
                "Turso transaction outcome is unconfirmed; restart command"
            )
        if self.in_transaction:
            self._execute("ROLLBACK")

    def close(self):
        if self._closed:
            return
        try:
            if self._baton and not self._broken:
                # Best effort: the server reaps an unanswered stream anyway, and
                # a failure here must not turn process shutdown into an error.
                with contextlib.suppress(httpx.HTTPError):
                    self._client.post(
                        self._url,
                        json={"baton": self._baton, "requests": [{"type": "close"}]},
                    )
        finally:
            self._closed = True
            self._client.close()


def connect(database: str, auth_token: str = "") -> Connection:
    return Connection(database, auth_token)
