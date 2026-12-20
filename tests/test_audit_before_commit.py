"""A route writes its audit row before its last commit, never after.

``log_audit`` / ``_log_audit`` do not commit. An audit row written after a route's last
``commit()`` is lost: the server's pooled connection is rolled back when the request
ends, and ``sqlite3``'s ``close()`` discards it. Nine routes did that (positions and
vehicles). This test reads the source of every route handler in ``api.py`` and
``dashboard.py``: an audit call must be followed by a ``commit()`` in the same handler.
"""

from __future__ import annotations

import ast
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.dbtemplate import apply_schema

ROOT = Path(__file__).resolve().parent.parent
ROUTE_FILES = (ROOT / "src/komptine/api.py", ROOT / "src/komptine/dashboard.py")
AUDIT_CALLS = frozenset({"log_audit", "_log_audit"})
ROUTE_DECORATORS = frozenset({"get", "post", "put", "patch", "delete"})


def _is_route(node: ast.FunctionDef) -> bool:
    for decorator in node.decorator_list:
        func = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(func, ast.Attribute) and func.attr in ROUTE_DECORATORS:
            return True
    return False


def _call_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def routes_auditing_after_their_last_commit(path: Path) -> list[str]:
    """``file:line handler`` for each route whose audit call no commit follows."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not _is_route(node):
            continue
        audits, commits = [], []
        for inner in ast.walk(node):
            if isinstance(inner, ast.Call):
                name = _call_name(inner)
                if name in AUDIT_CALLS:
                    audits.append(inner.lineno)
                elif name == "commit":
                    commits.append(inner.lineno)
        if audits and (not commits or max(audits) > max(commits)):
            found.append(f"{path.name}:{max(audits)} {node.name}")
    return found


def test_no_route_audits_after_its_last_commit():
    found = [hit for path in ROUTE_FILES for hit in routes_auditing_after_their_last_commit(path)]
    assert found == []


# --- the audit rows survive the request (read back from a fresh connection) ---------


@pytest.fixture
def connect(tmp_path, monkeypatch):
    db_file = tmp_path / "books.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    seed.execute("INSERT INTO accounts (code, label, account_type) VALUES ('5101', 'P', 'asset')")
    seed.commit()
    seed.close()
    for target in (
        "komptine.db.get_connection",
        "komptine.api.get_connection",
        "komptine.dashboard.get_connection",
    ):
        monkeypatch.setattr(target, _connect)
    return _connect


@pytest.fixture
def client(connect, monkeypatch):
    from komptine.api import create_app

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    with TestClient(create_app()) as c:
        yield c


def _actions(connect, entity_type: str) -> list[str]:
    conn = connect()
    try:
        return [
            r["action"]
            for r in conn.execute(
                "SELECT action FROM audit_log WHERE entity_type = ? ORDER BY id", (entity_type,)
            )
        ]
    finally:
        conn.close()


def test_position_writes_leave_their_audit_rows(client, connect):
    created = client.post(
        "/positions",
        json={
            "account_code": "5101",
            "currency": "USD",
            "open_date": "2025-03-01",
            "quantity": "100",
            "cost_rate_eur": "0.95",
            "revaluation_rule": "impairment_only",
        },
    )
    assert created.status_code == 201, created.text
    pid = created.json()["id"]
    assert client.post(f"/positions/{pid}/void").status_code == 200
    assert _actions(connect, "position") == ["create", "void"]


def test_vehicle_writes_leave_their_audit_rows(client, connect):
    created = client.post(
        "/vehicles",
        json={
            "description": "Utilitaire",
            "fuel_type": "diesel",
            "acquisition_date": "2024-02-01",
            "co2_gkm": 150,
        },
    )
    assert created.status_code == 201, created.text
    vid = created.json()["id"]
    assert client.delete(f"/vehicles/{vid}").status_code == 200
    assert _actions(connect, "vehicle") == ["create", "delete"]


@pytest.mark.parametrize(
    ("surface", "action"),
    [("api", action) for action in ("create", "update", "delete", "map", "unmap")]
    + [("dashboard", action) for action in ("create", "delete", "map", "unmap")],
)
@pytest.mark.parametrize("audit_fails", [False, True])
def test_vehicle_write_and_audit_are_one_transaction(
    client, connect, monkeypatch, surface, action, audit_fails
):
    import komptine.audit as audit
    from komptine.accounts import add_account
    from komptine.vehicles import add_expense_account, add_vehicle

    fields = {
        "description": "Synthetic vehicle",
        "fuel_type": "diesel",
        "acquisition_date": "2025-01-01",
        "co2_gkm": 150,
    }
    seed = connect()
    add_account(seed, "6101", "Synthetic expense", "expense")
    vid = add_vehicle(seed, **fields)
    if action == "unmap":
        add_expense_account(seed, vid, "6101")
    seed.close()

    def stored():
        conn = connect()
        try:
            return {
                table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]
                for table in ("vehicles", "vehicle_expense_mapping", "audit_log")
            }
        finally:
            conn.close()

    before = stored()
    if audit_fails:
        log_audit = audit.log_audit

        def fail_after_audit(*args, **kwargs):
            log_audit(*args, **kwargs)
            raise RuntimeError("Synthetic audit failure")

        monkeypatch.setattr(audit, "log_audit", fail_after_audit)

    if surface == "api":
        method, path, body = {
            "create": ("POST", "/vehicles", fields),
            "update": ("PATCH", f"/vehicles/{vid}", {"co2_gkm": 200}),
            "delete": ("DELETE", f"/vehicles/{vid}", None),
            "map": ("POST", f"/vehicles/{vid}/expense-accounts", {"account_code": "6101"}),
            "unmap": ("DELETE", f"/vehicles/{vid}/expense-accounts/6101", None),
        }[action]
        options = {"json": body}
    else:
        method = "POST"
        path, body = {
            "create": ("/dashboard/vehicles/add", fields),
            "delete": (f"/dashboard/vehicles/{vid}/delete", {}),
            "map": (f"/dashboard/vehicles/{vid}/add-account", {"account_code": "6101"}),
            "unmap": (f"/dashboard/vehicles/{vid}/remove-account", {"account_code": "6101"}),
        }[action]
        options = {"data": body}

    if audit_fails:
        with pytest.raises(RuntimeError, match="Synthetic audit failure"):
            client.request(method, path, follow_redirects=False, **options)
        assert stored() == before
    else:
        response = client.request(method, path, follow_redirects=False, **options)
        assert response.status_code in (200, 201, 303), response.text
        after = stored()
        table = "vehicle_expense_mapping" if action in ("map", "unmap") else "vehicles"
        assert after[table] != before[table]
        assert len(after["audit_log"]) == len(before["audit_log"]) + 1
