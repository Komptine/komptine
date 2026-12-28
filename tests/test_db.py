"""Tests for database initialization and migration."""

from __future__ import annotations

import re
import sqlite3
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import komptine.db as db_module
from komptine.db import (
    FIRST_MIGRATION,
    _LibsqlConnectionWrapper,
    _split_sql_statements,
    apply_migration,
    close_cached_connection,
    get_applied_migrations,
    get_connection,
    get_memory_connection,
    init_db,
    migrate,
    pending_migrations,
    shipped_path,
)


def test_init_db_creates_all_tables(db_conn):
    """All expected tables are created by init_db."""
    cursor = db_conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    tables = {row["name"] for row in cursor.fetchall()}

    expected = {
        "_migrations",
        "accounts",
        "bank_transactions",
        "documents",
        "document_vat_lines",
        "journal_entries",
        "journal_entry_lines",
        "allocations",
        "exchange_rates",
        "vat_submissions",
        "counterparty_rules",
    }
    assert expected.issubset(tables), f"Missing tables: {expected - tables}"


def test_init_db_is_idempotent(db_conn):
    """Calling init_db twice does not raise."""
    init_db(db_conn)  # second call
    cursor = db_conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    tables = {row["name"] for row in cursor.fetchall()}
    assert "accounts" in tables


def test_foreign_keys_enabled(db_conn):
    """Foreign keys pragma is ON."""
    row = db_conn.execute("PRAGMA foreign_keys").fetchone()
    assert row[0] == 1


def test_row_factory(db_conn):
    """Rows are accessible by column name."""
    db_conn.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
        ("100", "Capital", "equity"),
    )
    row = db_conn.execute("SELECT code, label FROM accounts WHERE code='100'").fetchone()
    assert row["code"] == "100"
    assert row["label"] == "Capital"


def test_decimal_round_trip(db_conn):
    """Decimal values survive storage and retrieval as TEXT."""
    db_conn.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
        ("550", "Bank", "asset"),
    )
    # Use bank_transactions to test decimal storage
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, import_batch, bank_ref) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-15", "2025-01-15", str(Decimal("1234.56")), "batch1", "ref1"),
    )
    row = db_conn.execute("SELECT amount FROM bank_transactions WHERE bank_ref='ref1'").fetchone()
    amount = Decimal(row["amount"])
    assert amount == Decimal("1234.56")
    assert isinstance(amount, Decimal)


def test_migration_tracking(db_conn):
    """Applied migrations are tracked in _migrations table."""
    assert get_applied_migrations(db_conn) == set()

    apply_migration(db_conn, "001_test.sql", "-- noop")
    assert "001_test.sql" in get_applied_migrations(db_conn)


def test_a_failed_migration_is_not_recorded(db_conn):
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        apply_migration(db_conn, "900_bad.sql", "UPDATE no_such_table SET x = 1;")
    assert "900_bad.sql" not in get_applied_migrations(db_conn)


def test_a_misspelt_column_on_a_migrated_database_raises_and_is_not_recorded():
    """On a migrated database "no such column" is a typo, never the final schema.

    Tolerated, the statement was skipped and the migration recorded as applied
    on every company's database.
    """
    conn = get_memory_connection()
    init_db(conn)
    apply_migration(conn, "001_first.sql", "-- noop")  # the database is migrated
    with TemporaryDirectory() as tmpdir:
        (Path(tmpdir) / "002_typo.sql").write_text("UPDATE documents SET is_vod = 1;")
        with pytest.raises(sqlite3.OperationalError, match="no such column"):
            migrate(conn, Path(tmpdir))
    assert "002_typo.sql" not in get_applied_migrations(conn)


def test_migrate_refuses_a_folder_that_does_not_exist(tmp_path):
    """An install without its migrations is not reported as a database brought up to date."""
    conn = get_memory_connection()
    init_db(conn)
    with pytest.raises(FileNotFoundError, match="no migrations folder"):
        migrate(conn, tmp_path / "absent")
    assert get_applied_migrations(conn) == set()


def test_a_shipped_file_is_the_package_s_copy_else_the_checkout_s(tmp_path, monkeypatch):
    """`pip install .` puts the migrations and the chart in the package; a checkout at its root."""
    package = tmp_path / "src" / "komptine"
    package.mkdir(parents=True)
    (tmp_path / "migrations").mkdir()
    monkeypatch.setattr(db_module, "_PACKAGE_DIR", package)
    assert db_module.shipped_path("migrations") == tmp_path / "migrations"  # a checkout
    (package / "migrations").mkdir()
    assert db_module.shipped_path("migrations") == package / "migrations"  # a wheel
    # Neither: the package's path, where a wheel carries it, for the reader's error to name.
    chart = package / "data" / "pcmn_accounts.csv"
    assert db_module.shipped_path("data", "pcmn_accounts.csv") == chart


def test_every_caller_finds_the_checkout_s_files():
    import komptine
    from komptine import workspace
    from komptine.accounts import BUNDLED_PCMN_CSV

    root = Path(__file__).resolve().parent.parent
    if Path(komptine.__file__).resolve().parent != root / "src" / "komptine":
        pytest.skip("komptine is an installed package here: it finds its own copy of the files")
    assert workspace.MIGRATIONS_DIR == db_module.shipped_path("migrations") == root / "migrations"
    assert BUNDLED_PCMN_CSV == workspace.PCMN_CSV == root / "data" / "pcmn_accounts.csv"


def test_the_wheel_carries_the_migrations_and_the_chart_alone():
    """Never the rest of data/: it holds client files."""
    tomllib = pytest.importorskip("tomllib")
    root = Path(__file__).resolve().parent.parent
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    wheel = project["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel["force-include"] == {
        "migrations": "komptine/migrations",
        "data/pcmn_accounts.csv": "komptine/data/pcmn_accounts.csv",
    }


def test_migrate_applies_pending():
    """migrate() applies SQL files from a directory in order."""
    conn = get_memory_connection()
    init_db(conn)

    with TemporaryDirectory() as tmpdir:
        migrations_dir = Path(tmpdir)
        (migrations_dir / "001_first.sql").write_text(
            "CREATE TABLE IF NOT EXISTS test_one (id INTEGER PRIMARY KEY);"
        )
        (migrations_dir / "002_second.sql").write_text(
            "CREATE TABLE IF NOT EXISTS test_two (id INTEGER PRIMARY KEY);"
        )

        applied = migrate(conn, migrations_dir)
        assert applied == ["001_first.sql", "002_second.sql"]

        # Tables exist
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "test_one" in tables
        assert "test_two" in tables

        # Running again applies nothing
        applied_again = migrate(conn, migrations_dir)
        assert applied_again == []

    conn.close()


def test_split_sql_respects_trigger_bodies():
    """A CREATE TRIGGER with semicolons in its BEGIN...END body is one statement."""
    sql = (
        "CREATE TABLE t (id INTEGER);\n"
        "CREATE TRIGGER trg BEFORE INSERT ON t\n"
        "BEGIN\n"
        "    SELECT RAISE(ABORT, 'no; way');\n"
        "    SELECT 1;\n"
        "END;\n"
        "CREATE TABLE u (id INTEGER);"
    )
    statements = _split_sql_statements(sql)
    assert len(statements) == 3
    assert statements[0].startswith("CREATE TABLE t")
    assert statements[1].startswith("CREATE TRIGGER trg")
    # the inner semicolons and the one inside the string literal stay in the body
    assert "RAISE(ABORT, 'no; way')" in statements[1]
    assert statements[1].rstrip().endswith("END")
    assert statements[2].startswith("CREATE TABLE u")


def test_split_sql_strips_line_comments():
    """Full-line and trailing -- comments are removed; trailing ; in comments ignored."""
    sql = (
        "-- a leading comment with ; semicolon\n"
        "CREATE TABLE t (id INTEGER); -- trailing ; comment\n"
        "CREATE TABLE u (id INTEGER);"
    )
    statements = _split_sql_statements(sql)
    assert len(statements) == 2
    assert statements[0].startswith("CREATE TABLE t")
    assert statements[1].startswith("CREATE TABLE u")


def test_migrate_applies_trigger_migration():
    """A migration file containing a multi-statement trigger applies cleanly."""
    conn = get_memory_connection()
    init_db(conn)

    with TemporaryDirectory() as tmpdir:
        migrations_dir = Path(tmpdir)
        (migrations_dir / "001_trigger.sql").write_text(
            "-- guard against deletes\n"
            "CREATE TABLE IF NOT EXISTS guarded (id INTEGER PRIMARY KEY);\n"
            "CREATE TRIGGER IF NOT EXISTS trg_guard\n"
            "BEFORE DELETE ON guarded\n"
            "BEGIN\n"
            "    SELECT RAISE(ABORT, 'cannot delete; protected');\n"
            "END;\n"
        )

        applied = migrate(conn, migrations_dir)
        assert applied == ["001_trigger.sql"]

        triggers = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            ).fetchall()
        }
        assert "trg_guard" in triggers

    conn.close()


def test_migrate_skips_already_applied():
    """migrate() skips migrations that were already applied."""
    conn = get_memory_connection()
    init_db(conn)

    with TemporaryDirectory() as tmpdir:
        migrations_dir = Path(tmpdir)
        (migrations_dir / "001_first.sql").write_text("-- first")

        migrate(conn, migrations_dir)

        # Add a new migration
        (migrations_dir / "002_second.sql").write_text("-- second")
        applied = migrate(conn, migrations_dir)
        assert applied == ["002_second.sql"]

    conn.close()


# ---------------------------------------------------------------------------
# Connection caching tests
# ---------------------------------------------------------------------------


class _FakeRawConn:
    """Minimal stand-in for a raw libsql connection."""

    def execute(self, sql, params=()):
        return self

    def close(self):
        self.closed = True

    @property
    def description(self):
        return ()

    def fetchone(self):
        return None

    def fetchall(self):
        return []


def _make_fake_connection():
    """Build a _LibsqlConnectionWrapper around a fake raw connection."""
    return _LibsqlConnectionWrapper(_FakeRawConn())


def test_get_connection_returns_cached_instance():
    """Subsequent get_connection() calls return the same object."""
    saved = db_module._cached_connection
    try:
        fake = _make_fake_connection()
        db_module._cached_connection = fake
        assert get_connection() is fake
        assert get_connection() is fake
    finally:
        db_module._cached_connection = saved


def test_close_cached_connection_clears_cache():
    """close_cached_connection() closes the real conn and resets the cache."""
    saved = db_module._cached_connection
    try:
        fake = _make_fake_connection()
        db_module._cached_connection = fake
        close_cached_connection()
        assert db_module._cached_connection is None
        assert getattr(fake._conn, "closed", False)
    finally:
        db_module._cached_connection = saved


def test_wrapper_close_is_noop():
    """Calling close() on the wrapper does not close the underlying conn."""
    raw = _FakeRawConn()
    wrapper = _LibsqlConnectionWrapper(raw)
    wrapper.close()
    assert not getattr(raw, "closed", False)


def test_wrapper_close_real_closes_underlying():
    """_close_real() actually closes the underlying connection."""
    raw = _FakeRawConn()
    wrapper = _LibsqlConnectionWrapper(raw)
    wrapper._close_real()
    assert raw.closed


# ---------------------------------------------------------------------------
# Named-parameter conversion tests
# ---------------------------------------------------------------------------


def test_named_to_positional_basic():
    """Named :param placeholders are converted to positional ? markers."""
    from komptine.db import _named_to_positional

    sql = "INSERT INTO t (a, b) VALUES (:a, :b)"
    params = {"a": 1, "b": "hello"}
    new_sql, new_params = _named_to_positional(sql, params)
    assert new_sql == "INSERT INTO t (a, b) VALUES (?, ?)"
    assert new_params == (1, "hello")


def test_named_to_positional_repeated():
    """A named parameter used twice produces two positional entries."""
    from komptine.db import _named_to_positional

    sql = "SELECT * FROM t WHERE a = :x OR b = :x"
    params = {"x": 42}
    new_sql, new_params = _named_to_positional(sql, params)
    assert new_sql == "SELECT * FROM t WHERE a = ? OR b = ?"
    assert new_params == (42, 42)


def test_execute_with_dict_params(db_conn):
    """execute() transparently handles dict params with named SQL."""
    db_conn.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES (:code, :label, :type)",
        {"code": "200", "label": "Test", "type": "asset"},
    )
    row = db_conn.execute("SELECT label FROM accounts WHERE code='200'").fetchone()
    assert row["label"] == "Test"


# ---------------------------------------------------------------------------
# SQLITE_BUSY retry tests
# ---------------------------------------------------------------------------


def test_execute_retries_on_sqlite_busy():
    """_execute_with_retry retries on SQLITE_BUSY and succeeds after transient failures."""
    import sqlite3

    call_count = 0

    class _BusyThenOkConn:
        def execute(self, sql, params=()):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise sqlite3.OperationalError("SQLite error: database is locked (SQLITE_BUSY)")
            return _FakeRawConn()

        def close(self):
            pass

        @property
        def description(self):
            return ()

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    wrapper = _LibsqlConnectionWrapper(_BusyThenOkConn())
    # Patch out the exponential-backoff sleep so the retry logic is exercised
    # without the real wall-clock delay (0.25 + 0.5s here).
    with patch("time.sleep"):
        wrapper.execute("SELECT 1")
    assert call_count == 3


def test_execute_raises_after_max_busy_retries():
    """_execute_with_retry gives up after max retries on persistent SQLITE_BUSY."""
    import sqlite3

    call_count = 0

    class _AlwaysBusyConn:
        def execute(self, sql, params=()):
            nonlocal call_count
            call_count += 1
            raise sqlite3.OperationalError("SQLite error: database is locked (SQLITE_BUSY)")

        def close(self):
            pass

        @property
        def description(self):
            return ()

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    wrapper = _LibsqlConnectionWrapper(_AlwaysBusyConn())
    # Patch out the exponential-backoff sleep so persistent-BUSY give-up is
    # exercised without the real ~7.75s of accumulated backoff delay.
    with patch("time.sleep"):
        try:
            wrapper.execute("SELECT 1")
            raise AssertionError("Should have raised OperationalError")
        except sqlite3.OperationalError:
            pass
    assert call_count == 6


def test_execute_does_not_retry_non_busy_errors():
    """Non-BUSY OperationalErrors are raised immediately without retry."""
    import sqlite3

    call_count = 0

    class _SyntaxErrorConn:
        def execute(self, sql, params=()):
            nonlocal call_count
            call_count += 1
            raise sqlite3.OperationalError("near 'SELEKT': syntax error")

        def close(self):
            pass

        @property
        def description(self):
            return ()

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    wrapper = _LibsqlConnectionWrapper(_SyntaxErrorConn())
    try:
        wrapper.execute("SELEKT 1")
        raise AssertionError("Should have raised OperationalError")
    except sqlite3.OperationalError:
        pass
    assert call_count == 1


# ---------------------------------------------------------------------------
# Hrana / stream protocol-error reconnect tests
# ---------------------------------------------------------------------------
#
# Reproduces the production wedge: a Turso stream expires mid-computation and
# every subsequent statement returns a Hrana protocol error
# ("failed to parse http request: invalid token") until the connection is
# rebuilt.  _execute_with_retry must detect that class, force a fresh
# connection, and retry — rather than propagate a 500 and stay wedged.


class _ProtocolErrorThenOkConn:
    """Raises a Hrana protocol error for the first *fail_times* executes.

    After that, and after any ``_reconnect`` swap, executes succeed.  Records
    every execute so tests can assert the total number of physical attempts.
    """

    def __init__(self, message: str, fail_times: int = 1):
        self._message = message
        self._fail_times = fail_times
        self.calls = 0

    def execute(self, sql, params=()):
        self.calls += 1
        if self.calls <= self._fail_times:
            # libsql surfaces every error as a plain ValueError.
            raise ValueError(self._message)
        return _FakeRawConn()

    def close(self):
        self.closed = True

    @property
    def description(self):
        return ()

    def fetchone(self):
        return None

    def fetchall(self):
        return []


def _patch_reconnect(wrapper, healthy_conn):
    """Replace wrapper._reconnect with a no-network swap to *healthy_conn*.

    Returns a callable that reports how many times reconnect fired.
    """
    counter = {"n": 0}

    def _fake_reconnect():
        counter["n"] += 1
        wrapper._conn = healthy_conn

    wrapper._reconnect = _fake_reconnect
    return counter


_PROTOCOL_MESSAGES = [
    "Hrana: api error: status=400 ... Protocol error: failed to parse http request: invalid token",
    "Hrana: stream expired",
    "stream not found",
    "Protocol error: failed to parse http request",
]


def test_is_protocol_error_matches_known_markers():
    """The predicate flags every wedge signature and ignores ordinary SQL errors."""
    from komptine.db import _is_protocol_error

    for msg in _PROTOCOL_MESSAGES:
        assert _is_protocol_error(ValueError(msg)), msg
    assert not _is_protocol_error(ValueError("near 'SELEKT': syntax error"))
    assert not _is_protocol_error(ValueError("UNIQUE constraint failed: t.id"))


def test_execute_reconnects_on_protocol_error_and_succeeds():
    """A first-execute Hrana protocol error triggers a reconnect, then succeeds."""
    for msg in _PROTOCOL_MESSAGES:
        wedged = _ProtocolErrorThenOkConn(msg, fail_times=1)
        wrapper = _LibsqlConnectionWrapper(wedged)
        healthy = _FakeRawConn()
        reconnects = _patch_reconnect(wrapper, healthy)

        wrapper.execute("SELECT 1")  # must not raise

        # One failed attempt on the wedged conn, one reconnect, retry on healthy.
        assert wedged.calls == 1, msg
        assert reconnects["n"] == 1, msg
        assert wrapper._conn is healthy, msg


def test_execute_reconnects_multiple_times_then_succeeds():
    """Repeated protocol errors reconnect up to the bound before giving up."""
    # Fail on the first two executes; a fresh conn is swapped in each time by
    # the patched reconnect, but that fresh conn keeps failing until fail_times
    # is exhausted, so two reconnects are driven, then a success.
    wedged = _ProtocolErrorThenOkConn("Protocol error: invalid token", fail_times=2)
    wrapper = _LibsqlConnectionWrapper(wedged)
    reconnects = {"n": 0}

    def _fake_reconnect():
        reconnects["n"] += 1
        # Keep the same wedged conn so its internal counter keeps advancing.

    wrapper._reconnect = _fake_reconnect

    wrapper.execute("SELECT 1")  # must not raise

    assert wedged.calls == 3  # 2 failures + 1 success
    assert reconnects["n"] == 2


def test_execute_gives_up_after_max_reconnects():
    """A permanently wedged stream raises and invalidates the cached connection."""
    import sqlite3

    saved = db_module._cached_connection
    try:
        wedged = _ProtocolErrorThenOkConn(
            "Protocol error: failed to parse http request", fail_times=99
        )
        wrapper = _LibsqlConnectionWrapper(wedged)
        db_module._cached_connection = wrapper
        reconnects = _patch_reconnect(wrapper, wedged)  # reconnect never helps

        try:
            wrapper.execute("SELECT 1")
            raise AssertionError("Should have raised on a permanently wedged stream")
        except (sqlite3.OperationalError, ValueError):
            pass

        # 3 reconnect attempts bounded; cache invalidated so the next
        # get_connection() builds a brand-new wrapper.
        assert reconnects["n"] == 3
        assert db_module._cached_connection is None
    finally:
        db_module._cached_connection = saved


def test_commit_reconnects_on_protocol_error_and_raises():
    """A protocol error during commit rebuilds the connection but still raises.

    Retrying the commit on a fresh connection would silently drop the lost
    transaction, so commit must surface the failure while healing the wedge.
    """

    class _CommitWedgeConn:
        def __init__(self):
            self.commits = 0

        def commit(self):
            self.commits += 1
            raise ValueError(
                "Hrana: api error: status=400 ... Protocol error: "
                "failed to parse http request: invalid token"
            )

        def close(self):
            pass

    wedged = _CommitWedgeConn()
    wrapper = _LibsqlConnectionWrapper(wedged)
    healthy = _FakeRawConn()
    reconnects = _patch_reconnect(wrapper, healthy)

    try:
        wrapper.commit()
        raise AssertionError("commit should have raised after a protocol error")
    except Exception:
        pass

    assert wedged.commits == 1  # not retried on the fresh connection
    assert reconnects["n"] == 1
    assert wrapper._conn is healthy  # connection healed for subsequent ops


def test_protocol_error_takes_precedence_over_busy_backoff():
    """A protocol error reconnects immediately without consuming busy retries."""
    wedged = _ProtocolErrorThenOkConn("stream expired", fail_times=1)
    wrapper = _LibsqlConnectionWrapper(wedged)
    healthy = _FakeRawConn()
    _patch_reconnect(wrapper, healthy)

    # Should return promptly (no exponential-backoff sleeps for a reconnect).
    wrapper.execute("SELECT 1")
    assert wedged.calls == 1
    assert wrapper._conn is healthy


# ---------------------------------------------------------------------------
# A statement the server refused is not a wedged stream
# ---------------------------------------------------------------------------
#
# The native client raises the server's refusal of a statement as a Hrana stream
# error, which the ``hrana`` marker read as a wedge: the wrapper reconnected and
# replayed it three times, and a reconnect is a new stream, which loses what the
# open transaction held.

# What Turso answers to ``komptine db init`` when a column already exists.
_DUPLICATE_COLUMN = (
    'Hrana: `stream error: `Error { message: "SQLite error: duplicate column name: '
    'revoked_at", code: "SQLITE_UNKNOWN" }``'
)
# The server's answer on a stream it reaped (libsql-server's StreamExpired), as
# the native client raises it.
_STREAM_EXPIRED = (
    'Hrana: `api error: `status=400 Bad Request, body={"message":"The stream has '
    'expired due to inactivity","code":"STREAM_EXPIRED"}``'
)


def _refused(message: str, code: str) -> ValueError:
    """The native client's error for a statement the server refused with *code*."""
    debug = message.replace("\\", "\\\\").replace('"', '\\"')
    return ValueError(f'Hrana: `stream error: `Error {{ message: "{debug}", code: "{code}" }}``')


class _NativeStream:
    """libsql-python on one server stream, over a real SQLite file.

    Like the native client it sends ``BEGIN`` before a DML statement in autocommit
    mode, reports the server's ``in_transaction``, and raises every error as a
    ``ValueError``: a statement SQLite refused as a Hrana stream error carrying the
    server's code.  Closing it ends the stream, which rolls back what it held.
    ``reaped`` makes the next statement fail as on a stream the server reaped.
    """

    def __init__(self, path: str) -> None:
        self._db = sqlite3.connect(path, isolation_level=None)
        self.reaped = False

    @property
    def in_transaction(self) -> bool:
        return self._db.in_transaction

    def execute(self, sql, params=()):
        if self.reaped:
            self.reaped = False
            raise ValueError(_STREAM_EXPIRED)
        if not self._db.in_transaction and re.match(r"\s*(INSERT|UPDATE|DELETE)\b", sql, re.I):
            self._db.execute("BEGIN")
        try:
            return self._db.execute(sql, params)
        except sqlite3.Error as exc:
            # libsql-server names SQLITE_ERROR "SQLITE_UNKNOWN".
            constraint = isinstance(exc, sqlite3.IntegrityError)
            code = "SQLITE_CONSTRAINT" if constraint else "SQLITE_UNKNOWN"
            raise _refused(f"SQLite error: {exc}", code) from None

    def executescript(self, sql):
        self._db.executescript(sql)

    def cursor(self):
        return self._db.cursor()  # a script may run through it too

    def commit(self):
        if self._db.in_transaction:
            self.execute("COMMIT")

    def rollback(self):
        if self._db.in_transaction:
            self.execute("ROLLBACK")

    def close(self):
        self._db.close()


@pytest.fixture
def native(tmp_path, monkeypatch):
    """A Turso wrapper over :class:`_NativeStream`; each reconnect opens a new stream."""
    path = str(tmp_path / "books.db")
    streams: list[_NativeStream] = []

    def _connect(database, auth_token=""):
        streams.append(_NativeStream(path))
        return streams[-1]

    monkeypatch.setattr(db_module, "_connect_raw", _connect)
    url = "libsql://books.example"
    wrapper = _LibsqlConnectionWrapper(_connect(url), url)
    monkeypatch.setattr(db_module, "_cached_connection", wrapper)
    yield SimpleNamespace(wrapper=wrapper, streams=streams, path=path)
    for stream in streams:
        stream.close()


def _committed(path: str, sql: str) -> list[tuple]:
    """What another connection reads: the rows committed."""
    reader = sqlite3.connect(path)
    try:
        return reader.execute(sql).fetchall()
    finally:
        reader.close()


def test_the_servers_code_tells_a_refused_statement_from_a_lost_stream():
    from komptine.db import _is_protocol_error, _is_statement_error, _statement_error_code

    refused = [
        (ValueError(_DUPLICATE_COLUMN), "SQLITE_UNKNOWN"),
        (
            _refused("SQLite error: UNIQUE constraint failed: t.v", "SQLITE_CONSTRAINT"),
            "SQLITE_CONSTRAINT",
        ),
        (
            _refused(
                'SQL input error: near "SELEKT": syntax error (at offset 0)', "SQL_INPUT_ERROR"
            ),
            "SQL_INPUT_ERROR",
        ),
        (_refused("Arguments do not match SQL parameters", "ARGS_INVALID"), "ARGS_INVALID"),
    ]
    for exc, code in refused:
        assert (_statement_error_code(exc), _is_protocol_error(exc)) == (code, False), exc
    # A script's first failing statement (libsql's execute_batch): the message alone.
    for msg in (
        "Hrana: `api error: `SQLite error: table entries already exists``",
        "Hrana: `api error: `SQL input error: no such column: nope (at offset 7)``",
    ):
        exc = ValueError(msg)
        assert (_is_statement_error(exc), _is_protocol_error(exc)) == (True, False), msg

    lost = [_STREAM_EXPIRED, "Hrana: `http error: `connection reset by peer``", *_PROTOCOL_MESSAGES]
    for msg in lost:
        exc = ValueError(msg)
        assert (_is_statement_error(exc), _is_protocol_error(exc)) == (False, True), msg
    # The server's own state is not the statement's error either.
    assert _statement_error_code(_refused("Transaction timed out", "TRANSACTION_TIMEOUT")) is None


def test_a_tolerated_migration_error_reconnects_nothing_and_loses_nothing(native):
    """``komptine db init``: a "duplicate column name" a migration tolerates reconnects
    nothing. A reconnect is a new stream: what the migration ran before it would be
    lost, and the migration would be recorded all the same."""
    conn = native.wrapper
    conn.execute("CREATE TABLE _migrations (name TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, revoked_at TEXT)")

    apply_migration(
        conn,
        "900_sessions.sql",
        "INSERT INTO sessions (id) VALUES (1);\n"
        "ALTER TABLE sessions ADD COLUMN revoked_at TEXT;\n"  # the schema has it already
        "INSERT INTO sessions (id) VALUES (2);\n",
    )

    assert len(native.streams) == 1  # never reconnected
    assert _committed(native.path, "SELECT id FROM sessions ORDER BY id") == [(1,), (2,)]
    assert _committed(native.path, "SELECT name FROM _migrations") == [("900_sessions.sql",)]
    assert not conn._uncertain
    assert db_module._cached_connection is conn


def test_a_refused_statement_keeps_what_the_open_transaction_held(native):
    conn = native.wrapper
    conn.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO sample VALUES (1)")

    with pytest.raises(sqlite3.OperationalError, match="no such table: missing"):
        conn.execute("SELECT * FROM missing")
    conn.execute("INSERT INTO sample VALUES (2)")
    conn.commit()

    assert len(native.streams) == 1
    assert _committed(native.path, "SELECT id FROM sample ORDER BY id") == [(1,), (2,)]


def test_a_constraint_the_server_reports_is_an_integrity_error(native, tmp_path):
    """``seed_accounts`` skips a code the chart holds already on IntegrityError. On
    Turso the duplicate first reconnected three times, so the accounts inserted
    before it were lost, though counted as inserted."""
    from komptine.accounts import seed_accounts

    conn = native.wrapper
    init_db(conn)
    conn.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES ('6100', 'Loyers', 'expense')"
    )
    conn.commit()
    chart = tmp_path / "chart.csv"
    chart.write_text(
        "code,label,account_type\n"
        "6000,Achats,expense\n"
        "6100,Loyers,expense\n"
        "6200,Personnel,expense\n",
        encoding="utf-8",
    )

    assert seed_accounts(conn, chart) == (2, 1)

    assert len(native.streams) == 1
    assert _committed(native.path, "SELECT code FROM accounts ORDER BY code") == [
        ("6000",),
        ("6100",),
        ("6200",),
    ]


def test_a_trigger_abort_is_an_integrity_error_as_on_sqlite3(native):
    """The closed-year guards are triggers: ``RAISE(ABORT, …)`` is SQLITE_CONSTRAINT."""
    for conn in (native.wrapper, get_memory_connection()):  # Turso, then sqlite3
        conn.execute("CREATE TABLE entries (year INTEGER)")
        conn.execute(
            "CREATE TRIGGER closed_year BEFORE INSERT ON entries "
            "BEGIN SELECT RAISE(ABORT, 'Cannot modify a closed fiscal year'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="closed fiscal year"):
            conn.execute("INSERT INTO entries VALUES (2025)")
    assert len(native.streams) == 1


def test_a_commit_the_server_refuses_raises_and_leaves_the_connection_usable(native):
    """A deferred foreign key fails at COMMIT and SQLite keeps the transaction open:
    the connection is not in doubt, so the server's pool rolls it back and lends it
    again instead of closing it."""
    conn = native.wrapper
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
    conn.execute(
        "CREATE TABLE child (id INTEGER PRIMARY KEY, "
        "parent_id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)"
    )
    conn.execute("INSERT INTO child VALUES (1, 99)")

    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY constraint failed"):
        conn.commit()

    assert len(native.streams) == 1
    assert not conn._uncertain
    assert conn._rollback_for_reuse() is True
    assert _committed(native.path, "SELECT count(*) FROM child") == [(0,)]


def test_a_stream_the_server_reaped_still_reconnects(native):
    conn = native.wrapper
    native.streams[-1].reaped = True

    assert conn.execute("SELECT 1").fetchone()[0] == 1

    assert len(native.streams) == 2  # one reconnect, the statement run on the new stream


# ---------------------------------------------------------------------------
# RenderCacheConnection tests
# ---------------------------------------------------------------------------


class _CountingConn:
    """Wrap a real sqlite3 connection and count physical execute() calls.

    Lets tests assert that a render cache hit never reaches the underlying
    connection, while still exercising real SQL / row semantics.
    """

    def __init__(self):
        import sqlite3

        self._raw = sqlite3.connect(":memory:")
        self._raw.row_factory = sqlite3.Row
        self.exec_count = 0

    def execute(self, sql, params=()):
        self.exec_count += 1
        return self._raw.execute(sql, params)

    def commit(self):
        return self._raw.commit()

    def rollback(self):
        return self._raw.rollback()

    def cursor(self):
        return self._raw.cursor()


def _seed_counting_conn():
    raw = _CountingConn()
    raw.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
    raw.execute("INSERT INTO t(id, v) VALUES (1, 'a'), (2, 'b'), (3, 'c')")
    raw.exec_count = 0  # ignore setup statements
    return raw


def test_render_cache_serves_repeat_select_from_cache():
    """An identical SELECT is executed once; the second call is a cache hit."""
    from komptine.db import RenderCacheConnection

    raw = _seed_counting_conn()
    conn = RenderCacheConnection(raw)

    first = [tuple(r) for r in conn.execute("SELECT id, v FROM t ORDER BY id").fetchall()]
    second = [tuple(r) for r in conn.execute("SELECT id, v FROM t ORDER BY id").fetchall()]

    assert first == second == [(1, "a"), (2, "b"), (3, "c")]
    assert raw.exec_count == 1  # second call served from cache
    assert conn.hits == 1 and conn.misses == 1


def test_render_cache_keys_on_params():
    """Different bound parameters are cached independently, not conflated."""
    from komptine.db import RenderCacheConnection

    raw = _seed_counting_conn()
    conn = RenderCacheConnection(raw)

    assert [tuple(r) for r in conn.execute("SELECT v FROM t WHERE id=?", (2,))] == [("b",)]
    assert [tuple(r) for r in conn.execute("SELECT v FROM t WHERE id=?", (3,))] == [("c",)]
    assert raw.exec_count == 2  # distinct params => distinct round trips


def test_render_cache_replay_cursor_is_independent_per_call():
    """Each cache hit yields a fresh cursor with its own read position."""
    from komptine.db import RenderCacheConnection

    raw = _seed_counting_conn()
    conn = RenderCacheConnection(raw)

    cur1 = conn.execute("SELECT id, v FROM t ORDER BY id")  # miss
    assert tuple(cur1.fetchone()) == (1, "a")
    assert [tuple(r) for r in cur1.fetchall()] == [(2, "b"), (3, "c")]

    # A second hit starts fresh and supports iteration from the top.
    cur2 = conn.execute("SELECT id, v FROM t ORDER BY id")  # hit
    assert [tuple(r) for r in cur2] == [(1, "a"), (2, "b"), (3, "c")]
    assert raw.exec_count == 1


def test_render_cache_preserves_row_name_access():
    """Cached rows keep sqlite3.Row column-name access."""
    from komptine.db import RenderCacheConnection

    raw = _seed_counting_conn()
    conn = RenderCacheConnection(raw)

    conn.execute("SELECT id, v FROM t WHERE id=?", (1,)).fetchone()  # miss, cache it
    row = conn.execute("SELECT id, v FROM t WHERE id=?", (1,)).fetchone()  # hit
    assert row["v"] == "a" and row["id"] == 1


def test_render_cache_write_flushes_cache():
    """A non-SELECT statement invalidates the cache (read-your-writes)."""
    from komptine.db import RenderCacheConnection

    raw = _seed_counting_conn()
    conn = RenderCacheConnection(raw)

    assert conn.execute("SELECT COUNT(*) AS n FROM t").fetchone()["n"] == 3  # miss
    conn.execute("INSERT INTO t(id, v) VALUES (4, 'd')")  # write => flush
    # The cached COUNT must NOT be served; a fresh read sees the new row.
    assert conn.execute("SELECT COUNT(*) AS n FROM t").fetchone()["n"] == 4


def test_render_cache_non_select_returns_live_cursor():
    """Writes bypass the cache and expose the real cursor (lastrowid, rowcount)."""
    from komptine.db import RenderCacheConnection

    raw = _seed_counting_conn()
    conn = RenderCacheConnection(raw)

    cur = conn.execute("INSERT INTO t(id, v) VALUES (5, 'e')")
    assert cur.lastrowid == 5


def test_render_cache_close_delegates_to_the_wrapped_connection():
    """close() closes what it wraps: a no-op on the shared Turso wrapper, real on SQLite."""
    import sqlite3

    from komptine.db import RenderCacheConnection

    raw = _seed_counting_conn()
    raw.close = lambda: None  # the shared wrapper's close() is a no-op
    conn = RenderCacheConnection(raw)
    conn.close()
    assert conn.execute("SELECT COUNT(*) AS n FROM t").fetchone()["n"] == 3

    local = sqlite3.connect(":memory:")  # local mode: one connection per request
    RenderCacheConnection(local).close()
    with pytest.raises(sqlite3.ProgrammingError):
        local.execute("SELECT 1")


def test_freeze_params_handles_sequences_and_dicts():
    """_freeze_params produces stable hashable keys for tuples, lists and dicts."""
    from komptine.db import _freeze_params

    assert _freeze_params((1, "a")) == (1, "a")
    assert _freeze_params([1, [2, 3]]) == (1, (2, 3))
    assert _freeze_params({"b": 3, "a": [1, 2]}) == (("a", (1, 2)), ("b", 3))


# ---------------------------------------------------------------------------
# Authentication failures fail loud; reconnects stay on their own database
# ---------------------------------------------------------------------------

_AUTH_MESSAGES = [
    'Hrana: `api error: `status=400 Bad Request, body={"error":"JWT error: InvalidToken"}',
    "Unauthorized",
    "authentication failed",
    "permission denied",
]


def test_auth_errors_are_not_protocol_errors():
    """A rejected credential is not a wedged stream — retrying cannot fix it.

    The server phrases it ``JWT error: InvalidToken``, which the ``invalid
    token``/``hrana`` protocol markers would otherwise swallow.
    """
    from komptine.db import _is_auth_error, _is_protocol_error

    for msg in _AUTH_MESSAGES:
        assert _is_auth_error(ValueError(msg)), msg
        assert not _is_protocol_error(ValueError(msg)), msg

    # The HTTP-parse error that merely *mentions* a token stays a protocol error.
    parse_err = "Protocol error: failed to parse http request: invalid token"
    assert not _is_auth_error(ValueError(parse_err))
    assert _is_protocol_error(ValueError(parse_err))


def test_execute_raises_immediately_on_auth_error_without_reconnecting():
    """A bad token surfaces at once instead of being retried into silence."""
    import sqlite3

    wedged = _ProtocolErrorThenOkConn(_AUTH_MESSAGES[0], fail_times=1)
    wrapper = _LibsqlConnectionWrapper(wedged)
    reconnects = _patch_reconnect(wrapper, _FakeRawConn())

    try:
        wrapper.execute("SELECT 1")
    except (sqlite3.OperationalError, ValueError) as exc:
        assert "jwt" in str(exc).lower()
    else:  # pragma: no cover - the call must raise
        raise AssertionError("a rejected credential must not be swallowed")

    assert reconnects["n"] == 0, "no reconnect should be attempted for an auth failure"
    assert wedged.calls == 1


def test_reconnect_returns_to_its_own_database_not_the_environment(monkeypatch):
    """A direct connection reconnects to ITS url/token, never the ambient env.

    Reading ``TURSO_DATABASE_URL`` inside ``_reconnect`` would redirect the
    intercompany reconciliation's remote handle to the LOCAL database on its
    first protocol error, so each company would be compared to itself and every
    cross-company check would pass.
    """
    monkeypatch.setenv("TURSO_DATABASE_URL", "libsql://local-company.db.example")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "local-token")

    opened: list[tuple[str, str]] = []

    def _fake_connect(database, auth_token=""):
        opened.append((database, auth_token))
        return _FakeRawConn()

    monkeypatch.setattr(db_module, "_connect_raw", _fake_connect)

    wrapper = _LibsqlConnectionWrapper(
        _FakeRawConn(), "libsql://remote-company.db.example", "remote-token"
    )
    wrapper._reconnect()

    assert opened == [("libsql://remote-company.db.example", "remote-token")]


def test_wrapper_defaults_to_environment_when_no_url_given(monkeypatch):
    """The cached-connection path keeps its existing behaviour."""
    monkeypatch.setenv("TURSO_DATABASE_URL", "libsql://local-company.db.example")
    wrapper = _LibsqlConnectionWrapper(_FakeRawConn())
    assert wrapper._url == "libsql://local-company.db.example"


_READONLY_MESSAGE = (
    'Hrana: `stream error: `Error { message: "Operation was blocked: SQL write '
    "operations are forbidden (current session doesn't have write permission)\", "
    'code: "BLOCKED" }`'
)


def test_readonly_refusal_is_not_a_protocol_error():
    """A read-only token's refusal is a decision, not a wedged stream."""
    from komptine.db import _is_protocol_error, _is_readonly_error

    assert _is_readonly_error(ValueError(_READONLY_MESSAGE))
    assert not _is_protocol_error(ValueError(_READONLY_MESSAGE))


def test_direct_connection_tolerates_readonly_pragma_refusal(monkeypatch):
    """A read-only intercompany token must still yield a usable connection.

    ``PRAGMA foreign_keys=ON`` is refused as a write, but foreign-key
    enforcement is a write-time concern and this handle cannot write.
    """
    from komptine.db import get_direct_connection

    class _ReadOnlyConn(_FakeRawConn):
        def execute(self, sql, params=()):
            if sql.strip().upper().startswith("PRAGMA"):
                raise ValueError(_READONLY_MESSAGE)
            return super().execute(sql, params)

    monkeypatch.setattr(db_module, "_connect_raw", lambda database, auth_token="": _ReadOnlyConn())
    conn = get_direct_connection("libsql://remote.db.example", "ro-token")
    assert conn._url == "libsql://remote.db.example"
    conn.execute("SELECT 1")  # reads still work


def test_direct_connection_still_raises_other_pragma_failures(monkeypatch):
    """Only the read-only refusal is tolerated; real failures propagate."""
    from komptine.db import get_direct_connection

    class _BrokenConn(_FakeRawConn):
        def execute(self, sql, params=()):
            raise ValueError("disk I/O error")

    monkeypatch.setattr(db_module, "_connect_raw", lambda database, auth_token="": _BrokenConn())
    try:
        get_direct_connection("libsql://remote.db.example", "tok")
    except Exception as exc:
        assert "disk i/o error" in str(exc).lower()
    else:  # pragma: no cover
        raise AssertionError("a genuine pragma failure must propagate")


# ---------------------------------------------------------------------------
# The Turso wrapper's cursor iterates its rows like sqlite3's
# ---------------------------------------------------------------------------


def test_the_turso_wrappers_cursor_iterates_like_sqlite3s(tmp_path):
    """``for row in conn.execute(…)`` works on a Turso connection: ``komptine doctor``,
    ``doctor done``, GET /doctor and ``doc ingest --plan`` iterate cursors. The same
    wrapper class sits here over a local SQLite file whose raw rows are tuples, as
    libsql's are: no network."""
    import datetime
    import sqlite3

    from pypdf import PdfWriter

    from komptine import doctor, ingest
    from komptine.docparse import PARSE_MODEL
    from komptine.journal import JournalEntryLine, create_journal_entry
    from tests.test_vat_filing import Books

    db_file = tmp_path / "books.db"
    seed = sqlite3.connect(str(db_file))
    seed.row_factory = sqlite3.Row
    init_db(seed)
    Books(seed)
    seed.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('name', 'Exemple SRL')")
    create_journal_entry(
        seed,
        "2025-03-10",
        "OD",
        "x",
        [
            JournalEntryLine("6100", Decimal("100"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("100")),
        ],
    )
    seed.commit()

    conn = _LibsqlConnectionWrapper(sqlite3.connect(str(db_file)), url="libsql://t.example")
    cursor = conn.execute("SELECT value FROM (SELECT 1 AS value UNION SELECT 2 UNION SELECT 3)")
    assert cursor.fetchone()["value"] == 1
    assert [row["value"] for row in cursor] == [2, 3]  # from where fetchone left it
    assert list(cursor) == [] and cursor.fetchone() is None

    today = datetime.date(2026, 3, 1)
    mark = doctor.mark_done(conn, 2025, "06", note="reviewed", username="agent", today=today)
    conn.commit()
    assert (mark.step, mark.books) == ("06", doctor.books_fingerprint(conn, 2025, "06"))
    assert mark.books == doctor.books_fingerprint(seed, 2025, "06")  # the same on every transport
    diagnosis = doctor.diagnose(conn, 2025, today=today, linked_conn=None)
    assert {s.step: s.status for s in diagnosis.steps}["06"] == "done"
    assert doctor.default_year(conn, today) == 2025

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    with (inbox / "facture.pdf").open("wb") as out:
        writer.write(out)
    plan = ingest.scan(conn, inbox, merge=set(), prices=ingest.PRICES[PARSE_MODEL])
    assert [(f.path, f.status) for f in plan.files] == [("facture.pdf", "to_store")]
    seed.close()


# ---------------------------------------------------------------------------
# A script raises its failing statement on every transport
# ---------------------------------------------------------------------------


class _LibsqlPythonConnection:
    """libsql-python on a remote database, as far as a script goes: a SQLite file.

    Its ``executescript`` drops the error of the script it ran (``let _ = …``); its
    cursor's raises it, worded as libsql reports a script's first failing statement.
    """

    def __init__(self, path: str) -> None:
        import sqlite3

        self._db = sqlite3.connect(path, isolation_level=None)

    def execute(self, sql, params=()):
        return self._db.execute(sql, params)

    def executescript(self, sql):
        import contextlib

        with contextlib.suppress(ValueError):
            self.cursor().executescript(sql)

    def cursor(self):
        return _LibsqlPythonCursor(self._db)

    def close(self):
        self._db.close()


class _LibsqlPythonCursor:
    def __init__(self, db) -> None:
        self._db = db

    def executescript(self, sql):
        import sqlite3

        try:
            self._db.executescript(sql)  # stops at the failing statement, as libsql's batch
        except sqlite3.Error as exc:
            raise ValueError(f"Hrana: `api error: `SQLite error: {exc}``") from None
        return self


def test_a_script_raises_its_failing_statement_on_native_turso(tmp_path, monkeypatch):
    """libsql-python's ``Connection.executescript`` drops the error of the script it
    ran, and libsql skips the statements after the failing one: on Turso, ``komptine db
    init`` left the schema half done without a word. The wrapper goes through the
    cursor, whose ``executescript`` raises."""
    import sqlite3

    path = str(tmp_path / "books.db")
    monkeypatch.setattr(
        db_module, "_connect_raw", lambda database, auth_token="": _LibsqlPythonConnection(path)
    )
    monkeypatch.setattr(db_module, "_cached_connection", None)
    raw = _LibsqlPythonConnection(path)
    script = "CREATE TABLE entries (id INTEGER); CREATE TABLE entries (id INTEGER);"
    raw.executescript(script)  # what init_db went through: no error
    conn = _LibsqlConnectionWrapper(raw, "libsql://books.example")

    with pytest.raises(sqlite3.OperationalError, match="table entries already exists"):
        conn.executescript(script)

    init_db(conn)
    init_db(conn)  # again: every schema.sql statement is CREATE … IF NOT EXISTS
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert {"accounts", "journal_entries", "entries"} <= tables


#: Ten amounts whose SQLite REAL sum is 5499999.649999999, not 5,499,999.65.
_DRIFTING_AMOUNTS = [
    "100000.01", "200000.00", "299999.99", "399999.98", "499999.97",
    "599999.96", "699999.95", "799999.94", "899999.93", "999999.92",
]  # fmt: skip


def test_money_sums_are_exact_to_the_cent(db_conn):
    """A REAL sum drifts below the cent; ``sql_money_sum`` does not."""
    from komptine.db import sql_money_sum

    db_conn.execute("CREATE TABLE amounts (debit TEXT, credit TEXT)")
    db_conn.executemany("INSERT INTO amounts VALUES (?, '0.03')", [(a,) for a in _DRIFTING_AMOUNTS])
    real, total, net = db_conn.execute(
        "SELECT SUM(CAST(debit AS REAL)), "
        f"{sql_money_sum('debit')}, {sql_money_sum('debit', minus='credit')} FROM amounts"
    ).fetchone()
    assert Decimal(str(real)) != Decimal("5499999.65")  # the drift this guards against
    assert Decimal(str(total)) == Decimal("5499999.65")
    assert Decimal(str(net)) == Decimal("5499999.35")
    empty = f"SELECT {sql_money_sum('debit')} FROM amounts WHERE 0"
    assert db_conn.execute(empty).fetchone()[0] is None


def test_the_pending_migrations_are_those_migrate_applies(tmp_path):
    (tmp_path / "001_first.sql").write_text("CREATE TABLE ran (n INTEGER);\n")
    (tmp_path / "002_next.sql").write_text("INSERT INTO ran VALUES (2);\n")
    conn = get_memory_connection()
    init_db(conn)
    assert pending_migrations(conn, tmp_path) == ["001_first.sql", "002_next.sql"]
    assert migrate(conn, tmp_path) == ["001_first.sql", "002_next.sql"]
    assert pending_migrations(conn, tmp_path) == []
    with pytest.raises(FileNotFoundError, match="no migrations folder"):
        pending_migrations(conn, tmp_path / "missing")


def test_a_database_that_lacks_a_column_of_the_first_schema_is_refused():
    """Nothing here would add the column: it is refused before anything changes."""
    conn = get_memory_connection()
    init_db(conn)
    conn.execute("INSERT INTO _migrations (name) VALUES ('100_other.sql')")
    conn.execute("ALTER TABLE playbook_steps DROP COLUMN books_fingerprint")
    with pytest.raises(RuntimeError, match=r"it lacks playbook_steps\.books_fingerprint"):
        migrate(conn, shipped_path("migrations"))
    assert get_applied_migrations(conn) == {"100_other.sql"}


def test_a_database_with_every_column_of_the_first_schema_goes_on():
    conn = get_memory_connection()
    init_db(conn)
    conn.execute("INSERT INTO _migrations (name) VALUES ('100_other.sql')")
    assert FIRST_MIGRATION in migrate(conn, shipped_path("migrations"))


def test_a_database_of_an_older_history_gets_the_columns_later_migrations_add():
    """``schema.sql`` holds a column a later migration adds. A database that other migrations
    built and that lacks it is not « older than the first schema »: it is about to get it."""
    conn = get_memory_connection()
    init_db(conn)
    conn.execute("ALTER TABLE vehicles DROP COLUMN order_date")
    conn.execute("INSERT INTO _migrations (name) VALUES ('100_other.sql')")

    applied = migrate(conn, shipped_path("migrations"))

    assert {FIRST_MIGRATION, "502_vehicle_order_date.sql"} <= set(applied)
    assert "order_date" in {row["name"] for row in conn.execute("PRAGMA table_info(vehicles)")}


def test_older_history_can_install_the_dated_vat_table():
    conn = get_memory_connection()
    init_db(conn)
    conn.execute("INSERT INTO _migrations (name) VALUES ('100_other.sql')")
    conn.execute("DROP TABLE account_vat_deductibility_periods")
    assert "504_account_vat_deductibility.sql" in migrate(conn, shipped_path("migrations"))
    assert conn.execute("SELECT COUNT(*) FROM account_vat_deductibility_periods").fetchone()[0] == 0


def test_the_first_migration_is_the_first_file():
    files = sorted(path.name for path in shipped_path("migrations").glob("*.sql"))
    assert files[0] == FIRST_MIGRATION


# ---------------------------------------------------------------------------
# The Turso wrapper is a connection like sqlite3's
# ---------------------------------------------------------------------------


def test_the_turso_wrapper_rolls_back_like_sqlite3(tmp_path):
    """Error paths call ``conn.rollback()``; the wrapper has it, and the open writes go.
    The wrapper sits over a local SQLite file, as in the cursor test above: no network."""
    raw = sqlite3.connect(str(tmp_path / "books.db"))
    raw.execute("CREATE TABLE t(v TEXT)")
    raw.commit()
    conn = _LibsqlConnectionWrapper(raw)
    conn.execute("INSERT INTO t(v) VALUES ('kept')")
    conn.commit()
    conn.execute("INSERT INTO t(v) VALUES ('gone')")

    conn.rollback()

    assert [row[0] for row in conn.execute("SELECT v FROM t")] == ["kept"]
    raw.close()


def test_a_rollback_on_a_lost_stream_reconnects_and_does_not_raise():
    """A lost stream took the transaction with it: the rollback's purpose is met. The
    connection is rebuilt and marked uncertain, so the pool never lends it again, and the
    caller's own error is the one that surfaces."""

    class _LostStream(_FakeRawConn):
        def rollback(self):
            raise ValueError("Hrana: `stream not found`")

    wrapper = _LibsqlConnectionWrapper(_LostStream())
    with patch.object(_LibsqlConnectionWrapper, "_reconnect") as reconnect:
        wrapper.rollback()
    reconnect.assert_called_once()
    assert wrapper._uncertain is True


def test_a_rollback_that_fails_for_another_reason_raises():
    class _Broken(_FakeRawConn):
        def rollback(self):
            raise RuntimeError("disk I/O error")

    with pytest.raises(RuntimeError, match="disk I/O error"):
        _LibsqlConnectionWrapper(_Broken()).rollback()


def test_every_connection_method_the_code_calls_exists_on_the_turso_wrapper():
    """The tests run on sqlite3; a method the wrapper lacks fails on Turso alone."""
    import ast

    called: set[str] = set()
    for path in (Path(db_module.__file__).parent).glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "conn"
                and not node.func.attr.startswith("_")
            ):
                called.add(node.func.attr)
    assert {"execute", "commit", "rollback", "close"} <= called
    assert sorted(name for name in called if not hasattr(_LibsqlConnectionWrapper, name)) == []


def test_a_turso_row_unpacks_floats_as_decimals():
    """``a, b = row`` gives what ``row[0], row[1]`` give."""
    from komptine.db import _LibsqlRow

    row = _LibsqlRow((("amount",), ("label",)), (1.5, "x"))
    amount, label = row
    assert isinstance(amount, Decimal) and amount == Decimal("1.5")
    assert (amount, label) == (row[0], row[1])


def test_render_cache_forgets_its_reads_after_a_rollback():
    from komptine.db import RenderCacheConnection

    raw = _seed_counting_conn()
    raw.commit()
    conn = RenderCacheConnection(raw)
    conn.execute("INSERT INTO t(id, v) VALUES (4, 'd')")
    assert len(conn.execute("SELECT id FROM t").fetchall()) == 4

    conn.rollback()

    assert len(conn.execute("SELECT id FROM t").fetchall()) == 3


def test_render_cache_forgets_its_reads_when_a_cursor_is_taken():
    """A cursor writes past the cache: taking one drops what was cached."""
    from komptine.db import RenderCacheConnection

    raw = _seed_counting_conn()
    conn = RenderCacheConnection(raw)
    assert len(conn.execute("SELECT id FROM t").fetchall()) == 3

    conn.cursor().execute("DELETE FROM t WHERE id = 3")

    assert len(conn.execute("SELECT id FROM t").fetchall()) == 2
