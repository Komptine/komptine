"""Database connection management and migration runner.

Two backends, chosen by the company's environment — never both:

* **local mode** — ``KOMPTINE_DB_PATH`` names a SQLite file on this computer (the
  self-service install, ``komptine setup``).  Every :func:`get_connection` call opens
  its own ``sqlite3`` connection, and ``close()`` really closes it;
* **Turso** — ``TURSO_DATABASE_URL`` (+ ``TURSO_AUTH_TOKEN``): libsql over the
  network, one shared connection per process whose ``close()`` is a no-op.

In-memory ``sqlite3`` connections are used by the test suite.
On the server each request has a connection of its own, lent by a small pool
per process (:func:`lend_connection`); everywhere else one cached connection
serves the whole process.

Domain modules should never ``import sqlite3`` directly.  Instead, import the
type aliases and exception classes re-exported here::

    from komptine.db import Connection, Row, IntegrityError, OperationalError
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import math
import os
import re
import sqlite3
import threading
import time
from decimal import Decimal
from importlib import resources
from pathlib import Path

# ---------------------------------------------------------------------------
# Type re-exports for domain modules
# ---------------------------------------------------------------------------
# These are the sqlite3 types.  The libsql wrapper raises / returns objects
# that are compatible with these, so callers can use them uniformly.

Connection = sqlite3.Connection
Row = sqlite3.Row
IntegrityError = sqlite3.IntegrityError
OperationalError = sqlite3.OperationalError

# ---------------------------------------------------------------------------
# Decimal adapter / converter (sqlite3 only — libsql uses the wrapper below)
# ---------------------------------------------------------------------------


def _adapt_decimal(d: Decimal) -> str:
    return str(d)


def _convert_decimal(s: bytes) -> Decimal:
    return Decimal(s.decode())


sqlite3.register_adapter(Decimal, _adapt_decimal)
sqlite3.register_converter("DECIMAL", _convert_decimal)
sqlite3.register_converter("TIMESTAMP", lambda b: b.decode())

# ---------------------------------------------------------------------------
# libsql compatibility wrapper
# ---------------------------------------------------------------------------
# The ``libsql`` PyPI package is *not* a drop-in replacement for ``sqlite3``:
#   - rows are plain tuples (no dict-like access)
#   - no ``row_factory``, ``register_adapter``, ``register_converter``
#   - exceptions are plain ``ValueError``, not ``sqlite3.*Error``
#
# The thin wrapper classes below bridge these gaps so that the rest of the
# codebase can treat a Turso connection exactly like a sqlite3 one.


_NAMED_PARAM_RE = re.compile(r":([A-Za-z_]\w*)")


def _named_to_positional(sql: str, params: dict) -> tuple[str, tuple]:
    """Convert ``:name`` SQL + dict into ``?`` SQL + ordered tuple.

    libsql does not support named parameters; this bridges callers that
    pass dicts (e.g. bank import).
    """
    ordered: list = []

    def _sub(m: re.Match) -> str:
        ordered.append(params[m.group(1)])
        return "?"

    positional_sql = _NAMED_PARAM_RE.sub(_sub, sql)
    return positional_sql, tuple(ordered)


def _adapt_params(params):
    """Convert Decimal values in *params* to ``str`` for libsql."""
    if isinstance(params, dict):
        return {k: str(v) if isinstance(v, Decimal) else v for k, v in params.items()}
    return tuple(str(p) if isinstance(p, Decimal) else p for p in params)


def _is_stale_stream(exc: BaseException) -> bool:
    """Return True if the exception indicates a stale Hrana stream."""
    msg = str(exc).lower()
    return "stream not found" in msg or "stream expired" in msg


# Markers for the broader class of Hrana/HTTP protocol failures that wedge a
# libsql connection.  When a Turso stream expires mid-computation (e.g. a heavy
# multi-query report such as ``compute_annual_accounts`` →
# ``position_realizations``), the underlying HTTP client is left in a corrupt
# state and returns errors like::
#
#     Hrana: api error: status=400 ... Protocol error:
#     failed to parse http request: invalid token
#
# on *every* subsequent statement until the process is restarted.  These are
# not per-statement errors — the connection itself is dead — so the only
# recovery is to throw the connection away and build a fresh one.  Detecting
# this error class turns a process-fatal wedge into a transparent reconnect.
_PROTOCOL_ERROR_MARKERS = (
    "stream expired",
    "stream not found",
    "stream closed",
    "failed to parse http request",
    "invalid token",
    "hrana",
    "protocol error",
    "baton",
)


# Authentication failures are NOT wedged connections: the credential is wrong,
# so every reconnect will fail the same way and retrying only delays the report.
# They must be excluded from the protocol-error class explicitly, because the
# server phrases them as ``JWT error: InvalidToken`` — which the ``invalid
# token`` and ``hrana`` markers above would otherwise swallow.  The cost of
# that overlap: a stale ``INTERCOMPANY_AUTH_TOKEN`` would be taken for a transient
# protocol blip and silently reconnected, so the intercompany reconciliation
# would compare each company to *itself* and report no differences.
_AUTH_ERROR_MARKERS = (
    "jwt error",
    "invalidtoken",
    "unauthorized",
    "authentication",
    "auth_token",
    "permission denied",
)


def _is_auth_error(exc: BaseException) -> bool:
    """Return True when the server rejected the credential."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _AUTH_ERROR_MARKERS)


# A read-only Turso token rejects writes with ``code: "BLOCKED"``.  Like an auth
# failure this is a *decision*, not a wedged stream — reconnecting re-runs the
# same forbidden statement — so it must not be retried either.  The intercompany
# reconciliation is the reason it shows up: its remote handle is deliberately
# opened with a read-only token.
_READONLY_ERROR_MARKERS = (
    "write operations are forbidden",
    "doesn't have write permission",
    'code: "blocked"',
)


def _is_readonly_error(exc: BaseException) -> bool:
    """Return True when the server refused a write on a read-only session."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _READONLY_ERROR_MARKERS)


# The server's refusal of a statement is not a wedged connection either.  The
# native client raises the error the server returned for a statement as a Hrana
# *stream error*, the Debug form of the server's ``Error { message, code }``:
#
#     Hrana: `stream error: `Error { message: "SQLite error: duplicate column
#     name: revoked_at", code: "SQLITE_UNKNOWN" }``
#
# The statement ran on a live stream and SQLite refused it: running it again
# fails the same way.  The ``hrana`` marker above read it as a wedge, so the
# wrapper reconnected three times and replayed it, and each reconnect opens a new
# stream, which loses whatever the open transaction held.  A caller that carries
# on past the error — ``apply_migration``'s "duplicate column name", a duplicate
# skipped on ``IntegrityError`` (``accounts.seed_accounts``) — then committed
# without its earlier statements, and nothing reported their loss.
#
# The server's code says whose error it is.  An SQLite result code (``SQLITE_…``;
# libsql-server names SQLITE_ERROR ``SQLITE_UNKNOWN``), ``SQL_INPUT_ERROR`` (an
# SQLite error placed at a token, "SQL input error: … (at offset N)": a syntax
# error, "no such column", "table … already exists") and ``ARGS_INVALID`` are the
# statement's, as in the HTTP transport (``turso_http._STATEMENT_ERROR_CODES``,
# whose ``BLOCKED`` is the read-only refusal above).  Any other code
# (``TRANSACTION_TIMEOUT`` …) and every other Hrana error — an HTTP status such as
# the expired stream (``api error: `status=400 …``), a transport failure (``http
# error``) — keep the reconnect.
_STREAM_ERROR_RE = re.compile(
    r'stream error: `Error \{ message: "(?:[^"\\]|\\.)*", code: "(?P<code>[A-Z0-9_]+)" \}`'
)
_STATEMENT_ERROR_CODES = ("SQL_INPUT_ERROR", "ARGS_INVALID")


def _statement_error_code(exc: BaseException) -> str | None:
    """The server's code when *exc* is its refusal of the statement itself, else None."""
    match = _STREAM_ERROR_RE.search(str(exc))
    if match is None:
        return None
    code = match["code"]
    if code.startswith("SQLITE_") or code in _STATEMENT_ERROR_CODES:
        return code
    return None


# A script (libsql's ``execute_batch``) reports its first failing statement as an
# API error that carries the server's message alone, without its code:
#
#     Hrana: `api error: `SQLite error: table entries already exists``
#
# An HTTP status reads ``api error: `status=…`` instead.
_SCRIPT_STATEMENT_ERROR_RE = re.compile(r"api error: `(?:SQLite error|SQL input error): ")


def _is_statement_error(exc: BaseException) -> bool:
    """Whether *exc* is the server's refusal of a statement, in a script or not."""
    return _statement_error_code(exc) is not None or bool(
        _SCRIPT_STATEMENT_ERROR_RE.search(str(exc))
    )


def _is_protocol_error(exc: BaseException) -> bool:
    """Return True for stale-stream / Hrana / HTTP-protocol errors.

    Superset of :func:`_is_stale_stream`, minus genuine authentication
    failures (:func:`_is_auth_error`), read-only refusals
    (:func:`_is_readonly_error`) and the server's refusal of the statement
    itself (:func:`_is_statement_error`).  Any match means the connection is
    wedged and must be rebuilt before further statements can succeed.
    """
    if _is_auth_error(exc) or _is_readonly_error(exc) or _is_statement_error(exc):
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _PROTOCOL_ERROR_MARKERS)


def _reraise_sqlite3_error(exc: Exception) -> None:
    """Re-raise a libsql exception as the equivalent ``sqlite3`` exception.

    libsql signals all errors as ``ValueError``.  A constraint the server
    reports (``SQLITE_CONSTRAINT``: a trigger's ``RAISE(ABORT, …)`` too, as in
    ``sqlite3``) or a message naming one maps to ``IntegrityError``; anything
    else to ``OperationalError``.  A script's error carries no code: only its
    message can name a constraint.
    """
    msg = str(exc)
    code = _statement_error_code(exc) or ""
    if code.startswith("SQLITE_CONSTRAINT") or any(
        kw in msg
        for kw in (
            "UNIQUE constraint",
            "NOT NULL constraint",
            "FOREIGN KEY constraint",
            "CHECK constraint",
        )
    ):
        raise sqlite3.IntegrityError(msg) from exc
    raise sqlite3.OperationalError(msg) from exc


class _LibsqlRow:
    """Emulates ``sqlite3.Row`` — supports both index and column-name access.

    Floats are automatically converted to ``Decimal`` via ``str`` to avoid the
    precision loss that ``Decimal(float)`` would introduce.  libsql returns
    DECIMAL columns as Python floats because SQLite stores them as REAL.
    """

    __slots__ = ("_values", "_keys", "_index")

    def __init__(self, description: tuple, values: tuple) -> None:
        self._values = values
        self._keys = tuple(d[0] for d in description)
        # Like sqlite3.Row, a column is found whatever the case of its name, the
        # first match winning: SQLite names `SELECT KEY …` after the declared
        # column (`key`), and every test runs on sqlite3.Row.
        index: dict[str, int] = {}
        for i, k in enumerate(self._keys):
            index.setdefault(k.lower(), i)
        self._index = index

    @staticmethod
    def _coerce(val):
        if isinstance(val, float):
            return Decimal(str(val))
        return val

    def __getitem__(self, key):
        if isinstance(key, str):
            return self._coerce(self._values[self._index[key.lower()]])
        return self._coerce(self._values[key])

    def __len__(self) -> int:
        return len(self._values)

    def __iter__(self):
        # Unpacking a row gives what indexing it gives.
        return (self._coerce(value) for value in self._values)

    def keys(self):
        return self._keys


class _LibsqlCursorWrapper:
    """Wraps a libsql cursor so that rows come back as ``_LibsqlRow``.

    It iterates its rows as ``sqlite3``'s cursor does (``for row in conn.execute(…)``),
    through ``fetchone``, whatever the transport's own cursor offers: code written and
    tested on SQLite runs unchanged on Turso.
    """

    def __init__(self, cursor) -> None:
        self._cursor = cursor

    def __iter__(self):
        return self

    def __next__(self) -> _LibsqlRow:
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    @property
    def description(self):
        return self._cursor.description

    @property
    def lastrowid(self):
        return self._cursor.lastrowid

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is None:
            return None
        return _LibsqlRow(self._cursor.description, row)

    def fetchall(self):
        desc = self._cursor.description
        return [_LibsqlRow(desc, row) for row in self._cursor.fetchall()]


class _LibsqlConnectionWrapper:
    """Wraps a raw libsql connection with a ``sqlite3``-compatible interface."""

    def __init__(self, conn, url: str | None = None, token: str = "") -> None:
        self._conn = conn
        self._row_factory = True
        self._lock = threading.Lock()
        # Remember what this connection was opened against, so a reconnect
        # returns to the SAME database.  Reading the ambient environment
        # instead would redirect every direct connection
        # (:func:`get_direct_connection` — the intercompany reconciliation's
        # remote handle) to the LOCAL database on its first protocol error,
        # turning a cross-company comparison into a company-vs-itself one that
        # trivially reports no differences.
        self._url = url if url is not None else os.environ.get("TURSO_DATABASE_URL", "")
        self._token = token
        # Set when this wrapper gave up on a statement or a commit: what the
        # server holds for the connection is unknown, so the server's pool
        # never lends it to another request (see :meth:`_rollback_for_reuse`).
        self._uncertain = False

    def _rollback_for_reuse(self) -> bool | None:
        """Roll back the transaction a request left open, before the next request.

        Returns whether there was one, or ``None`` when the connection cannot
        serve another request because its state is unknown: this wrapper gave
        up on it, the HTTP transport marked it unusable (an ambiguous outcome),
        or the rollback raised or left a transaction open.  Nothing is retried.
        """
        with self._lock:
            # Only the HTTP transport can know its connection broken; the native
            # one reconnects, and sqlite3 (the tests) never breaks.
            if self._uncertain or getattr(self._conn, "unusable", False):
                return None
            try:
                if not self._conn.in_transaction:
                    return False
                self._conn.rollback()
            except Exception:
                logging.getLogger(__name__).exception("Rolling back a request's connection failed")
                return None
            return None if self._conn.in_transaction else True

    def _close_quietly(self) -> None:
        """Close the raw connection for good; closing rolls back on the server too."""
        try:
            with self._lock:
                self._conn.close()
        except Exception:
            logging.getLogger(__name__).warning("Closing a connection failed", exc_info=True)

    def _reconnect(self) -> None:
        """Replace the underlying libsql connection after a stale stream.

        Reconnects to the url/token this wrapper was built with — never to
        whatever the environment currently names.  Caller must already hold
        ``self._lock``.
        """
        import contextlib
        import logging

        logging.getLogger(__name__).warning("Turso stream expired, reconnecting")
        with contextlib.suppress(Exception):
            self._conn.close()
        self._conn = _connect_raw(database=self._url, auth_token=self._token)
        self._conn.execute("PRAGMA foreign_keys=ON")

    # -- row_factory shim (always active; setter is a no-op) --

    @property
    def row_factory(self):
        return self._row_factory

    @row_factory.setter
    def row_factory(self, value):
        pass

    # -- query execution --

    @staticmethod
    def _is_busy(exc: BaseException) -> bool:
        msg = str(exc)
        return "SQLITE_BUSY" in msg or "database is locked" in msg

    def _execute_with_retry(self, fn):
        """Run *fn* under the lock, recovering from two distinct fault classes.

        1. **Hrana/HTTP protocol errors** (stale stream, ``invalid token``,
           ``failed to parse http request`` — see :func:`_is_protocol_error`):
           the connection is wedged.  Force a fresh connection and retry the
           statement immediately, up to ``max_reconnects`` times.  A dashboard
           read (e.g. ``compute_annual_accounts`` on ``/dashboard/export``)
           therefore self-heals instead of returning a 500 and leaving every
           subsequent request wedged until a manual process restart.
        2. **SQLITE_BUSY / database is locked**: transient lock contention.
           Retry with exponential backoff up to ``max_busy_retries`` times.

        The two counters are independent: a reconnect does not consume a busy
        retry and vice versa.  Any other error — a statement the server refused
        included (:func:`_is_statement_error`) — is raised at once as the
        matching ``sqlite3`` exception, on the same connection: its open
        transaction keeps what it held, as on ``sqlite3``.
        """
        import logging
        import time

        max_busy_retries = 6
        max_reconnects = 3
        base_delay = 0.25
        log = logging.getLogger(__name__)

        busy_attempt = 0
        reconnects = 0
        while True:
            with self._lock:
                try:
                    return fn()
                except sqlite3.IntegrityError:
                    raise
                except BaseException as exc:
                    if _is_protocol_error(exc):
                        if reconnects >= max_reconnects:
                            log.error(
                                "Turso protocol error persisted after %d reconnects: %s",
                                reconnects,
                                exc,
                            )
                            self._uncertain = True
                            _invalidate_cache()
                            if isinstance(exc, Exception):
                                _reraise_sqlite3_error(exc)
                            raise
                        reconnects += 1
                        log.warning(
                            "Turso protocol error (%s); forcing reconnect %d/%d and retrying",
                            exc,
                            reconnects,
                            max_reconnects,
                        )
                        self._reconnect()
                        continue  # retry immediately on the fresh connection
                    if self._is_busy(exc) and busy_attempt < max_busy_retries - 1:
                        pass  # fall through to backoff + retry
                    elif isinstance(exc, sqlite3.OperationalError):
                        raise
                    elif isinstance(exc, Exception):
                        _reraise_sqlite3_error(exc)
                    else:
                        self._uncertain = True
                        _invalidate_cache()
                        raise
            delay = base_delay * (2**busy_attempt)
            busy_attempt += 1
            log.warning("SQLITE_BUSY on execute attempt %d, retrying in %.2fs", busy_attempt, delay)
            time.sleep(delay)

    def execute(self, sql: str, params=()) -> _LibsqlCursorWrapper:
        adapted = _adapt_params(params)
        if isinstance(adapted, dict):
            sql, adapted = _named_to_positional(sql, adapted)
        cursor = self._execute_with_retry(
            lambda: self._conn.execute(sql, adapted),
        )
        return _LibsqlCursorWrapper(cursor)

    def executemany(self, sql: str, params_list) -> _LibsqlCursorWrapper:
        adapted = [_adapt_params(p) for p in params_list]
        if adapted and isinstance(adapted[0], dict):
            names = _NAMED_PARAM_RE.findall(sql)
            sql = _NAMED_PARAM_RE.sub("?", sql)
            adapted = [tuple(p[n] for n in names) for p in adapted]
        cursor = self._execute_with_retry(
            lambda: self._conn.executemany(sql, adapted),
        )
        return _LibsqlCursorWrapper(cursor)

    def executescript(self, sql: str):
        # Through the cursor: libsql-python's ``Connection.executescript`` drops
        # the error of the script it ran (``let _ = …``, every release from 0.1.0
        # to 0.1.11), its cursor's raises it, and ``sqlite3``'s and the HTTP
        # transport's run it as their connection does.  libsql skips every
        # statement after the failing one, so a failing ``schema.sql`` statement
        # left ``init_db`` half done on Turso without a word.
        return self._execute_with_retry(lambda: self._conn.cursor().executescript(sql))

    def commit(self):
        import logging
        import time

        max_retries = 8
        base_delay = 0.5
        log = logging.getLogger(__name__)
        for attempt in range(max_retries):
            with self._lock:
                try:
                    return self._conn.commit()
                except sqlite3.IntegrityError:
                    raise
                except BaseException as exc:
                    if _is_protocol_error(exc):
                        # The stream wedged mid-commit; the pending transaction
                        # is already lost.  Rebuild the connection so subsequent
                        # operations recover, but surface the failure — silently
                        # retrying the commit on a fresh connection would
                        # "succeed" having dropped the writes.
                        log.warning("Turso protocol error on commit (%s); reconnecting", exc)
                        self._uncertain = True
                        self._reconnect()
                        raise
                    msg = str(exc)
                    is_busy = "SQLITE_BUSY" in msg or "database is locked" in msg
                    if not is_busy or attempt == max_retries - 1:
                        if _is_statement_error(exc):
                            _reraise_sqlite3_error(exc)
                        raise
            delay = base_delay * (2**attempt)
            log.warning("SQLITE_BUSY on commit attempt %d, retrying in %.1fs", attempt + 1, delay)
            time.sleep(delay)

    def rollback(self):
        """Drop the open transaction, as ``sqlite3.Connection.rollback`` does.

        A lost stream took the transaction with it, so the rollback's purpose is met:
        the connection is rebuilt and marked uncertain (the pool never lends it again)
        and nothing is raised, which leaves the caller's own error to surface.
        """
        with self._lock:
            try:
                return self._conn.rollback()
            except BaseException as exc:
                if not _is_protocol_error(exc):
                    raise
                logging.getLogger(__name__).warning(
                    "Turso protocol error on rollback (%s); reconnecting", exc
                )
                self._uncertain = True
                self._reconnect()

    def close(self):
        # No-op: the cached connection is closed by close_cached_connection(),
        # a request's pooled one when its pool takes it back.
        pass

    def _close_real(self):
        """Actually close the underlying libsql connection."""
        return self._conn.close()

    def cursor(self):
        return _LibsqlCursorWrapper(self._conn.cursor())


# ---------------------------------------------------------------------------
# Render-scoped read cache
# ---------------------------------------------------------------------------
# Report aggregation (P&L, balance sheet, biztax, VAT) issues hundreds of
# SELECTs against the remote database, and a great many of them are *identical*:
# the same invariant lookups (``company_info`` config, the fixed-asset register,
# FX rates, the positions table) and the same per-year sub-queries, repeated
# across the recursive carried-loss replay and across every tax cadre.  Against
# an ~85 ms-RTT Turso link this serial redundancy dominates page latency — the
# biztax page alone issued ~1150 sequential queries (~3.5 minutes), of which the
# overwhelming majority were exact duplicates.
#
# A dashboard GET render never mutates the database, so memoising SELECT results
# by ``(sql, params)`` for the lifetime of a single render is safe and collapses
# that redundancy with **no change to the report logic**.  Any non-SELECT
# statement flushes the cache, so a request that *does* write (the POST
# handlers) still reads its own writes.  The wrapper is created fresh per render
# and never shared across requests, so it cannot serve stale cross-request data.


class _ReplayCursor:
    """Cursor-like replay over a cached SELECT's already-fetched rows.

    A fresh instance is handed out for every cache hit so that each caller gets
    an independent read position (``fetchone``/``fetchall``/iteration).
    """

    __slots__ = ("_rows", "_description", "_pos")

    def __init__(self, rows: list, description) -> None:
        self._rows = rows
        self._description = description
        self._pos = 0

    @property
    def description(self):
        return self._description

    @property
    def lastrowid(self):
        return None

    @property
    def rowcount(self) -> int:
        return len(self._rows)

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchall(self) -> list:
        rows = self._rows[self._pos :]
        self._pos = len(self._rows)
        return list(rows)

    def __iter__(self):
        start = self._pos
        self._pos = len(self._rows)
        return iter(self._rows[start:])


def _freeze_params(params) -> tuple:
    """Return a hashable key for bound parameters (tuples, lists, or a dict)."""
    if isinstance(params, dict):
        return tuple(
            sorted((k, tuple(v) if isinstance(v, (list, tuple)) else v) for k, v in params.items())
        )
    return tuple(tuple(v) if isinstance(v, (list, tuple)) else v for v in params)


class RenderCacheConnection:
    """Read-through, render-scoped cache wrapping a real connection.

    Wrap a shared connection for the duration of a single read-only render so
    that repeated identical ``SELECT``\\s hit an in-memory cache instead of the
    network.  This is **not** a general-purpose connection: it assumes the work
    it serves either performs no writes, or tolerates its own cache being
    flushed when it does — every non-``SELECT`` statement clears the cache,
    preserving read-your-writes within the render.  Create a fresh instance per
    render and never share one across requests.
    """

    def __init__(self, conn) -> None:
        self._conn = conn
        self._cache: dict[tuple, tuple[list, object]] = {}
        self.hits = 0
        self.misses = 0

    @staticmethod
    def _is_cacheable(sql: str) -> bool:
        # Only plain SELECTs are cached.  Report read paths never lead with a
        # CTE, so a simple prefix test is sufficient (and conservative: an
        # unrecognised statement is treated as a write and flushes the cache).
        return sql.lstrip()[:6].upper() == "SELECT"

    def execute(self, sql: str, params=()):
        if not self._is_cacheable(sql):
            self._cache.clear()  # a write/PRAGMA invalidates cached reads
            return self._conn.execute(sql, params)
        key = (sql, _freeze_params(params))
        cached = self._cache.get(key)
        if cached is not None:
            self.hits += 1
            return _ReplayCursor(cached[0], cached[1])
        self.misses += 1
        cur = self._conn.execute(sql, params)
        rows = cur.fetchall()
        self._cache[key] = (rows, cur.description)
        return _ReplayCursor(rows, cur.description)

    def executemany(self, sql: str, params_list):
        self._cache.clear()
        return self._conn.executemany(sql, params_list)

    def executescript(self, sql: str):
        self._cache.clear()
        return self._conn.executescript(sql)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        self._cache.clear()  # what was read inside the transaction is gone with it
        return self._conn.rollback()

    def close(self) -> None:
        # A no-op on the shared Turso wrapper; a real close on a local SQLite
        # connection, which is opened per request.
        self._conn.close()

    def cursor(self):
        self._cache.clear()  # a cursor writes past this cache
        return self._conn.cursor()

    @property
    def row_factory(self):
        return getattr(self._conn, "row_factory", None)

    @row_factory.setter
    def row_factory(self, value) -> None:
        with contextlib.suppress(AttributeError):
            self._conn.row_factory = value

    def __getattr__(self, name):
        # Delegate anything not explicitly handled so the wrapper stays a
        # drop-in.  Guard ``_conn`` to avoid recursion before it is assigned.
        if name == "_conn":
            raise AttributeError(name)
        return getattr(self._conn, name)


# ---------------------------------------------------------------------------
# Connection management
# ---------------------------------------------------------------------------

_cached_connection: _LibsqlConnectionWrapper | None = None


def _invalidate_cache() -> None:
    """Discard the cached wrapper so the next ``get_connection()`` builds a fresh one."""
    global _cached_connection
    _cached_connection = None


def is_turso() -> bool:
    return bool(os.environ.get("TURSO_DATABASE_URL"))


def local_db_path() -> Path | None:
    """The company's local SQLite database (``KOMPTINE_DB_PATH``); None in Turso mode."""
    raw = (os.environ.get("KOMPTINE_DB_PATH") or "").strip()
    return Path(raw).expanduser() if raw else None


def is_local() -> bool:
    """Whether this company runs in local mode (SQLite file + documents folder)."""
    return local_db_path() is not None


# A writer waits this long for another connection's write to finish (the
# dashboard and a CLI command may write at the same time) before failing.
_LOCAL_BUSY_TIMEOUT_SECONDS = 15


def connect_local(path: Path) -> sqlite3.Connection:
    """Open a connection to a local komptine database, creating the file if needed.

    One connection per caller, closed by its ``close()``.  WAL lets the dashboard
    read while a command writes; the busy timeout makes a second writer wait for
    the first instead of failing at once.
    """
    conn = sqlite3.connect(
        str(path),
        detect_types=sqlite3.PARSE_DECLTYPES,
        timeout=_LOCAL_BUSY_TIMEOUT_SECONDS,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


_DB_TRANSPORTS = ("auto", "native", "http")


def _db_transport() -> str:
    """Resolve ``KOMPTINE_DB_TRANSPORT`` — ``auto`` (default), ``native`` or ``http``.

    An unrecognised value raises instead of silently picking a transport.
    """
    value = (os.environ.get("KOMPTINE_DB_TRANSPORT") or "auto").strip().lower()
    if value not in _DB_TRANSPORTS:
        raise RuntimeError(
            f"KOMPTINE_DB_TRANSPORT={value!r} is not one of {', '.join(_DB_TRANSPORTS)}"
        )
    return value


def _connect_raw(database: str, auth_token: str = ""):
    """Open the raw Turso connection over the configured transport.

    ``native`` is the libsql extension; ``http`` is :mod:`komptine.turso_http`
    (server-side transactions over the Hrana pipeline — see
    ``design/db-transport.md`` for how its semantics differ).  ``auto`` uses
    native whenever it is installed and falls back to HTTP **only on
    Windows**, where no libsql wheel exists.  Anywhere else a missing
    extension is an installation error: the server must never drift onto a
    transport with different transaction and recovery behaviour because a
    wheel broke.
    """
    import logging
    import sys

    transport = _db_transport()
    if transport != "http":
        try:
            import libsql
        except ModuleNotFoundError as exc:
            if exc.name != "libsql":
                raise
            if transport == "native" or sys.platform != "win32":
                raise RuntimeError(
                    "the libsql extension is not installed; install it, or set "
                    "KOMPTINE_DB_TRANSPORT=http to use the Turso HTTP transport"
                ) from exc
        else:
            return libsql.connect(database=database, auth_token=auth_token)
    from komptine import turso_http

    logging.getLogger(__name__).info("Turso: HTTP transport for %s", database)
    return turso_http.connect(database=database, auth_token=auth_token)


def get_connection():
    """Return a connection to the company's database.

    In local mode (``KOMPTINE_DB_PATH``) every call opens a new SQLite connection,
    which the caller closes.  On Turso, during a server request it is the
    request's own connection, lent by the pool (:func:`lend_connection`);
    anywhere else the connection is cached so that subsequent calls reuse the
    same underlying HTTP client instead of opening a fresh TCP connection each
    time.  ``conn.close()`` is a no-op on both Turso connections.

    Raises ``RuntimeError`` when no database is configured, when both are, or
    when the local database file does not exist yet.
    """
    global _cached_connection

    local = local_db_path()
    if local is not None:
        if is_turso():
            raise RuntimeError(
                "Both KOMPTINE_DB_PATH and TURSO_DATABASE_URL are set: a company has one "
                "database — keep only one of them."
            )
        if not local.is_file():
            raise RuntimeError(
                f"KOMPTINE_DB_PATH={local}: no database there yet — create it with `komptine"
                " setup`."
            )
        return connect_local(local)

    lease = request_lease.get()
    if lease is not None:
        if lease.conn is None:
            raise RuntimeError("This request has ended: its database connection was given back")
        return lease.conn

    if _cached_connection is not None:
        return _cached_connection

    if not is_turso():
        raise RuntimeError(
            "No database configured: set KOMPTINE_DB_PATH (a local database created by "
            "`komptine setup`) or TURSO_DATABASE_URL (and TURSO_AUTH_TOKEN)."
        )

    url = os.environ["TURSO_DATABASE_URL"]
    token = os.environ.get("TURSO_AUTH_TOKEN", "")
    raw = _connect_raw(database=url, auth_token=token)
    conn = _LibsqlConnectionWrapper(raw, url, token)
    conn.execute("PRAGMA foreign_keys=ON")
    _cached_connection = conn
    return conn


def get_direct_connection(url: str, token: str = "") -> _LibsqlConnectionWrapper:
    """Open a direct (non-cached) libsql connection to the given Turso URL.

    Used for intercompany reconciliation where a second connection is needed
    to a different database.  Caller is responsible for calling
    ``conn._close_real()`` when done.

    The wrapper keeps *url* and *token*, so a mid-reconciliation reconnect
    returns to the remote database rather than the local one.

    ``PRAGMA foreign_keys=ON`` is best-effort here: a **read-only** token — the
    right credential for the intercompany reconciliation, which only reads —
    refuses it as a write, and foreign-key enforcement is a write-time concern
    with nothing to enforce on a connection that cannot write.  Any other
    failure still propagates.
    """
    raw = _connect_raw(database=url, auth_token=token)
    conn = _LibsqlConnectionWrapper(raw, url, token)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
    except Exception as exc:  # noqa: BLE001 - re-raised unless it is the read-only refusal
        if not _is_readonly_error(exc):
            raise
    return conn


def close_cached_connection() -> None:
    """Close and discard the cached Turso connection (e.g. on app shutdown)."""
    global _cached_connection
    if _cached_connection is not None:
        _cached_connection._close_real()
        _cached_connection = None


# ---------------------------------------------------------------------------
# The server: a connection of its own for each request
# ---------------------------------------------------------------------------
# A Turso connection holds one transaction, from its first write until a commit
# or a rollback.  Were concurrent requests to share a connection, one
# request's commit would persist another's uncommitted writes, and one request's
# ROLLBACK would drop another's.  So the server (``api._RequestConnection``) lends
# each request a connection of its own from a small pool per process, for the
# whole request, and takes it back once the response has been sent.  See
# ``design/db-transport.md``.


class PoolExhaustedError(Exception):
    """No pooled connection came free within ``KOMPTINE_DB_POOL_TIMEOUT``."""


class _Lease:
    """A pooled connection lent to one request; ``conn`` is None once given back."""

    __slots__ = ("conn", "pool")

    def __init__(self, pool: _Pool, conn: _LibsqlConnectionWrapper) -> None:
        self.pool = pool
        self.conn: _LibsqlConnectionWrapper | None = conn


# The lease of the request being served, set by ``api._RequestConnection``.
# Starlette's threadpool, ``asyncio.to_thread`` and streaming bodies inherit it,
# so every ``get_connection()`` of a request returns the request's connection.
request_lease: contextvars.ContextVar[_Lease | None] = contextvars.ContextVar(
    "komptine_request_lease", default=None
)


def _pool_settings() -> tuple[int, float]:
    """``KOMPTINE_DB_POOL_SIZE`` (default 4) and ``KOMPTINE_DB_POOL_TIMEOUT`` (seconds, default 30).

    A value that is not a positive number raises instead of falling back.
    """
    size = os.environ.get("KOMPTINE_DB_POOL_SIZE", "").strip() or "4"
    timeout = os.environ.get("KOMPTINE_DB_POOL_TIMEOUT", "").strip() or "30"
    if not size.isdigit() or int(size) < 1:
        raise RuntimeError(f"KOMPTINE_DB_POOL_SIZE={size!r} is not a whole number ≥ 1")
    try:
        seconds = float(timeout)
    except ValueError:
        seconds = math.nan
    if not (math.isfinite(seconds) and seconds > 0):
        raise RuntimeError(f"KOMPTINE_DB_POOL_TIMEOUT={timeout!r} is not a number of seconds > 0")
    return int(size), seconds


class _Pool:
    """Up to *size* Turso connections, opened on demand, each lent to one request at a time."""

    # How often a request waiting for a connection looks again.
    _POLL_SECONDS = 0.01

    def __init__(self, size: int, timeout: float, url: str, token: str) -> None:
        self.size = size
        self.timeout = timeout
        self._url = url
        self._token = token
        self._lock = threading.Lock()
        self._idle: list[_LibsqlConnectionWrapper] = []
        self._count = 0  # connections idle, lent, or being opened
        self._closed = False

    async def lend(self) -> _Lease:
        """An idle connection, else a new one while fewer than *size* are open.

        Waits up to *timeout*, without blocking the event loop, for one to come
        free, then raises :class:`PoolExhaustedError`.
        """
        import anyio

        deadline = time.monotonic() + self.timeout
        while True:
            with self._lock:
                if self._closed:
                    raise RuntimeError("The database connection pool is closed")
                if self._idle:
                    return _Lease(self, self._idle.pop())
                if self._count < self.size:
                    self._count += 1
                    break
            if time.monotonic() >= deadline:
                raise PoolExhaustedError(
                    f"all {self.size} database connections stayed in use for {self.timeout:g} s"
                )
            await anyio.sleep(self._POLL_SECONDS)
        try:
            return _Lease(self, await anyio.to_thread.run_sync(self._open))
        except BaseException:
            with self._lock:
                self._count -= 1
            raise

    def _open(self) -> _LibsqlConnectionWrapper:
        raw = _connect_raw(database=self._url, auth_token=self._token)
        conn = _LibsqlConnectionWrapper(raw, self._url, self._token)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
        except BaseException:
            conn._close_quietly()
            raise
        return conn

    def give_back(self, lease: _Lease) -> bool:
        """End *lease*: its connection serves a later request, or is closed.

        A transaction the request left open is rolled back first; a connection
        in an unknown state is closed and dropped, never lent again (see
        :meth:`_LibsqlConnectionWrapper._rollback_for_reuse`).  Returns whether
        a transaction was rolled back.  Called from a worker thread: a rollback
        is a round trip.
        """
        conn, lease.conn = lease.conn, None
        rolled_back = None
        try:
            rolled_back = conn._rollback_for_reuse()
        finally:
            with self._lock:
                keep = rolled_back is not None and not self._closed
                if keep:
                    self._idle.append(conn)
                else:
                    self._count -= 1
            if not keep:
                conn._close_quietly()
        if rolled_back is None:
            logging.getLogger(__name__).warning(
                "Closed a database connection in an unknown state; it is never lent again"
            )
        return bool(rolled_back)

    def close(self) -> None:
        """Close the idle connections; one still lent is closed when given back."""
        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, []
            self._count -= len(idle)
        for conn in idle:
            conn._close_quietly()


_pool: _Pool | None = None


async def lend_connection() -> _Lease:
    """Lend the request being served a pooled connection of its own.

    The caller sets it as :data:`request_lease` for the request and gives it
    back with :func:`give_back_connection` once the response has been sent.
    Raises :class:`PoolExhaustedError` when none comes free in time.
    """
    global _pool
    if _pool is None:
        size, timeout = _pool_settings()
        url = os.environ["TURSO_DATABASE_URL"]
        _pool = _Pool(size, timeout, url, os.environ.get("TURSO_AUTH_TOKEN", ""))
    return await _pool.lend()


async def give_back_connection(lease: _Lease) -> bool:
    """Give *lease* back to its pool from a worker thread (:meth:`_Pool.give_back`).

    Returns whether a transaction the request left open was rolled back.
    """
    import anyio

    return await anyio.to_thread.run_sync(lease.pool.give_back, lease)


def close_pool() -> None:
    """Close the server's pool (app shutdown); a later request opens a new one."""
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def get_memory_connection() -> sqlite3.Connection:
    """Open an in-memory SQLite connection for testing."""
    conn = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# ---------------------------------------------------------------------------
# Exact money sums in SQL
# ---------------------------------------------------------------------------


def sql_cents(column: str) -> str:
    """SQL: a TEXT amount in whole cents, as an exact INTEGER number of cents.

    Exact for amounts with at most two decimals below 10^13: the double nearest
    to the amount, times 100, rounds back to the exact integer.
    """
    return f"CAST(ROUND(CAST({column} AS REAL) * 100) AS INTEGER)"


def sql_money_sum(plus: str, minus: str | None = None) -> str:
    """SQL: the exact ``SUM`` of a TEXT money column (or of ``plus - minus``), in euros.

    ``SUM(CAST(x AS REAL))`` adds binary fractions: ``0.10`` and ``0.20`` come
    back as ``0.30000000000000004``. The cents are added as INTEGERs,
    exactly; only the total comes back as the REAL nearest to it, whose ``str()``
    is the exact decimal, so ``Decimal(str(total))`` is exact and ordering,
    comparisons and readers are unchanged. NULL over no rows, like ``SUM``.
    Never for quantities with more decimals (non-EUR positions, up to eight).
    """
    cents = sql_cents(plus) if minus is None else f"{sql_cents(plus)} - {sql_cents(minus)}"
    return f"(SUM({cents}) / 100.0)"


# ---------------------------------------------------------------------------
# Schema and migration management
# ---------------------------------------------------------------------------


#: The package's own folder: a wheel's ``site-packages/komptine``, or a checkout's
#: ``src/komptine``.
_PACKAGE_DIR = Path(__file__).resolve().parent


def shipped_path(*parts: str) -> Path:
    """A file shipped beside the code: ``shipped_path("migrations")``, ``shipped_path("data",
    "pcmn_accounts.csv")`` — the one place that finds them, for every caller.

    A wheel carries them inside the package (``pyproject.toml`` force-includes the migrations
    and the chart as ``komptine/migrations`` and ``komptine/data/pcmn_accounts.csv``, never the
    rest of ``data/``); a checkout (an editable install, ``PYTHONPATH=src``) keeps them at its
    root. The package's copy wins. When neither exists, the package's path comes back, and what
    reads it fails naming where a wheel carries it.
    """
    packaged = _PACKAGE_DIR.joinpath(*parts)
    if packaged.exists():
        return packaged
    checkout = _PACKAGE_DIR.parent.parent.joinpath(*parts)
    return checkout if checkout.exists() else packaged


def _read_schema_sql() -> str:
    """Read the schema.sql file from the package."""
    schema_ref = resources.files("komptine").joinpath("schema.sql")
    return schema_ref.read_text(encoding="utf-8")


def init_db(conn) -> None:
    """Apply the full schema to a database connection."""
    schema_sql = _read_schema_sql()
    conn.executescript(schema_sql)


def get_applied_migrations(conn) -> set[str]:
    """Return the set of already-applied migration names."""
    try:
        rows = conn.execute("SELECT name FROM _migrations").fetchall()
        return {row["name"] for row in rows}
    except (sqlite3.OperationalError, ValueError):
        return set()


def _split_sql_statements(sql: str) -> list[str]:
    """Split a SQL script into individual statements.

    Splits on top-level semicolons only, correctly handling:

    - single-quoted string literals (with ``''`` escapes), so a ``;`` inside a
      literal does not terminate the statement;
    - ``--`` line comments, which are skipped to end of line;
    - ``BEGIN ... END`` and ``CASE ... END`` blocks, so the inner semicolons of
      a trigger body do not split the enclosing ``CREATE TRIGGER`` statement.

    A naive ``sql.split(";")`` corrupts trigger bodies, which is why this
    exists.
    """
    statements: list[str] = []
    buf: list[str] = []
    depth = 0
    in_string = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if in_string:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":  # escaped quote
                    buf.append(sql[i + 1])
                    i += 2
                    continue
                in_string = False
            i += 1
            continue
        if ch == "'":
            in_string = True
            buf.append(ch)
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":  # line comment
            eol = sql.find("\n", i)
            i = n if eol == -1 else eol
            continue
        if ch.isalpha():  # word-boundary keyword scan for block nesting
            j = i
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            word = sql[i:j]
            upper = word.upper()
            if upper in ("BEGIN", "CASE"):
                depth += 1
            elif upper == "END" and depth > 0:
                depth -= 1
            buf.append(word)
            i = j
            continue
        if ch == ";" and depth == 0:
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def apply_migration(conn, name: str, sql: str) -> None:
    """Apply a single migration and record it.

    Tolerates the errors that only mean the statement's work is already done:
    a column or object that already exists (``schema.sql`` holds it already, or a
    run cut off half-way runs again), and "no such column" from an ``ALTER TABLE``
    (a RENAME or DROP COLUMN that already ran). Any other statement's "no such
    column" is a misspelt column, raised before the migration is recorded.

    FK enforcement is disabled for the duration so that table-rebuild
    migrations (DROP + RENAME) don't trip over intermediate states.
    """
    with contextlib.suppress(sqlite3.OperationalError, ValueError):
        conn.execute("PRAGMA foreign_keys = OFF")

    for statement in _split_sql_statements(sql):
        try:
            conn.execute(statement)
        except (sqlite3.OperationalError, ValueError) as e:
            keyword = statement.upper()
            if keyword.startswith("PRAGMA"):
                continue
            message = str(e)
            done = "duplicate column name" in message or "already exists" in message
            dropped = "no such column" in message and keyword.startswith("ALTER TABLE")
            if not (done or dropped):
                raise

    with contextlib.suppress(sqlite3.OperationalError, ValueError):
        conn.execute("PRAGMA foreign_keys = ON")

    conn.execute("INSERT INTO _migrations (name) VALUES (?)", (name,))
    conn.commit()


#: The first migration: ``schema.sql`` is the state it runs on.
FIRST_MIGRATION = "500_first_rows.sql"


_ADD_COLUMN_RE = re.compile(r"ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+(\w+)", re.IGNORECASE)


def _columns_added(migration_files: list[Path]) -> set[str]:
    """The ``table.column`` the migrations add: ``schema.sql`` holds them too, and a database
    that lacks one is not too old, it is about to get it."""
    return {
        f"{table}.{column}"
        for path in migration_files
        for table, column in _ADD_COLUMN_RE.findall(path.read_text(encoding="utf-8"))
    }


def _missing_columns(conn, pending: list[Path]) -> list[str]:
    """Missing schema columns, excluding whole tables a pending migration creates."""
    created = {
        table
        for path in pending
        for table in re.findall(
            r"^\s*CREATE TABLE IF NOT EXISTS (\w+)\s*\(",
            path.read_text(encoding="utf-8"),
            re.IGNORECASE | re.MULTILINE,
        )
    }
    reference = sqlite3.connect(":memory:")
    try:
        reference.executescript(_read_schema_sql())
        missing = []
        for (table,) in reference.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall():
            held = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            # CREATE IF NOT EXISTS cannot repair a partially present table.
            if not held and table in created:
                continue
            wanted = [row[1] for row in reference.execute(f"PRAGMA table_info({table})")]
            missing += [f"{table}.{column}" for column in wanted if column not in held]
        return missing
    finally:
        reference.close()


def _migration_files(migrations_dir: Path) -> list[Path]:
    """The migration files, in the order they run. A folder that does not exist raises: an
    install without its migrations would otherwise report a database up to date."""
    if not migrations_dir.is_dir():
        raise FileNotFoundError(
            f"no migrations folder at {migrations_dir}: the database cannot be brought up to"
            " date (a wheel carries it as komptine/migrations, a checkout at its root)"
        )
    return sorted(migrations_dir.glob("*.sql"))


def pending_migrations(conn, migrations_dir: Path) -> list[str]:
    """The migrations :func:`migrate` would apply, in their order, without changing anything."""
    files = [f.name for f in _migration_files(migrations_dir)]
    applied = get_applied_migrations(conn)
    return [name for name in files if name not in applied]


def migrate(conn, migrations_dir: Path) -> list[str]:
    """Apply all pending migrations from the given directory.

    Returns the list of newly applied migration names. A folder that does not exist raises:
    an install without its migrations would otherwise report a database brought up to date.

    A database that other migrations built, and that lacks a column ``schema.sql`` has, is
    refused before anything changes: nothing here would add the column.
    """
    migration_files = _migration_files(migrations_dir)
    applied = get_applied_migrations(conn)
    first = FIRST_MIGRATION in {f.name for f in migration_files}
    if (
        first
        and applied
        and FIRST_MIGRATION not in applied
        and (
            missing := sorted(
                set(_missing_columns(conn, [f for f in migration_files if f.name not in applied]))
                - _columns_added(migration_files)
            )
        )
    ):
        raise RuntimeError(
            "the database is older than the first schema of this version and cannot be brought"
            f" up to date: it lacks {', '.join(missing)}"
        )

    newly_applied = []

    for migration_file in migration_files:
        name = migration_file.name
        if name in applied:
            continue
        sql = migration_file.read_text(encoding="utf-8")
        apply_migration(conn, name, sql)
        newly_applied.append(name)

    return newly_applied
