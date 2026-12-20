"""Shared test fixtures."""

from __future__ import annotations

import asyncio
import os
import socket
import sqlite3
import sys
import urllib.request

# First, before anything imports komptine: importing this module drops every variable of
# a sourced company .env from the environment.
from tests.company_env import company_env_keys

# isort: split

import pytest

# komptine.api and komptine.dashboard bind ``get_connection`` when first imported: a module
# first imported inside a fixture that patched ``komptine.db.get_connection`` would keep
# that fake for the rest of the session. Importing them here, before any fixture
# runs, keeps the result independent of the order the test files run in.
import komptine.api  # noqa: F401
import komptine.auth as _auth
import komptine.dashboard  # noqa: F401
from komptine.db import get_memory_connection, init_db

_real_urlopen = urllib.request.urlopen
_real_socket_connect = socket.socket.connect


def _local_files_only(url, *args, **kwargs):
    """``urlopen`` for tests: local files open, the network is refused.

    ``xmlschema`` reads its own schemas through ``file:`` URLs, which stay allowed.
    """
    target = url.full_url if isinstance(url, urllib.request.Request) else str(url)
    if target.lower().startswith("file:"):
        return _real_urlopen(url, *args, **kwargs)
    raise AssertionError(
        "a test tried to reach the network: stub urllib.request.urlopen in the test"
    )


def _no_network(*args, **kwargs):
    raise AssertionError("a test tried to reach the network: stub its transport")


def _guard_socket_connect(sock, address):
    # Windows event loops use the stdlib's loopback socketpair fallback for their wakeup pipe.
    if sys._getframe(1).f_code is socket.socketpair.__code__:
        return _real_socket_connect(sock, address)
    _no_network()


async def _no_network_async(*args, **kwargs):
    _no_network()


@pytest.fixture(autouse=True)
def _no_company_environment(monkeypatch):
    """Every test starts without a company's credentials, stores or deployed settings.

    A test that needs one of these variables sets its own. They can come from the
    shell (a sourced company .env) or from an earlier test that loaded an
    env file into ``os.environ`` for good. The server's
    connection pool (``komptine.db.lend_connection``), for one, opens Turso connections
    whenever ``TURSO_DATABASE_URL`` is set, whatever ``get_connection`` a test
    patches. No test may open a network connection either: one that exercises an
    outgoing call stubs its transport and asserts what would be sent. Block sockets
    and DNS too: HTTP clients need not use ``urllib.request.urlopen``.
    """
    for key in company_env_keys(os.environ):
        monkeypatch.delenv(key)
    monkeypatch.setattr(urllib.request, "urlopen", _local_files_only)
    for name in (
        "getaddrinfo",
        "gethostbyname",
        "gethostbyname_ex",
        "gethostbyaddr",
        "getnameinfo",
    ):
        monkeypatch.setattr(socket, name, _no_network)
    monkeypatch.setattr(socket.socket, "connect", _guard_socket_connect)
    for name in ("connect_ex", "sendto", "sendmsg"):
        if hasattr(socket.socket, name):
            monkeypatch.setattr(socket.socket, name, _no_network)
    # Windows IOCP can connect without calling socket.connect or resolving a numeric IP.
    for name in ("create_connection", "create_datagram_endpoint"):
        monkeypatch.setattr(asyncio.BaseEventLoop, name, _no_network_async)
    for name in ("SelectorEventLoop", "ProactorEventLoop"):
        loop_type = getattr(asyncio, name, None)
        if loop_type is not None:
            monkeypatch.setattr(loop_type, "sock_connect", _no_network_async)


@pytest.fixture(autouse=True)
def _basic_auth_for_tests(monkeypatch):
    """The suite signs in with HTTP Basic credentials, which production leaves off.

    ``KOMPTINE_BASIC_AUTH`` is off unless set to 1 (``komptine.auth.basic_auth_enabled``).
    A test about that default removes the variable itself.
    """
    monkeypatch.setenv("KOMPTINE_BASIC_AUTH", "1")


@pytest.fixture(autouse=True)
def _fast_password_hashes(monkeypatch):
    # Other tests reload auth to check startup settings; set the cost for each test.
    monkeypatch.setattr(_auth, "_HASH_ITERATIONS", 1000)


# ---------------------------------------------------------------------------
# Fast sqlite for tests
#
# Several fixtures build a fresh *file*-backed sqlite DB per test and run the
# full schema + all migrations. At sqlite's default synchronous=FULL that fsyncs
# on every statement, costing ~2.8s per fixture (disk-bound, not CPU) and
# turning the suite into an apparent hang. Tests need no crash durability, so
# wrap sqlite3.connect to disable fsync and keep the rollback journal in memory
# (~56x faster). Production never uses sqlite3 for the real DB (it uses libsql),
# so this only affects the test session.
# ---------------------------------------------------------------------------
_real_sqlite_connect = sqlite3.connect


def _fast_sqlite_connect(*args, **kwargs):
    conn = _real_sqlite_connect(*args, **kwargs)
    # synchronous=OFF removes the fsync-per-statement cost (the actual hang);
    # WAL keeps multi-connection tests working (unlike MEMORY journal, which can
    # surface "database is locked"); busy_timeout lets a concurrent writer wait
    # briefly instead of failing immediately. No-ops harmlessly on :memory: DBs.
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


sqlite3.connect = _fast_sqlite_connect


@pytest.fixture
def db_conn():
    """Provide an in-memory SQLite connection with schema applied."""
    conn = get_memory_connection()
    init_db(conn)
    yield conn
    conn.close()
