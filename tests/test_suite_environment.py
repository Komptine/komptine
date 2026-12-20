"""The suite gives the same result whatever the shell holds.

A sourced company ``.env`` holds a GitHub token, an Anthropic key, R2 keys and a
workspace database. ``tests/conftest.py`` drops every variable of those families before
anything imports komptine (by importing ``tests/company_env.py`` first) and again before
each test, and refuses any network connection.
"""

from __future__ import annotations

import ast
import asyncio
import os
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

import httpx
import pytest

from komptine.console import _PREFIXES
from tests.company_env import COMPANY_ENV_PREFIXES, company_env_keys

ROOT = Path(__file__).resolve().parent.parent
#: Set only by the run in a subprocess below: outside it, the probe skips.
_PROBE = "SUITE_ENVIRONMENT_PROBE"
#: One or more variables of each family a company .env holds, with dummy values.
_COMPANY_ENV = {
    "TURSO_DATABASE_URL": "libsql://exemple.invalid",
    "TURSO_AUTH_TOKEN": "dummy",
    "R2_BUCKET_NAME": "exemple",
    "INTERCOMPANY_DB_URL": "libsql://exemple.invalid",
    "KOMPTINE_DB_PATH": "/nonexistent/komptine.db",
    "KOMPTINE_FILES_DIR": "/nonexistent/files",
    "KOMPTINE_DISPLAY_NAME": "Exemple",
    "ANTHROPIC_API_KEY": "dummy",
    "GITHUB_ISSUES_TOKEN": "dummy",
}


def test_the_purged_families_are_the_ones_compta_purges():
    assert COMPANY_ENV_PREFIXES == _PREFIXES


def test_a_test_cannot_reach_the_network():
    with pytest.raises(AssertionError, match="reach the network"):
        urllib.request.urlopen("https://exemple.invalid/", timeout=1)
    with pytest.raises(AssertionError, match="reach the network"):
        urllib.request.urlopen(urllib.request.Request("http://exemple.invalid/"), timeout=1)


def test_httpx_cannot_bypass_network_isolation():
    with pytest.raises(AssertionError, match="reach the network"):
        httpx.get("http://127.0.0.1:1/", trust_env=False, timeout=0.1)


def test_async_httpx_cannot_bypass_network_isolation():
    async def request():
        async with httpx.AsyncClient(trust_env=False) as client:
            await client.get("http://127.0.0.1:1/", timeout=0.1)

    with pytest.raises(Exception) as raised:
        asyncio.run(request())
    error = raised.value
    # AnyIO wraps an async transport failure in an ExceptionGroup on some versions.
    while hasattr(error, "exceptions"):
        assert len(error.exceptions) == 1
        error = error.exceptions[0]
    assert isinstance(error, AssertionError)
    assert "reach the network" in str(error)


@pytest.mark.parametrize("method", ["connect", "connect_ex", "sendto"])
def test_socket_cannot_bypass_network_isolation(method):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        args = (b"synthetic", ("127.0.0.1", 1)) if method == "sendto" else (("127.0.0.1", 1),)
        with pytest.raises(AssertionError, match="reach the network"):
            getattr(sock, method)(*args)


def test_windows_socketpair_fallback_still_works(monkeypatch):
    # Windows has no native socketpair: socket.socketpair is the stdlib's loopback fallback.
    # Recent Pythons define it at module level as _fallback_socketpair; older ones as
    # socketpair, in the else branch of ``if hasattr(_socket, "socketpair")``.
    fallback = getattr(socket, "_fallback_socketpair", None)
    if fallback is None:
        source = ast.parse(Path(socket.__file__).read_text(encoding="utf-8"))
        definition = next(
            node
            for branch in source.body
            if isinstance(branch, ast.If)
            for node in branch.orelse
            if isinstance(node, ast.FunctionDef) and node.name == "socketpair"
        )
        namespace = vars(socket).copy()
        module = ast.Module(body=[definition], type_ignores=[])
        exec(compile(module, socket.__file__, "exec"), namespace)
        fallback = namespace["socketpair"]
    monkeypatch.setattr(socket, "socketpair", fallback)
    left, right = socket.socketpair()
    try:
        left.sendall(b"synthetic")
        assert right.recv(9) == b"synthetic"
    finally:
        left.close()
        right.close()
    asyncio.run(asyncio.sleep(0))
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock,
        pytest.raises(AssertionError, match="reach the network"),
    ):
        sock.connect(("127.0.0.1", 1))


def test_name_resolution_cannot_bypass_network_isolation():
    with pytest.raises(AssertionError, match="reach the network"):
        socket.getaddrinfo("127.0.0.1", 1)
    with pytest.raises(AssertionError, match="reach the network"):
        socket.getnameinfo(("127.0.0.1", 1), 0)


@pytest.mark.parametrize(
    "method", ["create_connection", "create_datagram_endpoint", "sock_connect"]
)
def test_asyncio_cannot_bypass_network_isolation(method):
    async def request():
        loop = asyncio.get_running_loop()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            if method == "sock_connect":
                await loop.sock_connect(sock, ("127.0.0.1", 1))
            elif method == "create_connection":
                await loop.create_connection(asyncio.Protocol, "127.0.0.1", 1)
            else:
                await loop.create_datagram_endpoint(
                    asyncio.DatagramProtocol, remote_addr=("127.0.0.1", 1)
                )

    with pytest.raises(AssertionError, match="reach the network"):
        asyncio.run(request())


def test_a_test_still_opens_a_local_file():
    """``xmlschema`` reads its own schemas through ``file:`` URLs."""
    with urllib.request.urlopen(Path(__file__).as_uri(), timeout=1) as local:
        assert b"reach the network" in local.read()


def test_no_company_variable_reaches_a_test():
    """The probe the subprocess below runs, with a company's variables in its environment."""
    if not os.environ.get(_PROBE):
        pytest.skip("runs only inside test_a_sourced_company_env_reaches_no_test")
    assert company_env_keys(os.environ) == []


def test_a_sourced_company_env_reaches_no_test():
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/test_suite_environment.py::test_no_company_variable_reaches_a_test",
        ],
        cwd=ROOT,
        env={**os.environ, **_COMPANY_ENV, _PROBE: "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout[-3000:]
    assert "1 passed" in run.stdout, run.stdout[-3000:]
