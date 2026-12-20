"""``design/api-surface.md`` and ``GET /guide`` name every API route, and the doc no other.

CLAUDE.md calls api-surface.md the full REST surface, and an agent reads the guide as its
map of the API: a route either leaves out is known to nobody, and a route the doc names
but the app lacks sends its reader to a 404. The API
routes are the ones ``create_app()`` registers outside ``/dashboard``, ``/static`` and
FastAPI's own ``/docs``, ``/redoc`` and ``/openapi.json``; the doc's mentions are checked
against every route, dashboard pages included. The guide is held one way only: its
workflow names ``GET /reports/...``, a family of routes rather than one.

A mention is ``METHOD /path``, read with two shorthands: several methods on one path
(``GET/POST /rules``; the guide also writes ``GET|POST``), and ``…/tail``, which stands for
the last path written before it less its last segment. Placeholder names do not count:
``{id}`` and ``{tx_id}`` are the same placeholder.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import komptine.api
from komptine.auth import dispatch_order, route_methods, route_template
from tests.dbtemplate import apply_schema

API_SURFACE = Path(__file__).parent.parent / "design" / "api-surface.md"
NOT_API = ("/dashboard", "/static", "/docs", "/redoc", "/openapi.json")

_METHOD = r"(?:GET|POST|PUT|PATCH|DELETE)"
# One method or several joined by / or |, then a path, or "…" and the tail of one.
_MENTION = re.compile(r"\b(" + _METHOD + r"(?:[/|]" + _METHOD + r")*)\s+(…)?(/[\w./{}-]*)")


def _normal(path: str) -> str:
    """The path with every placeholder written ``{}``."""
    return re.sub(r"\{[^}]*\}", "{}", path)


def mentions(text: str) -> set[str]:
    """Every ``METHOD /path`` written in ``text``, its shorthands spelled out."""
    found = set()
    last = ""
    for methods, ellipsis, path in _MENTION.findall(text):
        path = path.rstrip(".")  # the full stop of a sentence
        if ellipsis:
            path = last.rsplit("/", 1)[0] + path
        else:
            last = path
        found |= {f"{method} {_normal(path)}" for method in re.split(r"[/|]", methods)}
    return found


def _strings(node) -> list[str]:
    """Every string of a JSON document."""
    if isinstance(node, dict):
        return [s for value in node.values() for s in _strings(value)]
    if isinstance(node, list):
        return [s for item in node for s in _strings(item)]
    return [node] if isinstance(node, str) else []


def _is_api(template: str) -> bool:
    return not any(template == prefix or template.startswith(prefix + "/") for prefix in NOT_API)


def _routes(app, *, api_only: bool) -> dict[str, str]:
    """``{mention: "METHOD /template"}`` for the app's routes, HEAD aside."""
    found = {}
    for route in dispatch_order(app.routes):
        template = route_template(route)
        if api_only and not _is_api(template):
            continue
        for method in route_methods(route) - {"HEAD"}:
            found[f"{method} {_normal(template)}"] = f"{method} {template}"
    return found


def _api_routes_not_in(named: set[str], app) -> list[str]:
    return sorted(route for key, route in _routes(app, api_only=True).items() if key not in named)


@pytest.fixture
def app(tmp_path, monkeypatch):
    """The app on an empty company database: the guide reads the bank accounts."""
    db_file = tmp_path / "surface.db"

    def connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        return conn

    conn = connect()
    apply_schema(conn)
    conn.close()
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    monkeypatch.setattr("komptine.db.get_connection", connect)
    monkeypatch.setattr("komptine.api.get_connection", connect)
    return komptine.api.create_app()


def test_mentions_spell_out_the_shorthands():
    text = (
        "`GET/POST /rules`, `PATCH|DELETE /rules/{rule_id}`. "
        "`POST /journal/entries/{id}/link-document`, `DELETE …/link-document/{doc_id}`, "
        "`GET …/linked-documents`; see GET /audit."
    )
    assert mentions(text) == {
        "GET /rules",
        "POST /rules",
        "PATCH /rules/{}",
        "DELETE /rules/{}",
        "POST /journal/entries/{}/link-document",
        "DELETE /journal/entries/{}/link-document/{}",
        "GET /journal/entries/{}/linked-documents",
        "GET /audit",
    }


def test_api_surface_names_every_api_route(app):
    written = mentions(API_SURFACE.read_text(encoding="utf-8"))
    assert _api_routes_not_in(written, app) == [], "describe them in design/api-surface.md"


def test_api_surface_names_no_route_the_app_lacks(app):
    written = mentions(API_SURFACE.read_text(encoding="utf-8"))
    assert sorted(written - set(_routes(app, api_only=False))) == []


def test_the_guide_names_every_api_route(app):
    with TestClient(app) as client:
        response = client.get("/guide")
    assert response.status_code == 200
    named = set().union(*map(mentions, _strings(response.json())))
    assert _api_routes_not_in(named, app) == [], "name them in the GET /guide dict (api.py)"
