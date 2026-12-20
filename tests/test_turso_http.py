import json
import sqlite3
import sys
import types
from decimal import Decimal
from types import SimpleNamespace

import anyio
import httpx
import pytest

from komptine import db as db_module
from komptine.db import _is_protocol_error, _LibsqlConnectionWrapper
from komptine.turso_http import Connection, _decode, _encode

_HttpxClient = httpx.Client  # before the remote fixture replaces it


@pytest.fixture
def remote(monkeypatch):
    """Exercise transactions on a real SQLite engine behind an HTTP boundary.

    ``fail`` makes the next request answer 503, ``boom`` makes it raise at the
    transport level, ``expire`` makes the server refuse it as an idle stream
    that was reaped (rolling back whatever it held, as the real server does).
    """
    # Any thread: the server's pool opens its connections in a worker thread.
    engine = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
    engine.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT UNIQUE, payload BLOB)")
    calls = []
    fail = []
    boom = []
    expire = []
    batch_errors = []

    def run(operation):
        kind = operation["type"]
        if kind == "get_autocommit":
            return {"type": kind, "is_autocommit": not engine.in_transaction}
        if kind == "sequence":
            engine.executescript(operation["sql"])
            return {"type": kind}
        if kind == "close":
            if engine.in_transaction:
                engine.rollback()
            return {"type": kind}
        if kind == "batch":
            results = []
            errors = []
            for step in operation["batch"]["steps"]:
                result = error = None
                condition = step.get("condition")
                if condition is None or results[condition["step"]] is not None:
                    if batch_errors:
                        engine.rollback()  # The server has lost the open transaction.
                        error = batch_errors.pop()
                    else:
                        try:
                            result = run({"type": "execute", "stmt": step["stmt"]})["result"]
                        except sqlite3.Error as exc:
                            error = {"code": exc.sqlite_errorname, "message": str(exc)}
                results.append(result)
                errors.append(error)
            return {"type": kind, "result": {"step_results": results, "step_errors": errors}}
        stmt = operation["stmt"]
        cursor = engine.execute(stmt["sql"], tuple(_decode(v) for v in stmt["args"]))
        description = cursor.description or []
        return {
            "type": kind,
            "result": {
                "cols": [{"name": c[0]} for c in description],
                "rows": [[_encode(v) for v in row] for row in cursor.fetchall()],
                "last_insert_rowid": str(cursor.lastrowid),
                "affected_row_count": max(0, cursor.rowcount),
            },
        }

    def handler(request):
        data = json.loads(request.content)
        assert data["baton"] in ("test-connection", None)
        calls.append(data)
        if boom:
            boom.clear()
            raise httpx.ConnectError("connection reset")
        if fail:
            return httpx.Response(503)
        if expire:
            expire.clear()
            if engine.in_transaction:
                engine.rollback()
            return httpx.Response(400, json={"error": "The stream has expired due to inactivity"})
        results = []
        for operation in data["requests"]:
            try:
                results.append({"type": "ok", "response": run(operation)})
            except sqlite3.Error as exc:
                results.append(
                    {
                        "type": "error",
                        "error": {"code": exc.sqlite_errorname, "message": str(exc)},
                    }
                )
        return httpx.Response(200, json={"baton": "test-connection", "results": results})

    transport = httpx.MockTransport(handler)
    client = httpx.Client(transport=transport)
    monkeypatch.setattr("komptine.turso_http.httpx.Client", lambda **kwargs: client)
    connection = Connection("libsql://unit-test.example", "test-token")
    yield SimpleNamespace(
        conn=connection,
        engine=engine,
        calls=calls,
        fail=fail,
        boom=boom,
        expire=expire,
        batch_errors=batch_errors,
        transport=transport,
    )
    connection.close()
    engine.close()


def test_commit_rollback_and_types_through_komptine_wrapper(remote):
    conn = _LibsqlConnectionWrapper(remote.conn)
    conn.execute("INSERT INTO sample VALUES (?, ?, ?)", (2**60, Decimal("123.45"), b"\x00\xff"))
    assert remote.engine.in_transaction
    row = conn.execute("SELECT * FROM sample").fetchone()
    assert row["id"] == 2**60
    assert row["value"] == "123.45"
    assert row["payload"] == b"\x00\xff"
    conn.commit()
    assert not remote.engine.in_transaction
    conn.execute("DELETE FROM sample")
    remote.conn.rollback()
    assert conn.execute("SELECT count(*) AS n FROM sample").fetchone()["n"] == 1


def test_unique_constraint_does_not_lose_transaction(remote):
    remote.conn.execute("INSERT INTO sample VALUES (1, 'first', NULL)")
    with pytest.raises(sqlite3.IntegrityError):
        remote.conn.execute("INSERT INTO sample VALUES (1, 'second', NULL)")
    remote.conn.rollback()
    assert remote.engine.execute("SELECT count(*) FROM sample").fetchone()[0] == 0


def test_a_refused_statement_through_the_wrapper_keeps_the_transaction(remote):
    """The transport raises the server's refusal of a statement as sqlite3's error, by
    its code, so the wrapper raises it at once: no reconnect loses the transaction."""
    conn = _LibsqlConnectionWrapper(remote.conn)
    reconnects = []
    conn._reconnect = lambda: reconnects.append(True)
    conn.execute("INSERT INTO sample VALUES (1, 'first', NULL)")
    with pytest.raises(sqlite3.OperationalError, match="duplicate column name"):
        conn.execute("ALTER TABLE sample ADD COLUMN value TEXT")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute("INSERT INTO sample VALUES (2, 'first', NULL)")
    conn.commit()
    assert reconnects == []
    assert remote.engine.execute("SELECT id FROM sample").fetchall() == [(1,)]


def test_ambiguous_commit_is_never_retried_or_reported_successful(remote):
    conn = _LibsqlConnectionWrapper(remote.conn)
    conn.execute("INSERT INTO sample VALUES (1, 'first', NULL)")
    remote.fail.append(True)
    before = len(remote.calls)
    with pytest.raises(sqlite3.OperationalError, match="unconfirmed"):
        conn.commit()
    assert len(remote.calls) == before + 1
    with pytest.raises(sqlite3.OperationalError, match="unconfirmed"):
        conn.commit()
    assert len(remote.calls) == before + 1


def test_batch_server_state_error_refuses_later_commit(remote):
    conn = _LibsqlConnectionWrapper(remote.conn)
    conn.execute("INSERT INTO sample VALUES (1, 'earlier write', NULL)")
    remote.batch_errors.append({"code": "TRANSACTION_TIMEOUT", "message": "transaction timed out"})
    before = len(remote.calls)
    with pytest.raises(sqlite3.OperationalError):
        conn.executemany("INSERT INTO sample(id) VALUES (?)", [(2,), (3,)])
    with pytest.raises(sqlite3.OperationalError, match="unconfirmed"):
        conn.commit()
    assert len(remote.calls) == before + 1
    assert remote.engine.execute("SELECT count(*) FROM sample").fetchone()[0] == 0


def test_batch_statement_error_leaves_earlier_steps_for_the_caller_to_roll_back(remote):
    conn = _LibsqlConnectionWrapper(remote.conn)
    insert = "INSERT INTO sample(id) VALUES (?)"
    assert conn.executemany(insert, [(1,), (2,)]).rowcount == 2
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.executemany(insert, [(3,), (1,), (4,)])
    assert remote.engine.execute("SELECT id FROM sample ORDER BY id").fetchall() == [
        (1,),
        (2,),
        (3,),
    ]
    remote.conn.rollback()
    assert remote.engine.execute("SELECT count(*) FROM sample").fetchone()[0] == 0


def test_close_rolls_back_uncommitted_changes(remote):
    remote.conn.execute("INSERT INTO sample VALUES (1, 'first', NULL)")
    remote.conn.close()
    assert remote.engine.execute("SELECT count(*) FROM sample").fetchone()[0] == 0


def test_expired_idle_stream_is_reopened_outside_a_transaction(remote):
    """A pipeline refused because the idle stream was reaped ran nothing.

    With no transaction open there is nothing to lose, so the transport
    reopens a stream and resends once — the way the native client self-heals
    — instead of killing a long-running read-only command.
    """
    remote.conn.execute("INSERT INTO sample VALUES (1, 'first', NULL)")
    remote.conn.commit()
    remote.expire.append(True)
    before = len(remote.calls)
    assert remote.conn.execute("SELECT count(*) FROM sample").fetchone()[0] == 1
    assert len(remote.calls) == before + 2  # the refused pipeline, then the resend
    assert remote.calls[-2]["baton"] == "test-connection"
    assert remote.calls[-1]["baton"] is None  # on a fresh stream
    assert not remote.conn._broken


def test_expired_stream_inside_a_transaction_is_fatal_and_never_replayed(remote):
    remote.conn.execute("INSERT INTO sample VALUES (1, 'first', NULL)")
    assert remote.conn.in_transaction
    remote.expire.append(True)
    before = len(remote.calls)
    with pytest.raises(sqlite3.OperationalError, match="transaction lost"):
        remote.conn.execute("SELECT 1")
    assert len(remote.calls) == before + 1  # no resend: the writes are gone
    with pytest.raises(sqlite3.OperationalError, match="unusable"):
        remote.conn.execute("SELECT 1")
    with pytest.raises(sqlite3.OperationalError, match="unconfirmed"):
        remote.conn.commit()
    assert remote.engine.execute("SELECT count(*) FROM sample").fetchone()[0] == 0


def test_transport_failure_is_unconfirmed_not_retried(remote):
    remote.boom.append(True)
    before = len(remote.calls)
    with pytest.raises(sqlite3.OperationalError, match="unconfirmed"):
        remote.conn.execute("SELECT 1")
    assert len(remote.calls) == before + 1
    assert remote.conn._broken


def test_error_messages_never_read_as_protocol_errors_to_the_wrapper(remote):
    """komptine.db rebuilds the connection and REPLAYS the statement on a
    protocol-error message; a lost transaction must never trigger that."""
    seen = []
    remote.conn.execute("INSERT INTO sample VALUES (1, 'first', NULL)")
    remote.expire.append(True)
    with pytest.raises(sqlite3.OperationalError) as info:
        remote.conn.execute("SELECT 1")
    seen.append(info.value)
    with pytest.raises(sqlite3.OperationalError) as info:
        remote.conn.commit()
    seen.append(info.value)
    with pytest.raises(sqlite3.OperationalError) as info:
        remote.conn.execute("SELECT 1")
    seen.append(info.value)
    fresh = Connection("libsql://unit-test.example", "test-token")
    remote.fail.append(True)
    with pytest.raises(sqlite3.OperationalError) as info:
        fresh.execute("SELECT 1")
    seen.append(info.value)
    fresh = Connection("libsql://unit-test.example", "test-token")
    remote.boom.append(True)
    with pytest.raises(sqlite3.OperationalError) as info:
        fresh.execute("SELECT 1")
    seen.append(info.value)
    assert len(seen) == 5
    assert not any(_is_protocol_error(exc) for exc in seen), [str(e) for e in seen]


def test_cursor_shim_executes_and_fetches(remote):
    cursor = remote.conn.cursor()
    assert cursor.execute("SELECT 1 AS one").fetchone() == (1,)
    assert cursor.description[0][0] == "one"
    assert cursor.execute("INSERT INTO sample VALUES (7, 'x', NULL)").lastrowid == 7
    remote.conn.rollback()


def test_a_script_through_the_wrapper_raises_its_failing_statement(remote):
    """The wrapper runs a script through the cursor (see komptine.db): the shim runs it
    as the connection does, and raises the statement the server refused."""
    conn = _LibsqlConnectionWrapper(remote.conn)
    conn.executescript("CREATE TABLE IF NOT EXISTS extra (id INTEGER);")
    with pytest.raises(sqlite3.OperationalError, match="table extra already exists"):
        conn.executescript("CREATE TABLE extra (id INTEGER);")
    assert remote.engine.execute("SELECT count(*) FROM extra").fetchone()[0] == 0


def test_cursors_iterate_their_rows_like_sqlite3s(remote):
    """``for row in conn.execute(…)`` works over HTTP too, raw and through the wrapper."""
    remote.conn.execute("INSERT INTO sample VALUES (1, 'a', NULL), (2, 'b', NULL)")
    query = "SELECT id, value FROM sample ORDER BY id"
    assert list(remote.conn.execute(query)) == [(1, "a"), (2, "b")]
    assert [row for row in remote.conn.cursor().execute(query)] == [(1, "a"), (2, "b")]
    wrapped = _LibsqlConnectionWrapper(remote.conn)
    assert [row["value"] for row in wrapped.execute(query)] == ["a", "b"]
    remote.conn.rollback()


def test_close_survives_a_transport_failure(remote):
    remote.conn.execute("SELECT 1")  # opens a stream
    remote.boom.append(True)
    remote.conn.close()  # must not raise: shutdown is best effort
    assert remote.conn._closed


# ---------------------------------------------------------------------------
# The server's pool over this transport (komptine.db._Pool)
# ---------------------------------------------------------------------------


def _sent_sql(remote) -> list[str]:
    requests = [op for call in remote.calls for op in call["requests"]]
    return [op["stmt"]["sql"] for op in requests if op["type"] == "execute"]


@pytest.fixture
def pool(remote, monkeypatch):
    """A server pool of one connection; each one it opens is a new HTTP connection,
    with a client of its own to the same fake server."""
    monkeypatch.setattr(
        "komptine.turso_http.httpx.Client",
        lambda **kwargs: _HttpxClient(transport=remote.transport),
    )
    monkeypatch.setattr(
        db_module, "_connect_raw", lambda database, auth_token="": Connection(database, auth_token)
    )
    pool = db_module._Pool(1, 1.0, "libsql://unit-test.example", "test-token")
    yield pool
    pool.close()


def test_a_request_left_open_is_rolled_back_on_the_server_and_its_connection_lent_again(
    remote, pool
):
    lease = anyio.run(pool.lend)
    raw = lease.conn._conn
    lease.conn.execute("INSERT INTO sample VALUES (1, 'never committed', NULL)")
    assert remote.engine.in_transaction

    assert pool.give_back(lease) is True
    assert not remote.engine.in_transaction
    assert "ROLLBACK" in _sent_sql(remote)
    assert "COMMIT" not in _sent_sql(remote)
    again = anyio.run(pool.lend)
    assert again.conn._conn is raw
    assert again.conn.execute("SELECT count(*) AS n FROM sample").fetchone()["n"] == 0
    assert pool.give_back(again) is False


def test_a_rollback_without_an_answer_closes_the_connection_never_retried(remote, pool):
    lease = anyio.run(pool.lend)
    raw = lease.conn._conn
    lease.conn.execute("INSERT INTO sample VALUES (1, 'never committed', NULL)")
    remote.boom.append(True)  # the ROLLBACK gets no answer: its outcome is unconfirmed
    before = len(remote.calls)

    assert pool.give_back(lease) is False
    assert len(remote.calls) == before + 1  # one attempt, never retried
    assert raw._closed
    assert "COMMIT" not in _sent_sql(remote)  # never committed: the server reaps the stream
    fresh = anyio.run(pool.lend)
    assert fresh.conn._conn is not raw
    pool.give_back(fresh)


def test_an_unconfirmed_outcome_closes_the_connection_even_without_a_transaction(remote, pool):
    lease = anyio.run(pool.lend)
    raw = lease.conn._conn
    remote.fail.append(True)
    with pytest.raises(sqlite3.OperationalError, match="unconfirmed") as info:
        lease.conn.execute("SELECT 1")
    assert not _is_protocol_error(info.value)  # the wrapper did not replay it either
    remote.fail.clear()
    assert raw.unusable and not raw.in_transaction

    assert pool.give_back(lease) is False
    assert raw._closed
    fresh = anyio.run(pool.lend)
    assert fresh.conn._conn is not raw
    assert fresh.conn.execute("SELECT 1 AS one").fetchone()["one"] == 1
    assert pool.give_back(fresh) is False


# ---------------------------------------------------------------------------
# Transport selection (komptine.db._connect_raw)
# ---------------------------------------------------------------------------


def _fake_libsql(tag="native"):
    return types.SimpleNamespace(
        connect=lambda database, auth_token="": (tag, database, auth_token)
    )


def test_connect_raw_prefers_native_libsql(monkeypatch):
    monkeypatch.setitem(sys.modules, "libsql", _fake_libsql())
    monkeypatch.delenv("KOMPTINE_DB_TRANSPORT", raising=False)
    monkeypatch.setattr("komptine.turso_http.connect", lambda database, auth_token="": "http")
    assert db_module._connect_raw("libsql://db.example", "t") == (
        "native",
        "libsql://db.example",
        "t",
    )


def test_connect_raw_falls_back_to_http_only_on_windows(monkeypatch):
    monkeypatch.setitem(sys.modules, "libsql", None)  # import raises ModuleNotFoundError
    monkeypatch.delenv("KOMPTINE_DB_TRANSPORT", raising=False)
    monkeypatch.setattr(
        "komptine.turso_http.connect", lambda database, auth_token="": ("http", database)
    )
    monkeypatch.setattr(sys, "platform", "win32")
    assert db_module._connect_raw("libsql://db.example", "t") == ("http", "libsql://db.example")
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(RuntimeError, match="libsql extension is not installed"):
        db_module._connect_raw("libsql://db.example", "t")


def test_connect_raw_honours_an_explicit_transport(monkeypatch):
    monkeypatch.setitem(sys.modules, "libsql", _fake_libsql())
    monkeypatch.setattr("komptine.turso_http.connect", lambda database, auth_token="": "http")
    monkeypatch.setenv("KOMPTINE_DB_TRANSPORT", "http")
    assert db_module._connect_raw("libsql://db.example") == "http"
    monkeypatch.setenv("KOMPTINE_DB_TRANSPORT", "native")
    assert db_module._connect_raw("libsql://db.example")[0] == "native"
    monkeypatch.setitem(sys.modules, "libsql", None)
    with pytest.raises(RuntimeError, match="not installed"):
        db_module._connect_raw("libsql://db.example")
    monkeypatch.setenv("KOMPTINE_DB_TRANSPORT", "bogus")
    with pytest.raises(RuntimeError, match="KOMPTINE_DB_TRANSPORT"):
        db_module._connect_raw("libsql://db.example")
