"""Each server request has a database connection of its own.

On a Turso database the server lends every request a connection from a small
pool per worker (``komptine.db.lend_connection``) for the whole request, the auth
middleware included (``api._RequestConnection``, the outermost middleware), and
takes it back once the response has been sent, rolling back what the request
left uncommitted.  These tests run the app on that shape: ``TURSO_DATABASE_URL``
set, and ``db._connect_raw`` opening a separate ``sqlite3`` connection to one
temp-file database each time komptine opens a connection, so connections are
independent, with a transaction each, as Turso's are.  sqlite3 opens an
implicit transaction before a DML statement and holds it until ``commit()``, as
both Turso transports do, and one connection writes at a time, as on Turso: a
second writer waits for the first.  See ``design/db-transport.md``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient
from starlette.background import BackgroundTask

import komptine.auth as auth_module
from komptine import db as db_module
from komptine.api import create_app
from tests.dbtemplate import apply_schema

DOC = "a" * 32
OTHER = "b" * 32
URL = "libsql://books.test"


def _seed(conn) -> None:
    """Two purchase documents; DOC funds a payment and carries VAT-return grids."""
    for doc_id in (DOC, OTHER):
        conn.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, "
            "is_void, not_invoice_or_assimilated, description) "
            "VALUES (?, ?, 'purchase_invoice', 'Alpha NV', ?, '2023-06-14', "
            "'1000.00', '210.00', '1210.00', ?, 0, 0, 'Original')",
            (doc_id, f"hash-{doc_id}", f"DOC-{doc_id[:4]}", f"{doc_id}.pdf"),
        )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, '21', '1000.00', '210.00', '82')",
        (DOC,),
    )
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, currency, bank_ref, import_batch) "
        "VALUES (1, 'BE00000000000001', '2023-06-20', '2023-06-20', '-1210.00', 'EUR', "
        "'REF-1', 'test')"
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (1, ?, '1210.00')",
        (DOC,),
    )
    conn.commit()


class _Raw:
    """One raw connection as the wrapper sees Turso's, over sqlite3.

    ``refuse_rollback`` makes its rollback raise, as an unanswered one does;
    the shared ``wedged`` switch makes every statement but a PRAGMA fail as on
    a wedged stream.
    """

    def __init__(self, path, wedged: threading.Event) -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._wedged = wedged
        self.refuse_rollback = False
        self.closed = False

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction

    def execute(self, sql, params=()):
        if self._wedged.is_set() and not sql.startswith("PRAGMA"):
            raise ValueError("Hrana: stream not found")
        return self._conn.execute(sql, params)

    def executemany(self, sql, params_list):
        return self._conn.executemany(sql, params_list)

    def executescript(self, sql):
        return self._conn.executescript(sql)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        if self.refuse_rollback:
            raise sqlite3.OperationalError("Turso response unavailable; outcome is unconfirmed")
        self._conn.rollback()

    def cursor(self):
        return self._conn.cursor()

    def close(self) -> None:
        self.closed = True
        self._conn.close()  # rolls back what was never committed, as Turso does


@pytest.fixture
def books(tmp_path, monkeypatch):
    """The app, not started, on a Turso-shaped database; ``opened`` lists the
    raw connections komptine opened, the startup checks' cached one aside."""
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    monkeypatch.setenv("TURSO_DATABASE_URL", URL)
    for key in ("TURSO_AUTH_TOKEN", "KOMPTINE_DB_TRANSPORT", "KOMPTINE_DB_POOL_SIZE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("KOMPTINE_DB_POOL_TIMEOUT", "5")

    path = tmp_path / "books.db"
    setup = sqlite3.connect(path)
    apply_schema(setup)
    _seed(setup)
    setup.close()

    wedged = threading.Event()
    opened: list[_Raw] = []

    def connect_raw(database: str, auth_token: str = "") -> _Raw:
        assert database == URL
        raw = _Raw(path, wedged)
        opened.append(raw)
        return raw

    monkeypatch.setattr(db_module, "_connect_raw", connect_raw)
    monkeypatch.setattr(db_module, "_pool", None)
    cached = db_module._LibsqlConnectionWrapper(_Raw(path, wedged), URL, "")
    monkeypatch.setattr(db_module, "_cached_connection", cached)

    def committed(sql: str, params=()) -> list:
        """What another connection reads: only what was committed."""
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    app = create_app()

    def commit():
        """Any later request's commit, which persisted what others left pending."""
        db_module.get_connection().commit()
        return {"ok": True}

    _route(app, "/test/commit", commit)
    yield SimpleNamespace(app=app, path=path, opened=opened, wedged=wedged, committed=committed)
    db_module.close_pool()
    db_module.close_cached_connection()
    for raw in opened:
        if not raw.closed:
            raw.close()


@pytest.fixture
def client(books):
    with TestClient(books.app, raise_server_exceptions=False) as client:
        yield client


def _route(app, path: str, endpoint, method: str = "POST") -> None:
    app.add_api_route(path, endpoint, methods=[method])


def _describe(doc_id: str, text: str) -> None:
    """One write on the request's connection, as a handler makes it."""
    db_module.get_connection().execute(
        "UPDATE documents SET description = ? WHERE id = ?", (text, doc_id)
    )


def _descriptions(books) -> tuple[str, str]:
    rows = books.committed("SELECT id, description FROM documents ORDER BY id")
    return tuple(r["description"] for r in rows)  # DOC sorts before OTHER


def _in_thread(call):
    """Run *call* (a request) in a thread; join it, then read ``result['response']``."""
    result: dict = {}
    thread = threading.Thread(target=lambda: result.setdefault("response", call()))
    thread.start()
    return thread, result


# ---------------------------------------------------------------------------
# A request that writes and does not commit leaves nothing behind
# ---------------------------------------------------------------------------


def test_a_refused_patch_leaves_nothing_for_the_next_commit(books, client):
    # PATCH writes the metadata and its audit row before the not-invoice writer
    # refuses (the document still funds a payment): 400.
    resp = client.patch(
        f"/documents/{DOC}",
        json={
            "description": "Renamed by a refused request",
            "not_invoice_or_assimilated": True,
            "not_invoice_reason": "offerte",
        },
    )
    assert resp.status_code == 400, resp.text
    assert "allocation" in resp.json()["detail"]

    # A later request that commits, on the very connection the refused one used.
    resp = client.patch(f"/documents/{OTHER}", json={"description": "Renamed"})
    assert resp.status_code == 200, resp.text

    assert len(books.opened) == 1
    assert _descriptions(books) == ("Original", "Renamed")
    rows = books.committed("SELECT entity_id FROM audit_log")
    assert [r["entity_id"] for r in rows] == [OTHER]


def test_a_dashboard_request_that_crashes_after_writing_leaves_nothing(books, client):
    from komptine.dashboard import _conn

    def write_then_crash(request: Request):
        conn = _conn(request)  # the dashboard's render cache over the request's connection
        try:
            conn.execute("UPDATE documents SET description = 'half done' WHERE id = ?", (DOC,))
            raise RuntimeError("crash after the first write")
        finally:
            conn.close()

    _route(books.app, "/dashboard/test/write-then-crash", write_then_crash)

    assert client.post("/dashboard/test/write-then-crash").status_code == 500
    assert client.patch(f"/documents/{OTHER}", json={"description": "Renamed"}).status_code == 200
    assert _descriptions(books) == ("Original", "Renamed")


@pytest.mark.parametrize("how", ["http-exception", "error-response", "success"])
def test_what_a_request_never_committed_is_rolled_back_and_logged(books, client, caplog, how):
    def write_and_answer():
        _describe(DOC, "never committed")
        if how == "http-exception":
            raise HTTPException(409, "refused after the first write")
        if how == "error-response":
            return JSONResponse({"detail": "refused"}, status_code=422)
        return {"ok": True}  # forgot its commit: no later commit, anyone's, saves it now

    _route(books.app, "/test/write-and-answer", write_and_answer)

    with caplog.at_level(logging.WARNING, logger="komptine.api"):
        status = client.post("/test/write-and-answer").status_code
    assert status == {"http-exception": 409, "error-response": 422, "success": 200}[how]
    assert f"POST /test/write-and-answer ended ({status}) with a transaction open" in caplog.text
    assert client.patch(f"/documents/{OTHER}", json={"description": "Renamed"}).status_code == 200
    assert _descriptions(books) == ("Original", "Renamed")
    assert len(books.opened) == 1 and not books.opened[0].closed  # rolled back, lent again


def test_writes_committed_before_the_failure_stay(books, client):
    def commit_then_fail():
        _describe(DOC, "committed")
        db_module.get_connection().commit()
        _describe(OTHER, "never committed")
        raise HTTPException(400, "refused after a commit")

    _route(books.app, "/test/commit-then-fail", commit_then_fail)

    assert client.post("/test/commit-then-fail").status_code == 400
    assert client.post("/test/commit").status_code == 200
    assert _descriptions(books) == ("committed", "Original")


def test_an_open_explicit_transaction_does_not_reach_the_next_request(books, client):
    def begin_then_refuse():
        conn = db_module.get_connection()
        conn.execute("BEGIN")
        conn.execute("DELETE FROM allocations")
        raise HTTPException(409, "refused inside an explicit transaction")

    def begin_and_commit():
        conn = db_module.get_connection()
        conn.execute("BEGIN")  # refused, were the open transaction still there
        conn.execute("UPDATE documents SET description = 'rebooked' WHERE id = ?", (OTHER,))
        conn.commit()
        return {"ok": True}

    _route(books.app, "/test/begin-then-refuse", begin_then_refuse)
    _route(books.app, "/test/begin-and-commit", begin_and_commit)

    assert client.post("/test/begin-then-refuse").status_code == 409
    assert client.post("/test/begin-and-commit").status_code == 200
    assert len(books.opened) == 1  # the same connection, rolled back in between
    assert books.committed("SELECT count(*) AS n FROM allocations")[0]["n"] == 1
    assert _descriptions(books) == ("Original", "rebooked")


def test_a_response_body_that_fails_after_writing_leaves_nothing(books, client):
    def broken_stream():
        def body():
            _describe(DOC, "half streamed")
            yield b"partial"
            raise RuntimeError("the body failed")

        return StreamingResponse(body())

    _route(books.app, "/test/broken-stream", broken_stream, method="GET")

    # The response had started (200) when the body raised.
    assert client.get("/test/broken-stream").content == b"partial"
    assert client.post("/test/commit").status_code == 200
    assert _descriptions(books) == ("Original", "Original")


def test_a_streaming_body_and_a_background_task_keep_the_requests_connection(books, client):
    seen = {}

    def stream():
        seen["handler"] = db_module.get_connection()

        def body():
            conn = db_module.get_connection()
            seen["body"] = conn
            row = conn.execute("SELECT description FROM documents WHERE id = ?", (DOC,)).fetchone()
            yield row["description"].encode()
            _describe(DOC, "streamed")
            conn.commit()

        return StreamingResponse(body())

    def refuse_then_commit_in_background():
        def task():
            seen["task"] = db_module.get_connection()
            _describe(OTHER, "in background")
            db_module.get_connection().commit()

        return JSONResponse({"detail": "refused"}, status_code=400, background=BackgroundTask(task))

    _route(books.app, "/test/stream", stream, method="GET")
    _route(books.app, "/test/background", refuse_then_commit_in_background)

    assert client.get("/test/stream").content == b"Original"
    assert seen["body"] is seen["handler"]
    assert client.post("/test/background").status_code == 400
    assert _descriptions(books) == ("streamed", "in background")


# ---------------------------------------------------------------------------
# Concurrent requests never touch each other's transaction
# ---------------------------------------------------------------------------


def test_one_requests_commit_never_persists_anothers_writes(books, client):
    wrote, fail = threading.Event(), threading.Event()

    def write_then_fail():
        _describe(OTHER, "never committed")
        wrote.set()
        assert fail.wait(10)
        raise HTTPException(409, "refused after writing")

    def read_and_commit():
        conn = db_module.get_connection()
        row = conn.execute("SELECT description FROM documents WHERE id = ?", (OTHER,)).fetchone()
        conn.commit()  # on one shared connection, this persisted the other request's write
        return {"description": row["description"]}

    _route(books.app, "/test/write-then-fail", write_then_fail)
    _route(books.app, "/test/read-and-commit", read_and_commit, method="GET")

    thread, result = _in_thread(lambda: client.post("/test/write-then-fail"))
    assert wrote.wait(10)
    resp = client.get("/test/read-and-commit")
    assert (resp.status_code, resp.json()) == (200, {"description": "Original"})
    fail.set()
    thread.join(10)

    assert result["response"].status_code == 409
    assert _descriptions(books) == ("Original", "Original")


def test_one_requests_rollback_never_drops_anothers_writes(books, client):
    wrote, proceed = threading.Event(), threading.Event()

    def write_then_commit():
        _describe(OTHER, "committed")
        wrote.set()
        assert proceed.wait(10)
        db_module.get_connection().commit()
        return {"ok": True}

    def roll_back_its_own():
        conn = db_module.get_connection()
        conn.execute("BEGIN")  # as auto_book_bank_to_account, which rolls back on error
        conn.execute("SELECT count(*) FROM documents").fetchone()
        conn.execute("ROLLBACK")
        conn.execute("SAVEPOINT dry_run")  # as the entities dry runs
        conn.execute("SELECT count(*) FROM entities").fetchone()
        conn.execute("ROLLBACK TO dry_run")
        conn.execute("RELEASE dry_run")
        return {"ok": True}

    _route(books.app, "/test/write-then-commit", write_then_commit)
    _route(books.app, "/test/roll-back-its-own", roll_back_its_own)

    thread, result = _in_thread(lambda: client.post("/test/write-then-commit"))
    assert wrote.wait(10)
    assert client.post("/test/roll-back-its-own").status_code == 200
    proceed.set()
    thread.join(10)

    assert result["response"].status_code == 200
    assert _descriptions(books) == ("Original", "committed")


def test_a_failure_leaves_a_concurrent_reader_and_a_committed_request_alone(books, client):
    # The shared connection is not retired on such a failure: every request in
    # flight on it would answer 500.
    read, committed, go = threading.Event(), threading.Event(), threading.Event()

    def read_then_wait():
        conn = db_module.get_connection()
        row = conn.execute("SELECT description FROM documents WHERE id = ?", (DOC,)).fetchone()
        read.set()
        assert go.wait(10)
        conn.execute("SELECT 1").fetchone()
        return {"description": row["description"]}

    def commit_then_wait():
        _describe(DOC, "committed")
        db_module.get_connection().commit()
        committed.set()
        assert go.wait(10)
        db_module.get_connection().execute("SELECT 1").fetchone()
        return {"ok": True}

    def write_then_fail():
        _describe(OTHER, "never committed")
        raise HTTPException(409, "refused after writing")

    _route(books.app, "/test/read-then-wait", read_then_wait, method="GET")
    _route(books.app, "/test/commit-then-wait", commit_then_wait)
    _route(books.app, "/test/write-then-fail", write_then_fail)

    reader, read_result = _in_thread(lambda: client.get("/test/read-then-wait"))
    assert read.wait(10)
    committer, commit_result = _in_thread(lambda: client.post("/test/commit-then-wait"))
    assert committed.wait(10)
    assert client.post("/test/write-then-fail").status_code == 409
    go.set()
    reader.join(10)
    committer.join(10)

    assert read_result["response"].status_code == 200
    assert read_result["response"].json() == {"description": "Original"}
    assert commit_result["response"].status_code == 200
    assert _descriptions(books) == ("committed", "Original")
    assert len(books.opened) == 3 and not any(raw.closed for raw in books.opened)


def test_a_savepoint_dry_run_beside_a_failing_request_answers_200(books, client, monkeypatch):
    # The dry run's savepoint is not a pending write: otherwise the other
    # request's failure would retire the connection under it.
    from komptine import entities

    wrote, fail, dry_run_started = threading.Event(), threading.Event(), threading.Event()
    aggregate = entities.aggregate_entities

    def aggregate_noting_start(conn, **kwargs):
        dry_run_started.set()
        return aggregate(conn, **kwargs)

    monkeypatch.setattr(entities, "aggregate_entities", aggregate_noting_start)

    def write_then_fail():
        _describe(DOC, "never committed")
        wrote.set()
        assert fail.wait(10)
        raise HTTPException(409, "refused after writing")

    _route(books.app, "/test/write-then-fail", write_then_fail)

    failing, failed = _in_thread(lambda: client.post("/test/write-then-fail"))
    assert wrote.wait(10)
    dry, dried = _in_thread(lambda: client.post("/entities/aggregate?dry_run=true"))
    assert dry_run_started.wait(10)
    time.sleep(0.2)  # its first write now waits for the failing request's
    fail.set()
    failing.join(10)
    dry.join(15)

    assert failed["response"].status_code == 409
    assert dried["response"].status_code == 200, dried["response"].text
    assert dried["response"].json()["dry_run"] is True
    assert client.patch(f"/documents/{OTHER}", json={"description": "Renamed"}).status_code == 200
    assert books.committed("SELECT count(*) AS n FROM entities")[0]["n"] == 0
    assert _descriptions(books) == ("Original", "Renamed")
    assert not any(raw.closed for raw in books.opened)


@pytest.fixture
def bearer(books, tmp_path, monkeypatch):
    """Auth on, one superuser with an API token; returns the request headers."""
    monkeypatch.delenv("KOMPTINE_AUTH")
    users = tmp_path / "users.json"
    users.write_text(
        json.dumps({"agent": {"password": auth_module.hash_password("pw"), "role": "superuser"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(users))
    conn = sqlite3.connect(books.path)
    conn.row_factory = sqlite3.Row
    _, plaintext = auth_module.issue_token(conn, "agent", "Agent")
    conn.close()
    return {"Authorization": f"Bearer {plaintext}"}


def test_a_bearer_request_never_persists_a_failing_requests_writes(books, bearer, monkeypatch):
    # validate_bearer_token commits last_used_at on every bearer request: on one
    # shared connection that commit persisted whatever another request had
    # written and not yet committed.
    validated: list = []
    validate = auth_module.validate_bearer_token
    second_validation = threading.Event()

    def validate_noting_connection(conn, plaintext):
        validated.append(conn)
        if len(validated) == 2:
            second_validation.set()
        return validate(conn, plaintext)

    monkeypatch.setattr(auth_module, "validate_bearer_token", validate_noting_connection)
    wrote, fail = threading.Event(), threading.Event()

    def write_then_fail():
        _describe(OTHER, "never committed")
        wrote.set()
        assert fail.wait(10)
        raise HTTPException(409, "refused after writing")

    def whoami():
        return {"authenticated_on_its_connection": db_module.get_connection() is validated[-1]}

    _route(books.app, "/test/write-then-fail", write_then_fail)
    _route(books.app, "/test/whoami", whoami, method="GET")

    with TestClient(books.app, raise_server_exceptions=False) as client:
        failing, failed = _in_thread(lambda: client.post("/test/write-then-fail", headers=bearer))
        assert wrote.wait(10)
        other, answered = _in_thread(lambda: client.get("/test/whoami", headers=bearer))
        assert second_validation.wait(10)
        time.sleep(0.2)  # its last_used_at write now waits for the failing request's
        fail.set()
        failing.join(10)
        other.join(15)

    assert failed["response"].status_code == 409
    assert answered["response"].status_code == 200, answered["response"].text
    assert answered["response"].json() == {"authenticated_on_its_connection": True}
    assert _descriptions(books) == ("Original", "Original")
    assert books.committed("SELECT last_used_at FROM api_tokens")[0]["last_used_at"] is not None


# ---------------------------------------------------------------------------
# The pool
# ---------------------------------------------------------------------------


def test_the_request_connection_wraps_the_auth_middleware(books):
    # The app's own middlewares, outermost first. The framework's wrappers around
    # them change with its version (Starlette 1.10 adds ExceptionTelemetryMiddleware
    # inside ServerErrorMiddleware), so they are left out.
    # The security headers wrap the auth middleware, so its 401 / 403 / redirects
    # carry them too; they touch no connection.
    names = [m.kwargs.get("dispatch", m.cls).__name__ for m in books.app.user_middleware]
    assert names[:3] == ["_RequestConnection", "security_headers_middleware", "auth_middleware"]


def test_a_request_answers_503_when_no_connection_comes_free(books, monkeypatch, caplog):
    monkeypatch.setenv("KOMPTINE_DB_POOL_SIZE", "1")
    monkeypatch.setenv("KOMPTINE_DB_POOL_TIMEOUT", "0.2")
    holding, release = threading.Event(), threading.Event()

    def hold():
        db_module.get_connection().execute("SELECT 1").fetchone()
        holding.set()
        assert release.wait(10)
        return {"ok": True}

    def read():
        db_module.get_connection().execute("SELECT 1").fetchone()
        return {"ok": True}

    _route(books.app, "/test/hold", hold, method="GET")
    _route(books.app, "/test/read", read, method="GET")

    with TestClient(books.app, raise_server_exceptions=False) as client:
        holder, held = _in_thread(lambda: client.get("/test/hold"))
        assert holding.wait(10)
        started = time.monotonic()
        with caplog.at_level(logging.ERROR, logger="komptine.api"):
            busy = client.get("/test/read")
        assert time.monotonic() - started >= 0.2
        assert busy.status_code == 503
        assert busy.headers["retry-after"] == "5"
        assert "GET /test/read answered 503: all 1 database connections" in caplog.text
        release.set()
        holder.join(10)
        assert held["response"].status_code == 200
        assert client.get("/test/read").status_code == 200  # it came back to the pool
    assert len(books.opened) == 1


def test_a_connection_whose_rollback_fails_is_closed_never_lent_again(books, client, caplog):
    def write_then_refuse():
        _describe(DOC, "never committed")
        db_module.get_connection()._conn.refuse_rollback = True
        raise HTTPException(409, "refused after writing")

    _route(books.app, "/test/write-then-refuse", write_then_refuse)

    with caplog.at_level(logging.WARNING, logger="komptine.db"):
        assert client.post("/test/write-then-refuse").status_code == 409
    assert "Closed a database connection in an unknown state" in caplog.text
    assert books.opened[0].closed  # closing it rolled the write back
    assert _descriptions(books) == ("Original", "Original")
    assert client.patch(f"/documents/{OTHER}", json={"description": "Renamed"}).status_code == 200
    assert len(books.opened) == 2 and not books.opened[1].closed
    assert _descriptions(books) == ("Original", "Renamed")


def test_a_connection_the_wrapper_gave_up_on_is_closed_never_lent_again(books, client):
    def read_on_a_wedged_stream():
        books.wedged.set()  # every reconnect lands on a wedged stream again
        try:
            db_module.get_connection().execute("SELECT 1")
        finally:
            books.wedged.clear()

    _route(books.app, "/test/wedged", read_on_a_wedged_stream, method="GET")

    assert client.get("/test/wedged").status_code == 500
    assert len(books.opened) == 4  # the first connection and its three reconnects
    assert all(raw.closed for raw in books.opened)  # none left open, none lent again
    assert client.patch(f"/documents/{OTHER}", json={"description": "Renamed"}).status_code == 200
    assert len(books.opened) == 5 and not books.opened[4].closed


def test_the_pool_closes_its_connections_at_shutdown(books):
    def read():
        db_module.get_connection().execute("SELECT 1").fetchone()
        return {"ok": True}

    _route(books.app, "/test/read", read, method="GET")

    with TestClient(books.app) as client:
        assert client.get("/test/read").status_code == 200
        assert client.get("/test/read").status_code == 200
        assert len(books.opened) == 1 and not books.opened[0].closed
    assert books.opened[0].closed
    assert db_module._pool is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("KOMPTINE_DB_POOL_SIZE", "0"),
        ("KOMPTINE_DB_POOL_SIZE", "four"),
        ("KOMPTINE_DB_POOL_TIMEOUT", "-1"),
        ("KOMPTINE_DB_POOL_TIMEOUT", "nan"),
    ],
)
def test_a_pool_setting_that_is_not_a_positive_number_raises(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=name):
        db_module._pool_settings()


def test_static_files_borrow_nothing(books, client):
    assert client.get("/static/style.css").status_code == 200
    assert books.opened == []


def test_after_its_request_a_connection_is_refused_to_a_straggler(books, client):
    leases = []

    def note_lease():
        leases.append(db_module.request_lease.get())
        return {"ok": True}

    _route(books.app, "/test/note-lease", note_lease, method="GET")

    assert client.get("/test/note-lease").status_code == 200
    token = db_module.request_lease.set(leases[0])  # a thread that outlived its request
    try:
        with pytest.raises(RuntimeError, match="its database connection was given back"):
            db_module.get_connection()
    finally:
        db_module.request_lease.reset(token)


def test_without_a_turso_database_requests_run_as_before(tmp_path, monkeypatch):
    """No pool: each get_connection() is the caller's own, as the API tests' fake."""
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.setattr(db_module, "_pool", None)
    path = tmp_path / "local.db"
    setup = sqlite3.connect(path)
    apply_schema(setup)
    setup.close()

    def per_call_connection():
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr("komptine.db.get_connection", per_call_connection)
    monkeypatch.setattr("komptine.api.get_connection", per_call_connection)
    app = create_app()
    seen = {}

    def look():
        seen["lease"] = db_module.request_lease.get()
        seen["distinct"] = db_module.get_connection() is not db_module.get_connection()
        return {"ok": True}

    _route(app, "/test/look", look, method="GET")
    with TestClient(app) as client:
        assert client.get("/test/look").status_code == 200
    assert seen == {"lease": None, "distinct": True}
    assert db_module._pool is None
