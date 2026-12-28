"""The JSON API role matrix.

``is_dashboard_allowed`` judges /dashboard pages. Every other route is judged by the
API role matrix (``auth._API_*_ROUTES``), so that a 'fiscaliste' viewer or a 'user'
cannot read and write like a superuser, nor mint an API token for another user.
These tests pin that matrix:

- every registered route is filed exactly once -- included routers walked --
  and a route nobody filed is refused to everyone but the superuser;
- a request is judged by the route the router dispatches it to, and a request
  no route takes keeps the app's own 404/405;
- 'fiscaliste' reads its annual accounts and nothing else, writes nothing;
- 'user' keeps its reads and the writes of its dashboard domains, and is
  refused the writes the dashboard reserves to the superuser -- inside its
  routes too: replacing a document's VAT lines, the bank ``force`` override;
- the superuser keeps everything;
- a token is issued, listed and revoked by its owner, or by a superuser;
- the guide's workflows state the role each step needs.
"""

from __future__ import annotations

import json
import re
import sqlite3

import pytest

import komptine.api
import komptine.dashboard
from komptine.auth import (
    _API_FISCALISTE_ROUTES,
    _API_LECTEUR_ROUTES,
    _API_ROLE_RANK,
    _API_SUPERUSER_ROUTES,
    _API_USER_ROUTES,
    api_route_least_role,
    create_session,
    dispatch_order,
    dispatched_route_template,
    hash_password,
    is_api_allowed,
    is_public_path,
    issue_token,
    route_methods,
    route_template,
    save_users,
)
from tests.dbtemplate import apply_schema

MD5 = "0123456789abcdef0123456789abcdef"
DOC = "fedcba9876543210fedcba9876543210"
IBAN = "BE00000000000000"  # check digits 00: never a real account


@pytest.fixture
def users_file(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
    save_users(
        {
            "boss": {"password": hash_password("pw"), "role": "superuser"},
            "clerk": {"password": hash_password("pw"), "role": "user"},
            "viewer": {"password": hash_password("pw"), "role": "fiscaliste"},
            "reader": {"password": hash_password("pw"), "role": "lecteur"},
        }
    )


@pytest.fixture
def fake(tmp_path, monkeypatch, users_file):
    db_file = tmp_path / "matrix.db"

    def connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    monkeypatch.setenv("KOMPTINE_AUTH", "1")
    # komptine.api and komptine.dashboard are imported above, so patching them here
    # cannot leave a module bound to the fake for later tests; komptine.db last.
    monkeypatch.setattr(komptine.api, "get_connection", connect)
    monkeypatch.setattr(komptine.dashboard, "get_connection", connect)
    monkeypatch.setattr("komptine.db.get_connection", connect)
    conn = connect()
    apply_schema(conn)
    conn.execute("INSERT INTO company_info (key, value) VALUES ('name', 'Matrix SA')")
    conn.commit()
    conn.close()
    return connect


@pytest.fixture
def app(fake):
    return komptine.api.create_app()


@pytest.fixture
def client(app):
    from fastapi.testclient import TestClient

    with TestClient(app) as test_client:
        yield test_client


def _snapshot(fake) -> dict:
    """Every table a refused write below could have touched."""
    conn = fake()
    try:
        return {
            table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table}").fetchall()]
            for table in (
                "company_info",
                "accounts",
                "entities",
                "journal_entries",
                "vat_submissions",
                "api_tokens",
                "bank_accounts",
                "intercompany_account_mappings",
                "documents",
                "document_vat_lines",
                "bank_transactions",
                "audit_log",
            )
        }
    finally:
        conn.close()


def _scope(method: str, path: str) -> dict:
    return {
        "type": "http",
        "method": method,
        "path": path,
        "root_path": "",
        "query_string": b"",
        "headers": [],
    }


# ---------------------------------------------------------------------------
# The tables cover the app exactly
# ---------------------------------------------------------------------------


def _registered_routes(app) -> set[str]:
    """Every "METHOD /path" outside /dashboard and the public paths.

    Walks the routes the way the router dispatches them (``dispatch_order``):
    FastAPI 0.139 holds each ``include_router`` as one lazy object, so its
    routes are not ``app.routes`` items themselves.
    """
    found = set()
    for route in dispatch_order(app.routes):
        template = route_template(route)
        if template.startswith("/dashboard") or is_public_path(template):
            continue
        for method in route_methods(route):
            if method != "HEAD":
                found.add(f"{method} {template}")
    return found


def test_every_route_is_filed_exactly_once(app):
    filed = [*_API_FISCALISTE_ROUTES, *_API_USER_ROUTES, *_API_SUPERUSER_ROUTES]
    assert len(filed) == len(set(filed)), "a route is filed under two roles"
    registered = _registered_routes(app)
    assert registered - set(filed) == set(), "new routes to file in auth._API_*_ROUTES"
    assert set(filed) - registered == set(), "filed routes the app does not have"


def test_dashboard_router_stays_under_dashboard():
    paths = [route.path for route in komptine.dashboard.router.routes]
    assert paths
    assert all(path.startswith("/dashboard") for path in paths)


def test_no_route_serves_what_no_route_matched(app):
    # A request no route matches falls through to the app's own 404/405 past
    # the matrix; a low-priority (frontend) route would serve it instead.
    assert not getattr(app.router, "_low_priority_routes", [])


def _included_extra_router():
    from fastapi import APIRouter

    inner = APIRouter(prefix="/inner")
    inner.add_api_route("/leaf", lambda: {"ok": True}, methods=["GET"])
    outer = APIRouter()
    outer.add_api_route("/thing", lambda: {"ok": True}, methods=["POST"])
    outer.include_router(inner)
    return outer


def test_included_routers_are_walked(app):
    app.include_router(_included_extra_router(), prefix="/extra")
    registered = _registered_routes(app)
    assert {"POST /extra/thing", "GET /extra/inner/leaf"} <= registered
    assert dispatched_route_template(app.routes, _scope("GET", "/extra/inner/leaf")) == (
        "/extra/inner/leaf"
    )


def test_an_included_router_s_unfiled_routes_are_refused(app, client):
    app.include_router(_included_extra_router(), prefix="/extra")
    for method, path in (("POST", "/extra/thing"), ("GET", "/extra/inner/leaf")):
        for user in ("clerk", "viewer"):
            response = client.request(method, path, auth=(user, "pw"))
            assert response.status_code == 403, (method, path, user)
        assert client.request(method, path, auth=("boss", "pw")).status_code == 200


def test_least_role_lookup():
    assert api_route_least_role("GET", "/reports/balance-sheet") == "fiscaliste"
    assert api_route_least_role("HEAD", "/reports/balance-sheet") == "fiscaliste"
    assert api_route_least_role("get", "/documents") == "user"
    assert api_route_least_role("GET", "/reports/pnl") == "user"
    assert api_route_least_role("GET", "/export/ledger/{account_code}.xlsx") == "user"
    assert api_route_least_role("POST", "/journal/entries/{entry_id}/link-document") == "user"
    assert api_route_least_role("PUT", "/documents/{doc_id}/vat-lines") == "superuser"
    assert api_route_least_role("POST", "/entities/import") == "superuser"
    assert api_route_least_role("POST", "/accounts") == "superuser"
    # A filing is a template, never a request path a template happens to fit.
    assert api_route_least_role("PUT", "/documents/abc/vat-lines") is None
    assert api_route_least_role("DELETE", "/entities/purge-all") is None
    assert api_route_least_role("GET", "/no-such-route") is None
    assert api_route_least_role("POST", "/reports/balance-sheet") is None


def test_a_request_resolves_to_the_route_the_router_dispatches(app):
    routes = app.routes
    assert dispatched_route_template(routes, _scope("GET", "/documents/abc")) == (
        "/documents/{doc_id}"
    )
    assert dispatched_route_template(routes, _scope("GET", "/export/ledger/600000.xlsx")) == (
        "/export/ledger/{account_code}.xlsx"
    )
    assert dispatched_route_template(routes, _scope("GET", "/entities/categories")) == (
        "/entities/categories"
    )
    assert dispatched_route_template(routes, _scope("GET", "/dashboard/bank")) == "/dashboard/bank"
    # No route takes these: the router answers 405, redirects, or 404s.
    assert dispatched_route_template(routes, _scope("POST", "/reports/pnl")) is None
    assert dispatched_route_template(routes, _scope("GET", "/documents/")) is None
    assert dispatched_route_template(routes, _scope("GET", "/no-such-route")) is None


def test_an_unfiled_route_dispatched_first_is_not_judged_by_a_filed_template(app, client):
    # DELETE /entities/{entity_id} is the user's; a route the router tries
    # first and nobody filed must not inherit that filing (fail-open).
    ran = []
    app.add_api_route(
        "/entities/purge-all", lambda: ran.append(1) or {"ok": True}, methods=["DELETE"]
    )
    app.router.routes.insert(0, app.router.routes.pop())
    assert dispatched_route_template(app.routes, _scope("DELETE", "/entities/purge-all")) == (
        "/entities/purge-all"
    )
    for user in ("clerk", "viewer"):
        response = client.delete("/entities/purge-all", auth=(user, "pw"))
        assert response.status_code == 403, user
    assert ran == []
    assert client.delete("/entities/purge-all", auth=("boss", "pw")).status_code == 200
    assert ran == [1]


@pytest.mark.parametrize("user", ["clerk", "viewer"])
def test_a_request_no_route_takes_keeps_the_app_s_404_and_405(client, user):
    assert client.get("/no-such-route", auth=(user, "pw")).status_code == 404
    assert client.post("/reports/trial-balance", auth=(user, "pw")).status_code == 405
    assert client.delete("/reports/balance-sheet", auth=(user, "pw")).status_code == 405
    redirect = client.get("/documents/", auth=(user, "pw"), follow_redirects=False)
    assert redirect.status_code == 307
    assert redirect.headers["location"].endswith("/documents")
    # ... and the request it is redirected to is judged on its own.
    followed = client.get("/documents/", auth=(user, "pw"))
    assert followed.status_code == (200 if user == "clerk" else 403)


def test_is_api_allowed_by_role(users_file):
    assert is_api_allowed("POST", "/accounts", None)
    assert is_api_allowed("POST", "/accounts", "boss")
    assert is_api_allowed("POST", "/no-such-route", "boss")
    assert not is_api_allowed("POST", "/accounts", "clerk")
    assert is_api_allowed("POST", "/entities", "clerk")
    assert is_api_allowed("GET", "/reports/pnl", "clerk")
    assert not is_api_allowed("POST", "/entities", "viewer")
    assert is_api_allowed("GET", "/reports/balance-sheet", "viewer")
    assert not is_api_allowed("GET", "/reports/pnl", "viewer")
    assert not is_api_allowed("GET", "/reports/trial-balance", "viewer")
    assert not is_api_allowed("GET", "/documents", "nobody")


# ---------------------------------------------------------------------------
# fiscaliste: the annual accounts, read-only
# ---------------------------------------------------------------------------

WRITES_REFUSED_TO_FISCALISTE = [
    ("PUT", "/company-info/name", {"value": "Hijacked SA"}),
    ("POST", "/accounts", {"code": "999999", "label": "X", "account_type": "expense"}),
    ("POST", "/intercompany/mappings", {"local_account_code": "4", "remote_account_code": "5"}),
    ("DELETE", "/intercompany/mappings/4/5", None),
    ("POST", "/entities", {"name": "Shell Co"}),
    ("PATCH", "/documents/abc", {"description": "x"}),
    ("POST", "/match/auto", None),
    ("DELETE", "/match/allocation/1", {"reason": "x"}),
    ("PUT", "/bank/transactions/1/rebook", {"account_code": "600000"}),
    ("POST", "/journal/entries", {}),
    ("POST", "/auth/tokens", {"label": "mine"}),
    ("POST", "/issues", {"body": "x"}),
]


@pytest.mark.parametrize(("method", "path", "body"), WRITES_REFUSED_TO_FISCALISTE)
def test_fiscaliste_writes_are_refused_and_change_nothing(client, fake, method, path, body):
    before = _snapshot(fake)
    response = client.request(method, path, json=body, auth=("viewer", "pw"))
    assert response.status_code == 403, path
    assert response.json() == {"detail": "Forbidden for the 'fiscaliste' role."}
    assert _snapshot(fake) == before


@pytest.mark.parametrize(
    "path",
    [
        "/documents",
        "/journal/entries",
        "/bank/transactions",
        "/entities",
        "/reports/trial-balance",
        "/reports/ledger/600000",
        "/reports/pnl-by-entity?from=2024-01-01&to=2024-12-31",
        "/export/journal.xlsx?year=2024",
        "/export/fiches.xml?year=2024",
        f"/files/{MD5}",
        "/audit-log/document/abc",
        "/auth/tokens",
        "/company-info/name",
        "/guide",
        "/openapi.json",
        "/docs",
    ],
)
def test_fiscaliste_reads_outside_its_pages_are_refused(client, path):
    response = client.get(path, auth=("viewer", "pw"))
    assert response.status_code == 403, path


def test_fiscaliste_reads_its_annual_accounts(client):
    year = {"from": "2024-01-01", "to": "2024-12-31"}
    for path, params in (
        ("/reports/balance-sheet", {"date": "2024-12-31"}),
        ("/export/pnl.xlsx", year),
        ("/export/balance-sheet.xlsx", {"date": "2024-12-31"}),
    ):
        response = client.get(path, params=params, auth=("viewer", "pw"))
        assert response.status_code == 200, path
    for page in ("/dashboard/pnl", "/dashboard/balance-sheet", "/dashboard/pnl-by-year"):
        response = client.get(page, params={"year": "2024"}, auth=("viewer", "pw"))
        assert response.status_code == 200, page


def test_the_json_pnl_and_its_tax_decision_texts_are_not_fiscaliste_s(client):
    # GET /reports/pnl serialises tax_details with the recorded BizTax
    # decisions' texts (loss-deduction block basis and reference, libéralités
    # attest, art. 218 exemption basis); fiscaliste's P&L page shows none of them.
    year = {"from": "2024-01-01", "to": "2024-12-31"}
    refused = client.get("/reports/pnl", params=year, auth=("viewer", "pw"))
    assert refused.status_code == 403
    assert refused.json() == {"detail": "Forbidden for the 'fiscaliste' role."}
    assert client.get("/reports/pnl", params=year, auth=("clerk", "pw")).status_code == 200


def test_fiscaliste_session_and_token_are_held_to_the_matrix(client, fake):
    conn = fake()
    try:
        session = create_session(conn, "viewer")
        _record, token = issue_token(conn, "viewer", "issued by the CLI")
    finally:
        conn.close()
    before = _snapshot(fake)
    del before["api_tokens"]  # using the token stamps its last_used_at

    headers = {"Authorization": f"Bearer {token}"}
    account = {"code": "999999", "label": "X", "account_type": "expense"}
    as_of = {"date": "2024-12-31"}
    assert client.post("/accounts", json=account, headers=headers).status_code == 403
    assert client.get("/documents", headers=headers).status_code == 403
    assert client.get("/reports/balance-sheet", params=as_of, headers=headers).status_code == 200

    client.cookies.set("komptine_session", session)
    try:
        assert client.post("/accounts", json=account).status_code == 403
        assert client.put("/company-info/name", json={"value": "Hijacked SA"}).status_code == 403
        assert client.get("/reports/balance-sheet", params=as_of).status_code == 200
    finally:
        client.cookies.clear()
    after = _snapshot(fake)
    del after["api_tokens"]
    assert after == before


# ---------------------------------------------------------------------------
# user: its reads and its domains' writes, not the superuser's
# ---------------------------------------------------------------------------

WRITES_RESERVED_TO_SUPERUSER = [
    ("PUT", "/company-info/name", {"value": "Hijacked SA"}),
    ("POST", "/accounts", {"code": "999999", "label": "X", "account_type": "expense"}),
    ("POST", "/accounts/seed", None),
    ("POST", "/intercompany/mappings", {"local_account_code": "4", "remote_account_code": "5"}),
    ("DELETE", "/intercompany/mappings/4/5", None),
    ("POST", "/journal/entries", {}),
    ("DELETE", "/journal/entries/1", None),
    ("POST", "/vat/submission", {}),
    ("POST", "/fiscal-periods/close-year", {"year": 2024}),
    ("PUT", "/biztax/filing-data/loss_deduction?year=2024", {"clear": True}),
    ("POST", "/fixed-assets", {}),
    ("POST", "/bank/accounts", {"iban": "BE00", "account_code": "550000"}),
    ("PUT", "/documents/abc/vat-lines", []),
    ("DELETE", f"/files/{MD5}", None),
    ("POST", "/fx/rates/seed", None),
    (
        "POST",
        "/entities/import",
        {"komptine_entity_export": "1.0", "entities": [{"id": 4242, "name": "Gamma SRL"}]},
    ),
]


@pytest.mark.parametrize(("method", "path", "body"), WRITES_RESERVED_TO_SUPERUSER)
def test_user_superuser_writes_are_refused_and_change_nothing(client, fake, method, path, body):
    before = _snapshot(fake)
    response = client.request(method, path, json=body, auth=("clerk", "pw"))
    assert response.status_code == 403, path
    assert response.json() == {"detail": "Forbidden for the 'user' role."}
    assert _snapshot(fake) == before


def test_the_cross_company_entity_import_is_the_superuser_s(client, fake):
    export = {"komptine_entity_export": "1.0", "entities": [{"id": 4242, "name": "Gamma SRL"}]}
    assert client.post("/entities/import", json=export, auth=("boss", "pw")).status_code == 200
    conn = fake()
    try:
        names = [r["name"] for r in conn.execute("SELECT name FROM entities")]
    finally:
        conn.close()
    assert names == ["Gamma SRL"]


def test_user_keeps_its_reads(client):
    for path in ("/documents", "/journal/entries", "/reports/trial-balance", "/guide", "/rules"):
        assert client.get(path, auth=("clerk", "pw")).status_code == 200, path


def test_user_keeps_the_writes_of_its_domains(client, fake):
    created = client.post("/entities", json={"name": "Supplier NV"}, auth=("clerk", "pw"))
    assert created.status_code in (200, 201), created.text
    entity_id = created.json()["id"]

    patched = client.patch(
        f"/entities/{entity_id}", json={"notes": "checked"}, auth=("clerk", "pw")
    )
    assert patched.status_code == 200, patched.text
    alias = client.post(
        f"/entities/{entity_id}/aliases", json={"alias": "SUPPLIER"}, auth=("clerk", "pw")
    )
    assert alias.status_code in (200, 201), alias.text
    assert client.post("/match/auto", auth=("clerk", "pw")).status_code == 200
    duplicates = client.post("/documents/detect-duplicates", auth=("clerk", "pw"))
    assert duplicates.status_code == 200, duplicates.text

    conn = fake()
    try:
        row = conn.execute("SELECT notes FROM entities WHERE id = ?", (entity_id,)).fetchone()
    finally:
        conn.close()
    assert row["notes"] == "checked"


def test_vat_deduction_records_the_authenticated_superuser(client, fake):
    from komptine.audit import get_audit_log

    account = {"code": "612900", "label": "Services", "account_type": "expense"}
    assert client.post("/accounts", json=account, auth=("boss", "pw")).status_code == 201
    response = client.put(
        "/accounts/612900/vat-deductibility",
        json={"rate": "0.50", "basis": "Usage log", "effective_from": "2026-04-01"},
        auth=("boss", "pw"),
    )
    assert response.status_code == 200, response.text
    conn = fake()
    try:
        (event,) = get_audit_log(conn, "account_vat_deductibility", "612900")
        assert event["username"] == "boss"
    finally:
        conn.close()


def test_superuser_keeps_its_writes(client, fake):
    response = client.put("/company-info/name", json={"value": "Renamed SA"}, auth=("boss", "pw"))
    assert response.status_code == 200
    account = {"code": "999999", "label": "Test", "account_type": "expense"}
    assert client.post("/accounts", json=account, auth=("boss", "pw")).status_code == 201
    conn = fake()
    try:
        name = conn.execute("SELECT value FROM company_info WHERE key = 'name'").fetchone()
        code = conn.execute("SELECT code FROM accounts WHERE code = '999999'").fetchone()
    finally:
        conn.close()
    assert name["value"] == "Renamed SA"
    assert code is not None


# ---------------------------------------------------------------------------
# A document's VAT lines: one replacement, the superuser's, audited, closed-year
# guarded -- whichever of the three routes carries it
# ---------------------------------------------------------------------------

NEW_LINES = [
    {"vat_rate": "21", "base_amount": "5000.00", "vat_amount": "1050.00", "vat_grid_code": "83"}
]

VAT_LINE_REPLACEMENTS = [
    ("PATCH", f"/documents/{DOC}", {"vat_lines": NEW_LINES}),
    ("POST", f"/documents/{DOC}/apply-reparse", {"vat_lines": NEW_LINES}),
    ("PUT", f"/documents/{DOC}/vat-lines", {"vat_lines": NEW_LINES}),
]


def _seed_document(fake, *, closed_year: int | None = None) -> None:
    conn = fake()
    try:
        conn.execute(
            "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            "currency, source_file) VALUES (?, 'hash-f1', 'purchase_invoice', 'Alpha NV', "
            "'F-1', '2025-03-10', '1000.00', '210.00', '1210.00', 'EUR', 'f1.pdf')",
            (DOC,),
        )
        conn.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES (?, '21', '1000.00', '210.00', '82')",
            (DOC,),
        )
        if closed_year is not None:
            conn.execute(
                "INSERT INTO year_snapshots (year, closed_at, closed_by, balance_sheet_json, "
                "pnl_json, trial_balance_json, vat_snapshots_json) "
                "VALUES (?, '2026-01-31T00:00:00', 'boss', '{}', '{}', '{}', '{}')",
                (closed_year,),
            )
        conn.commit()
    finally:
        conn.close()


def _vat_state(fake) -> tuple:
    conn = fake()
    try:
        lines = [
            tuple(r)
            for r in conn.execute(
                "SELECT vat_rate, base_amount, vat_amount, vat_grid_code "
                "FROM document_vat_lines WHERE document_id = ? ORDER BY id",
                (DOC,),
            )
        ]
        amounts = tuple(
            conn.execute(
                "SELECT amount_excl_vat, vat_amount, amount_incl_vat FROM documents WHERE id = ?",
                (DOC,),
            ).fetchone()
        )
        audit = [
            (r["username"], r["action"], json.loads(r["changes"]) if r["changes"] else None)
            for r in conn.execute(
                "SELECT username, action, changes FROM audit_log "
                "WHERE entity_type = 'document' AND entity_id = ? ORDER BY id",
                (DOC,),
            )
        ]
    finally:
        conn.close()
    return lines, amounts, audit


@pytest.mark.parametrize(("method", "path", "body"), VAT_LINE_REPLACEMENTS)
def test_a_user_replaces_vat_lines_on_no_route(client, fake, method, path, body):
    _seed_document(fake)
    before = _vat_state(fake)
    response = client.request(method, path, json=body, auth=("clerk", "pw"))
    assert response.status_code == 403, response.text
    assert _vat_state(fake) == before


def test_a_user_still_patches_a_document_s_other_fields(client, fake):
    _seed_document(fake)
    response = client.patch(
        f"/documents/{DOC}", json={"description": "Office chairs"}, auth=("clerk", "pw")
    )
    assert response.status_code == 200, response.text
    lines, amounts, audit = _vat_state(fake)
    assert lines == [("21", "1000.00", "210.00", "82")]
    assert [(user, action) for user, action, _changes in audit] == [("clerk", "update")]


@pytest.mark.parametrize(("method", "path", "body"), VAT_LINE_REPLACEMENTS)
def test_a_superuser_s_vat_line_replacement_is_audited_on_every_route(
    client, fake, method, path, body
):
    _seed_document(fake)
    response = client.request(method, path, json=body, auth=("boss", "pw"))
    assert response.status_code == 200, response.text
    lines, amounts, audit = _vat_state(fake)
    assert lines == [("21", "5000.00", "1050.00", "83")]
    assert amounts == ("5000.00", "1050.00", "6050.00")
    assert audit == [
        (
            "boss",
            "replace_vat_lines",
            {
                "vat_lines": {"old": "21 1000.00/210.00 [82]", "new": "21 5000.00/1050.00 [83]"},
                "amount_excl_vat": {"old": "1000.00", "new": "5000.00"},
                "vat_amount": {"old": "210.00", "new": "1050.00"},
                "amount_incl_vat": {"old": "1210.00", "new": "6050.00"},
            },
        )
    ]


def test_the_re_parse_modal_offers_the_vat_lines_to_the_superuser_only(client, fake):
    # Apply sends vat_lines only from the editable table, which only the
    # superuser's page renders; a user's page shows the new reading as text.
    _seed_document(fake)
    users_page = client.get(f"/dashboard/document/{DOC}", auth=("clerk", "pw"))
    assert users_page.status_code == 200
    assert 'id="reparse-vat-body"' not in users_page.text
    assert 'id="reparse-vat-new"' in users_page.text
    superusers_page = client.get(f"/dashboard/document/{DOC}", auth=("boss", "pw"))
    assert superusers_page.status_code == 200
    assert 'id="reparse-vat-body"' in superusers_page.text
    assert 'id="reparse-vat-new"' not in superusers_page.text


@pytest.mark.parametrize(("method", "path", "body"), VAT_LINE_REPLACEMENTS)
def test_vat_lines_are_not_replaced_in_a_closed_year(client, fake, method, path, body):
    _seed_document(fake, closed_year=2025)
    before = _vat_state(fake)
    response = client.request(method, path, json=body, auth=("boss", "pw"))
    assert response.status_code == 400, response.text
    assert "2025 is closed" in response.json()["detail"]
    assert _vat_state(fake) == before


def test_vat_lines_that_change_no_value_pass_in_a_closed_year_unaudited(client, fake):
    # The superuser's "Edit parsed fields" sends the lines with every save, in
    # the form's notation (rate 0.21 for 21): no value changes, nothing to
    # refuse or audit.
    _seed_document(fake, closed_year=2025)
    same = [
        {
            "vat_rate": "0.21",
            "base_amount": "1000.00",
            "vat_amount": "210.00",
            "vat_grid_code": "82",
        }
    ]
    response = client.put(
        f"/documents/{DOC}/vat-lines", json={"vat_lines": same}, auth=("boss", "pw")
    )
    assert response.status_code == 200, response.text
    lines, amounts, audit = _vat_state(fake)
    assert lines == [("0.21", "1000.00", "210.00", "82")]
    assert amounts == ("1000.00", "210.00", "1210.00")
    assert audit == []


def _seed_a_closed_year_that_reads_the_document(fake) -> None:
    """The document pays a movement of March 2025. A movement of June 2024, a closed
    year, has no invoice and reads its VAT from that payment (an implied-VAT link)."""
    _seed_document(fake, closed_year=2024)
    conn = fake()
    try:
        conn.execute(
            "INSERT INTO entities (id, name, entity_type) VALUES (901, 'Alpha NV', 'supplier')"
        )
        for tx_id, day in ((901, "2024-06-10"), (902, "2025-03-15")):
            conn.execute(
                "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
                "counterparty_name, bank_ref, import_batch, entity_id) "
                "VALUES (?, ?, ?, ?, '-1210.00', 'Alpha NV', ?, 'batch', 901)",
                (tx_id, IBAN, day, day, f"REF-{tx_id}"),
            )
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
            "VALUES (902, ?, '1210.00')",
            (DOC,),
        )
        conn.execute(
            "INSERT INTO bank_transaction_implied_vat "
            "(bank_transaction_id, source_bank_transaction_id) VALUES (901, 902)"
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize(("method", "path", "body"), VAT_LINE_REPLACEMENTS)
def test_vat_lines_are_not_replaced_under_a_closed_year_that_reads_them(
    client, fake, method, path, body
):
    # The document's own year, 2025, is open: the year that must not move is the
    # one of the movement that reads its VAT.
    _seed_a_closed_year_that_reads_the_document(fake)
    before = _vat_state(fake)
    response = client.request(method, path, json=body, auth=("boss", "pw"))
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "source of the implied VAT of bank transaction 901" in detail
    assert "closed year 2024" in detail and "reopens year 2024 first" in detail
    assert _vat_state(fake) == before


def test_a_figure_of_the_document_is_not_changed_under_a_closed_year_that_reads_it(client, fake):
    _seed_a_closed_year_that_reads_the_document(fake)
    refused = client.patch(f"/documents/{DOC}", json={"currency": "USD"}, auth=("boss", "pw"))
    assert refused.status_code == 400, refused.text
    assert "implied VAT of bank transaction 901" in refused.json()["detail"]
    # A field no figure depends on is still corrected.
    noted = client.patch(f"/documents/{DOC}", json={"description": "relu"}, auth=("boss", "pw"))
    assert noted.status_code == 200, noted.text
    conn = fake()
    try:
        row = conn.execute(
            "SELECT currency, description FROM documents WHERE id = ?", (DOC,)
        ).fetchone()
    finally:
        conn.close()
    assert tuple(row) == ("EUR", "relu")


# ---------------------------------------------------------------------------
# The bank transaction's force override is the superuser's
# ---------------------------------------------------------------------------


def _seed_bank_transaction(fake) -> int:
    conn = fake()
    try:
        cur = conn.execute(
            "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
            "counterparty_name, bank_ref, import_batch) "
            "VALUES (?, '2025-03-12', '2025-03-12', '-1210.00', 'Alpha NV', 'ref-1', 'b1')",
            (IBAN,),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _counterparty(fake, tx_id: int) -> str:
    conn = fake()
    try:
        return conn.execute(
            "SELECT counterparty_name FROM bank_transactions WHERE id = ?", (tx_id,)
        ).fetchone()["counterparty_name"]
    finally:
        conn.close()


def test_the_bank_force_override_is_the_superuser_s(client, fake):
    tx_id = _seed_bank_transaction(fake)
    overwrite = {"counterparty_name": "Beta BV"}
    forced = client.patch(
        f"/bank/transactions/{tx_id}?force=true", json=overwrite, auth=("clerk", "pw")
    )
    assert forced.status_code == 403
    unforced = client.patch(f"/bank/transactions/{tx_id}", json=overwrite, auth=("clerk", "pw"))
    assert unforced.status_code == 400  # only an empty field may be set without force
    assert _counterparty(fake, tx_id) == "Alpha NV"

    by_boss = client.patch(
        f"/bank/transactions/{tx_id}?force=true", json=overwrite, auth=("boss", "pw")
    )
    assert by_boss.status_code == 200, by_boss.text
    assert _counterparty(fake, tx_id) == "Beta BV"


# ---------------------------------------------------------------------------
# A user links a document to an OD entry, as the entry page lets it
# ---------------------------------------------------------------------------


def test_a_user_links_and_unlinks_a_document_on_an_od_entry(client, fake):
    _seed_document(fake)
    conn = fake()
    try:
        conn.execute(
            "INSERT INTO accounts (code, label, account_type) VALUES "
            "('604000', 'Purchases', 'expense'), ('440000', 'Suppliers', 'liability')"
        )
        entry_id = conn.execute(
            "INSERT INTO journal_entries (entry_date, journal_code, description) "
            "VALUES ('2025-03-10', 'OD', 'Supplier invoice F-1')"
        ).lastrowid
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (?, '604000', '1210.00', '0'), (?, '440000', '0', '1210.00')",
            (entry_id, entry_id),
        )
        conn.commit()
    finally:
        conn.close()

    linked = client.post(
        f"/journal/entries/{entry_id}/link-document",
        json={"document_id": DOC, "vat_date": "2025-03-10"},
        auth=("clerk", "pw"),
    )
    assert linked.status_code == 201, linked.text
    path = f"/journal/entries/{entry_id}/link-document/{DOC}"
    for body in (None, {"reason": "   "}):
        refused = client.request("DELETE", path, json=body, auth=("clerk", "pw"))
        assert refused.status_code == 400
        assert _count(fake, "entry_document_links") == 1

    reason = "The entry refers to another invoice"
    unlinked = client.request("DELETE", path, json={"reason": f" {reason} "}, auth=("clerk", "pw"))
    assert unlinked.status_code == 200, unlinked.text
    assert _count(fake, "entry_document_links") == 0
    entry_log = client.get(
        f"/audit-log/entry_document_link/{entry_id}", auth=("clerk", "pw")
    ).json()
    assert [(r["username"], r["action"]) for r in entry_log] == [
        ("clerk", "delete"),
        ("clerk", "create"),
    ]
    doc_log = client.get(f"/audit-log/document/{DOC}", auth=("clerk", "pw")).json()
    assert (doc_log[0]["username"], doc_log[0]["action"]) == ("clerk", "entry_document_unlink")
    changes = entry_log[0]["changes"]
    assert changes == doc_log[0]["changes"]
    assert changes["reason"] == reason
    doc_page = client.get(f"/dashboard/document/{DOC}", auth=("clerk", "pw"))
    assert doc_page.status_code == 200
    assert reason in doc_page.text
    assert changes["entry_id"] == {"old": entry_id, "new": None}
    assert changes["document_id"] == {"old": DOC, "new": None}
    assert changes["vat_date"] == {"old": "2025-03-10", "new": None}
    assert changes["allocated_amount"] == {"old": linked.json()["allocated_amount"], "new": None}


def test_failed_document_unlink_audit_preserves_the_link(client, fake, monkeypatch):
    from komptine import audit

    _seed_document(fake)
    entry_id = _seed_od_entry(fake)
    path = f"/journal/entries/{entry_id}/link-document"
    clerk = ("clerk", "pw")
    assert (
        client.post(
            path, json={"document_id": DOC, "vat_date": "2025-03-10"}, auth=clerk
        ).status_code
        == 201
    )
    before = _count(fake, "audit_log")
    log_audit = audit.log_audit

    def fail_document_audit(conn, username, action, entity_type, entity_id, changes):
        if entity_type == "document":
            raise RuntimeError("document audit unavailable")
        log_audit(conn, username, action, entity_type, entity_id, changes)

    monkeypatch.setattr(audit, "log_audit", fail_document_audit)
    with pytest.raises(RuntimeError, match="document audit unavailable"):
        client.request("DELETE", f"{path}/{DOC}", json={"reason": "Wrong invoice"}, auth=clerk)
    assert _count(fake, "entry_document_links") == 1
    assert _count(fake, "audit_log") == before


# ---------------------------------------------------------------------------
# The filed- and closed-year overrides of a match or a link are the superuser's
# ---------------------------------------------------------------------------

FILED_DOC = "0f" * 16
FILED_REASON = "Facture 2024 payée en 2026, correction voulue"


def _seed_filed_year_pair(fake, *, filed: bool = True) -> int:
    """A document dated in (BNB-filed) 2024 and a 2026 payment, same entity; the TX id."""
    conn = fake()
    try:
        entity_id = conn.execute(
            "INSERT INTO entities (name, entity_type) VALUES ('Exemple Conseil', 'supplier')"
        ).lastrowid
        tx_id = conn.execute(
            "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
            "counterparty_name, bank_ref, import_batch, entity_id) "
            "VALUES (?, '2026-01-08', '2026-01-08', '-121.00', 'Exemple Conseil', 'ref-f', "
            "'b1', ?)",
            (IBAN, entity_id),
        ).lastrowid
        conn.execute(
            "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            "currency, source_file, entity_id) VALUES (?, 'hash-filed', 'purchase_invoice', "
            "'Exemple Conseil', 'F2024-1', '2024-11-30', '100.00', '21.00', '121.00', 'EUR', "
            "'f.pdf', ?)",
            (FILED_DOC, entity_id),
        )
        if filed:
            conn.execute(
                "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
                "VALUES (2024, '2025-07-31T00:00:00', 'boss')"
            )
        conn.commit()
        return tx_id
    finally:
        conn.close()


def _close(fake, year: int) -> None:
    conn = fake()
    try:
        conn.execute(
            "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
            "trial_balance_json, vat_snapshots_json, metadata_json) "
            "VALUES (?, '2025-06-30T00:00:00', '{}', '{}', '[]', '[]', '{}')",
            (year,),
        )
        conn.commit()
    finally:
        conn.close()


def _closed_years(fake) -> list[int]:
    conn = fake()
    try:
        return [
            r[0]
            for r in conn.execute(
                "SELECT year FROM year_snapshots WHERE superseded_at IS NULL ORDER BY year"
            )
        ]
    finally:
        conn.close()


def _seed_od_entry(fake) -> int:
    conn = fake()
    try:
        conn.execute(
            "INSERT INTO accounts (code, label, account_type) VALUES "
            "('604000', 'Purchases', 'expense'), ('440000', 'Suppliers', 'liability')"
        )
        entry_id = conn.execute(
            "INSERT INTO journal_entries (entry_date, journal_code, description) "
            "VALUES ('2026-01-08', 'OD', 'Supplier invoice F2024-1')"
        ).lastrowid
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (?, '604000', '121.00', '0'), (?, '440000', '0', '121.00')",
            (entry_id, entry_id),
        )
        conn.commit()
        return entry_id
    finally:
        conn.close()


def _count(fake, table: str) -> int:
    conn = fake()
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def _created_with_override(fake, entity_type: str) -> list[dict]:
    conn = fake()
    try:
        return [
            json.loads(r["changes"])
            for r in conn.execute(
                "SELECT changes FROM audit_log WHERE action = 'create' AND entity_type = ? "
                "ORDER BY id",
                (entity_type,),
            )
        ]
    finally:
        conn.close()


@pytest.mark.parametrize("flag", ["allow_filed_year", "allow_closed_year"])
def test_a_user_cannot_override_the_year_guards_of_a_match(client, fake, flag):
    tx_id = _seed_filed_year_pair(fake)
    before = _snapshot(fake)
    response = client.post(
        "/match/manual",
        json={"bank_tx_id": tx_id, "document_id": FILED_DOC, flag: True, "reason": FILED_REASON},
        auth=("clerk", "pw"),
    )
    assert response.status_code == 403, response.text
    assert _snapshot(fake) == before
    assert _count(fake, "allocations") == 0


def test_the_superuser_overrides_the_filed_year_guard_of_a_match_with_a_reason(client, fake):
    tx_id = _seed_filed_year_pair(fake)
    body = {"bank_tx_id": tx_id, "document_id": FILED_DOC, "allow_filed_year": True}
    for blank in ({}, {"reason": "   "}):
        refused = client.post("/match/manual", json={**body, **blank}, auth=("boss", "pw"))
        assert refused.status_code == 400, refused.text
        assert "reason" in refused.json()["detail"]
    assert _count(fake, "allocations") == 0

    done = client.post("/match/manual", json={**body, "reason": FILED_REASON}, auth=("boss", "pw"))
    assert done.status_code == 200, done.text
    (created,) = _created_with_override(fake, "allocation")
    assert created["allow_filed_year"] == {"old": None, "new": True}
    assert created["reason"] == FILED_REASON


def test_a_user_cannot_link_a_document_into_a_filed_year(client, fake):
    _seed_filed_year_pair(fake)
    entry_id = _seed_od_entry(fake)
    response = client.post(
        f"/journal/entries/{entry_id}/link-document",
        json={
            "document_id": FILED_DOC,
            "vat_date": "2024-11-30",
            "allow_filed_year": True,
            "reason": FILED_REASON,
        },
        auth=("clerk", "pw"),
    )
    assert response.status_code == 403, response.text
    assert _count(fake, "entry_document_links") == 0


def test_the_superuser_links_into_a_filed_year_with_a_reason(client, fake):
    _seed_filed_year_pair(fake)
    entry_id = _seed_od_entry(fake)
    body = {"document_id": FILED_DOC, "vat_date": "2024-11-30", "allow_filed_year": True}
    path = f"/journal/entries/{entry_id}/link-document"
    refused = client.post(path, json=body, auth=("boss", "pw"))
    assert refused.status_code == 400, refused.text
    assert "reason" in refused.json()["detail"]
    assert _count(fake, "entry_document_links") == 0

    done = client.post(path, json={**body, "reason": FILED_REASON}, auth=("boss", "pw"))
    assert done.status_code == 201, done.text
    (created,) = _created_with_override(fake, "entry_document_link")
    assert created["allow_filed_year"] == {"old": None, "new": True}
    assert created["reason"] == FILED_REASON


# ---------------------------------------------------------------------------
# A closed year is reopened by the superuser, with a reason, before it moves
# ---------------------------------------------------------------------------

CLOSED_REASON = "Facture 2024 reçue en retard"


def test_a_user_cannot_reopen_a_closed_year_through_a_match(client, fake):
    tx_id = _seed_filed_year_pair(fake, filed=False)
    _close(fake, 2024)
    body = {"bank_tx_id": tx_id, "document_id": FILED_DOC}

    refused = client.post("/match/manual", json=body, auth=("clerk", "pw"))
    assert refused.status_code == 400, refused.text
    assert "closed year 2024" in refused.json()["detail"]
    forbidden = client.post(
        "/match/manual",
        json={**body, "reopen_closed_year": True, "reason": CLOSED_REASON},
        auth=("clerk", "pw"),
    )
    assert forbidden.status_code == 403, forbidden.text

    assert _count(fake, "allocations") == 0
    assert _closed_years(fake) == [2024]


def test_the_superuser_reopens_a_closed_year_through_a_match_with_a_reason(client, fake):
    tx_id = _seed_filed_year_pair(fake, filed=False)
    _close(fake, 2024)
    body = {"bank_tx_id": tx_id, "document_id": FILED_DOC, "reopen_closed_year": True}

    refused = client.post("/match/manual", json=body, auth=("boss", "pw"))
    assert refused.status_code == 400, refused.text
    assert "reason" in refused.json()["detail"]
    assert _closed_years(fake) == [2024]

    done = client.post("/match/manual", json={**body, "reason": CLOSED_REASON}, auth=("boss", "pw"))
    assert done.status_code == 200, done.text
    assert _closed_years(fake) == []
    assert _count(fake, "allocations") == 1


def test_a_link_into_a_closed_year_needs_the_superuser_to_reopen_it(client, fake):
    _seed_filed_year_pair(fake, filed=False)
    entry_id = _seed_od_entry(fake)
    _close(fake, 2024)
    path = f"/journal/entries/{entry_id}/link-document"
    body = {"document_id": FILED_DOC, "vat_date": "2024-11-30"}

    refused = client.post(path, json=body, auth=("boss", "pw"))
    assert refused.status_code == 409, refused.text
    assert "closed year 2024" in refused.json()["detail"]
    reopen = {**body, "reopen_closed_year": True, "reason": CLOSED_REASON}
    assert client.post(path, json=reopen, auth=("clerk", "pw")).status_code == 403
    assert _count(fake, "entry_document_links") == 0
    assert _closed_years(fake) == [2024]

    done = client.post(path, json=reopen, auth=("boss", "pw"))
    assert done.status_code == 201, done.text
    assert _closed_years(fake) == []


@pytest.mark.parametrize("lock", ["closed", "filed"])
def test_unlinking_a_closed_or_filed_year_link_is_refused(client, fake, lock):
    _seed_filed_year_pair(fake, filed=lock == "filed")
    entry_id = _seed_od_entry(fake)
    conn = fake()
    try:
        conn.execute(
            "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, "
            "vat_date) VALUES (?, ?, '121.00', '2024-11-30')",
            (entry_id, FILED_DOC),
        )
        conn.commit()
    finally:
        conn.close()
    if lock == "closed":
        _close(fake, 2024)

    response = client.request(
        "DELETE",
        f"/journal/entries/{entry_id}/link-document/{FILED_DOC}",
        json={"reason": "Wrong invoice"},
        auth=("boss", "pw"),
    )

    assert response.status_code == 409, response.text
    assert "year 2024" in response.json()["detail"]
    assert _count(fake, "entry_document_links") == 1


def test_reopening_a_year_needs_a_reason(client, fake):
    _close(fake, 2024)

    refused = client.post("/fiscal-periods/reopen-year", json={"year": 2024}, auth=("boss", "pw"))
    assert refused.status_code == 400, refused.text
    assert _closed_years(fake) == [2024]

    done = client.post(
        "/fiscal-periods/reopen-year",
        json={"year": 2024, "reason": CLOSED_REASON},
        auth=("boss", "pw"),
    )
    assert done.status_code == 200, done.text
    assert done.json()["reopened_years"] == [2024]
    assert _closed_years(fake) == []


# ---------------------------------------------------------------------------
# The guide states the role each workflow step needs
# ---------------------------------------------------------------------------

_ROUTE_MENTION = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE) (/[\w\-./{}]*)")


def _dispatched(app, method: str, path: str) -> str | None:
    """The route a call to a path the guide names (``{id}`` placeholders) reaches."""
    concrete = re.sub(r"\{[^}]*\}", "1", path.rstrip("."))
    return dispatched_route_template(app.routes, _scope(method, concrete))


def _named_routes(node, role, found: list) -> None:
    """``(role, method, path)`` for each route named under ``node``.

    The role is the one stated by the nearest enclosing dict with a "role".
    """
    if isinstance(node, dict):
        role = node.get("role", role)
        for value in node.values():
            _named_routes(value, role, found)
    elif isinstance(node, list):
        for item in node:
            _named_routes(item, role, found)
    elif isinstance(node, str):
        for method, path in _ROUTE_MENTION.findall(node):
            found.append((role, method, path))


def test_every_route_an_agent_workflow_names_is_open_to_the_role_it_states(app, client):
    workflows = client.get("/guide", auth=("boss", "pw")).json()["agent_workflows"]
    assert workflows
    for name, workflow in workflows.items():
        assert workflow["role"] in _API_ROLE_RANK, name
        for step in workflow.get("steps", ()):
            assert step["role"] in _API_ROLE_RANK, (name, step["step"])
        found: list = []
        _named_routes(workflow, None, found)
        assert found, name
        for role, method, path in found:
            template = _dispatched(app, method, path)
            assert template is not None, (name, method, path)
            least = api_route_least_role(method, template)
            assert least is not None, (name, method, template)
            assert _API_ROLE_RANK[role] >= _API_ROLE_RANK[least], (name, role, method, path)


def test_the_guide_s_critical_rules_say_which_routes_are_the_superuser_s(app, client):
    rules = client.get("/guide", auth=("boss", "pw")).json()["critical_rules"]
    for name, text in rules.items():
        for mention in _ROUTE_MENTION.finditer(text):
            method, path = mention.groups()
            template = _dispatched(app, method, path)
            assert template is not None, (name, method, path)
            if api_route_least_role(method, template) == "superuser":
                after = text[mention.end() : mention.end() + 40]
                assert "superuser" in after, (name, method, path)


# ---------------------------------------------------------------------------
# A route nobody filed is closed
# ---------------------------------------------------------------------------


def test_an_unfiled_route_is_refused_to_every_role_but_superuser(app, client):
    app.add_api_route("/brand-new", lambda: {"ok": True}, methods=["GET", "POST"])
    for method in ("GET", "POST"):
        for user in ("clerk", "viewer"):
            response = client.request(method, "/brand-new", auth=(user, "pw"))
            assert response.status_code == 403, (method, user)
        assert client.request(method, "/brand-new", auth=("boss", "pw")).status_code == 200


# ---------------------------------------------------------------------------
# API tokens: the owner or a superuser
# ---------------------------------------------------------------------------


def test_a_user_issues_tokens_for_itself_only(client, fake):
    own = client.post("/auth/tokens", json={"label": "script"}, auth=("clerk", "pw"))
    assert own.status_code == 201
    assert own.json()["username"] == "clerk"

    foreign = client.post(
        "/auth/tokens", json={"username": "boss", "label": "x"}, auth=("clerk", "pw")
    )
    assert foreign.status_code == 403
    conn = fake()
    try:
        owners = [r["username"] for r in conn.execute("SELECT username FROM api_tokens")]
    finally:
        conn.close()
    assert owners == ["clerk"]


def test_a_user_lists_and_revokes_its_own_tokens_only(client, fake):
    conn = fake()
    try:
        boss_token, _ = issue_token(conn, "boss", "admin script")
        clerk_token, _ = issue_token(conn, "clerk", "my script")
    finally:
        conn.close()

    listed = client.get("/auth/tokens", auth=("clerk", "pw"))
    assert [t["id"] for t in listed.json()] == [clerk_token["id"]]
    other = client.get("/auth/tokens", params={"username": "boss"}, auth=("clerk", "pw"))
    assert other.status_code == 403

    stolen = client.delete(f"/auth/tokens/{boss_token['id']}", auth=("clerk", "pw"))
    assert stolen.status_code == 404
    mine = client.delete(f"/auth/tokens/{clerk_token['id']}", auth=("clerk", "pw"))
    assert mine.status_code == 200

    conn = fake()
    try:
        revoked = {
            r["username"]: r["revoked_at"]
            for r in conn.execute("SELECT username, revoked_at FROM api_tokens")
        }
    finally:
        conn.close()
    assert revoked["boss"] is None
    assert revoked["clerk"] is not None


def test_a_superuser_manages_everyone_s_tokens(client):
    issued = client.post(
        "/auth/tokens", json={"username": "clerk", "label": "for clerk"}, auth=("boss", "pw")
    )
    assert issued.status_code == 201
    assert issued.json()["username"] == "clerk"
    listed = client.get("/auth/tokens", auth=("boss", "pw")).json()
    assert [t["username"] for t in listed] == ["clerk"]
    revoked = client.delete(f"/auth/tokens/{issued.json()['id']}", auth=("boss", "pw"))
    assert revoked.status_code == 200
    assert client.delete("/auth/tokens/999", auth=("boss", "pw")).status_code == 404


# ---------------------------------------------------------------------------
# The role tables, reviewed
#
# A literal copy, not the code's own constants: moving a route from one role
# to another must change this copy too, so the move shows in the diff a
# reviewer reads. Every superuser route is then asked by 'user' and
# 'fiscaliste', every user route by 'fiscaliste', and each must refuse.
# ---------------------------------------------------------------------------

# The superuser's alone.
REVIEWED_SUPERUSER_ROUTES = frozenset(
    {
        "DELETE /accruals/{accrual_id}",
        "DELETE /bank/accounts/{iban}",
        "DELETE /documents/{doc_id}/file",
        "DELETE /files/{file_id}",
        "DELETE /fiscal-periods/integrity-waiver/{waiver_id}",
        "DELETE /intercompany/mappings/{local_code}/{remote_code}",
        "DELETE /journal/entries/{entry_id}",
        "DELETE /vat/filing-mode",
        "DELETE /vat/regularisations/{regularisation_id}",
        "DELETE /vehicles/{vehicle_id}",
        "DELETE /vehicles/{vehicle_id}/assets/{asset_id}",
        "DELETE /vehicles/{vehicle_id}/expense-accounts/{account_code}",
        "DELETE /wage-reconciliation/no-payroll/{year}",
        "DELETE /wage-reconciliation/waiver/{waiver_id}",
        "DELETE /wage-redistribution/{year}",
        "PATCH /bank/accounts/{iban}",
        "PATCH /files/{file_id}",
        "PATCH /fixed-assets/{asset_id}",
        "PATCH /positions/{position_id}",
        "PATCH /vat/submission/{year}/{period}",
        "PATCH /vehicles/{vehicle_id}",
        "POST /accounts",
        "POST /accounts/seed",
        "POST /accruals",
        "POST /bank/accounts",
        "POST /entities/import",
        "POST /files/backfill-page-counts",
        "POST /fiscal-periods/biztax/mark-filed",
        "POST /fiscal-periods/biztax/mark-unfiled",
        "POST /fiscal-periods/bnb/mark-filed",
        "POST /fiscal-periods/bnb/mark-unfiled",
        "POST /fiscal-periods/close-year",
        "POST /fiscal-periods/integrity-waiver",
        "POST /fiscal-periods/reopen-year",
        "POST /fixed-assets",
        "POST /fixed-assets/from-booking",
        "POST /fixed-assets/import-csv",
        "POST /fixed-assets/{asset_id}/void",
        "POST /fx/rates/seed",
        "POST /intercompany/mappings",
        "POST /journal/entries",
        "POST /journal/recalculate-vat",
        "POST /opening/import",
        "POST /positions",
        "POST /positions/{position_id}/close",
        "POST /positions/{position_id}/void",
        "POST /vat/filing-mode",
        "POST /vat/filing-mode/end",
        "POST /vat/filings",
        "POST /vat/regularisations",
        "POST /vat/submission",
        "POST /vat/submissions/import-csv",
        "PUT /accounts/{code}/vat-deductibility",
        "POST /vehicles",
        "POST /vehicles/{vehicle_id}/assets",
        "POST /vehicles/{vehicle_id}/expense-accounts",
        "POST /wage-reconciliation/no-payroll",
        "POST /wage-reconciliation/waiver",
        "POST /wage-redistribution",
        "PUT /biztax/filing-data/{section}",
        "PUT /bnb/debt-maturity",
        "PUT /company-info/{key}",
        "PUT /documents/{doc_id}/vat-lines",
        "PUT /fixed-assets/{asset_id}/disposal-proceeds",
        "PUT /journal/entries/{entry_id}",
    }
)

# 'user' and up (an agent's role).
REVIEWED_USER_ROUTES = frozenset(
    {
        "DELETE /auth/tokens/{token_id}",
        "DELETE /bank/offsets/{offset_id}",
        "DELETE /bank/transactions/{tx_id}/book",
        "DELETE /bank/transactions/{tx_id}/implied-vat",
        "DELETE /entities/aliases/{alias_id}",
        "DELETE /entities/ibans/{iban_id}",
        "DELETE /entities/vat-numbers/{vat_number_id}",
        "DELETE /entities/{entity_id}",
        "DELETE /journal/entries/{entry_id}/link-document/{document_id}",
        "DELETE /match/allocation/{allocation_id}",
        "DELETE /rules/{rule_id}",
        "GET /accounts",
        "GET /accounts/{code}",
        "GET /accruals",
        "GET /accruals/audit",
        "GET /audit",
        "GET /audit-log/{entity_type}/{entity_id}",
        "GET /auth/tokens",
        "GET /bank/accounts",
        "GET /bank/transactions",
        "GET /bank/transactions/{tx_id}",
        "GET /bank/transactions/{tx_id}/implied-vat",
        "GET /bank/transactions/{tx_id}/notes",
        "GET /bank/transactions/{tx_id}/offsets",
        "GET /biztax/facts",
        "GET /biztax/filing-data",
        "GET /biztax/fill-sheet",
        "GET /biztax/return",
        "GET /bnb/debt-maturity",
        "GET /bnb/status",
        "GET /companies",
        "GET /company-info/{key}",
        "GET /docs",
        "GET /docs/oauth2-redirect",
        "GET /doctor",
        "GET /documents",
        "GET /documents/parsing-prompt",
        "GET /documents/{doc_id}",
        "GET /documents/{doc_id}/file",
        "GET /documents/{doc_id}/notes",
        "GET /documents/{doc_id}/parse-history",
        "GET /entities",
        "GET /entities/categories",
        "GET /entities/export",
        "GET /entities/iban-conflicts",
        "GET /entities/structured-comm-conflicts",
        "GET /entities/{entity_id}",
        "GET /entities/{entity_id}/aliases",
        "GET /entities/{entity_id}/ibans",
        "GET /entities/{entity_id}/vat-numbers",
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
        "GET /files",
        "GET /files/hashes",
        "GET /files/unparsed",
        "GET /files/{file_id}",
        "GET /files/{file_id}/parse-data",
        "GET /fiscal-periods/filing-status",
        "GET /fiscal-periods/integrity-check",
        "GET /fiscal-periods/readiness-check",
        "GET /fiscal-periods/snapshots",
        "GET /fixed-assets",
        "GET /fixed-assets/pending",
        "GET /fixed-assets/{asset_id}",
        "GET /fx/rates",
        "GET /guide",
        "GET /intercompany/mappings",
        "GET /intercompany/reconcile",
        "GET /journal/entries",
        "GET /journal/entries/{entry_id}",
        "GET /journal/entries/{entry_id}/linked-documents",
        "GET /match/audit",
        "GET /match/matchable-entities",
        "GET /match/report",
        "GET /match/unmatched-by-entity",
        "GET /openapi.json",
        "GET /positions",
        "GET /positions/carrying",
        "GET /positions/{position_id}",
        "GET /redoc",
        "GET /reports/dna",
        "GET /reports/ledger/{account_code}",
        "GET /reports/pnl",
        "GET /reports/pnl-by-entity",
        "GET /reports/trial-balance",
        "GET /rules",
        "GET /rules/audit",
        "GET /tax-advice/{year}",
        "GET /vat/accrual-comparison",
        "GET /vat/client-listing",
        "GET /vat/client-listing.xml",
        "GET /vat/export.xml",
        "GET /vat/filing-mode",
        "GET /vat/intra-listing",
        "GET /vat/intra-listing.xml",
        "GET /vat/prepare",
        "GET /vat/reconcile",
        "GET /vat/reconcile-summary",
        "GET /vat/return",
        "GET /vehicles",
        "GET /vehicles/dna",
        "GET /vehicles/{vehicle_id}",
        "GET /vehicles/{vehicle_id}/assets",
        "GET /vehicles/{vehicle_id}/expense-accounts",
        "GET /wage-reconciliation",
        "GET /wage-redistribution",
        "PATCH /bank/transactions/{tx_id}",
        "PATCH /documents/{doc_id}",
        "PATCH /entities/{entity_id}",
        "PATCH /rules/{rule_id}",
        "POST /auth/tokens",
        "POST /bank/bulk-book",
        "POST /bank/bulk-lock",
        "POST /bank/bulk-rebook",
        "POST /bank/import",
        "POST /bank/transactions/{tx_id}/book",
        "POST /bank/transactions/{tx_id}/notes",
        "POST /bank/transactions/{tx_id}/offset",
        "POST /documents",
        "POST /documents/dedup-void",
        "POST /documents/detect-duplicates",
        "POST /documents/import",
        "POST /documents/parse",
        "POST /documents/{doc_id}/apply-reparse",
        "POST /documents/{doc_id}/file",
        "POST /documents/{doc_id}/mark-duplicate",
        "POST /documents/{doc_id}/notes",
        "POST /documents/{doc_id}/reparse",
        "POST /documents/{doc_id}/unvoid",
        "POST /documents/{doc_id}/void",
        "POST /entities",
        "POST /entities/aggregate",
        "POST /entities/apply-recheck-selection",
        "POST /entities/bulk-delete",
        "POST /entities/recheck-links",
        "POST /entities/{entity_id}/aliases",
        "POST /entities/{entity_id}/ibans",
        "POST /entities/{entity_id}/map-name",
        "POST /entities/{entity_id}/merge",
        "POST /entities/{entity_id}/vat-numbers",
        "POST /files",
        "POST /files/{file_id}/parse",
        "POST /files/{file_id}/parse-and-create",
        "POST /issues",
        "POST /journal/auto-book-bank-to-account",
        "POST /journal/entries/{entry_id}/link-document",
        "POST /match/apply-selected",
        "POST /match/auto",
        "POST /match/auto-stream",
        "POST /match/manual",
        "POST /rules",
        "PUT /bank/transactions/{tx_id}/implied-vat",
        "PUT /bank/transactions/{tx_id}/lock",
        "PUT /bank/transactions/{tx_id}/rebook",
        "PUT /entities/{entity_id}",
        "PUT /tax-advice/{year}",
    }
)

# 'fiscaliste' and up.
REVIEWED_FISCALISTE_ROUTES = frozenset(
    {
        "GET /export/balance-sheet.xlsx",
        "GET /export/pnl.xlsx",
        "GET /reports/balance-sheet",
    }
)

# The dashboard routes a 'user' opens (the prefix list, route by route).
REVIEWED_USER_DASHBOARD = frozenset(
    {
        "GET /dashboard/account",
        "GET /dashboard/bank",
        "GET /dashboard/bank/export.xlsx",
        "GET /dashboard/bank/page",
        "GET /dashboard/bank/search",
        "GET /dashboard/bank/sorted",
        "GET /dashboard/bank/{tx_id}",
        "GET /dashboard/bank/{tx_id}/expand",
        "GET /dashboard/coverage",
        "GET /dashboard/coverage.xlsx",
        "GET /dashboard/document/{doc_id}",
        "GET /dashboard/documents",
        "GET /dashboard/documents/bulk-upload",
        "GET /dashboard/documents/pending-addressee",
        "GET /dashboard/documents/search",
        "GET /dashboard/documents/upload",
        "GET /dashboard/entities",
        "GET /dashboard/entities/suggest-vat",
        "GET /dashboard/entity/{entity_id}",
        "GET /dashboard/explications",
        "GET /dashboard/feedback",
        "GET /dashboard/fixed-assets",
        "GET /dashboard/form-275f",
        "GET /dashboard/form-275f.pdf",
        "GET /dashboard/form-275f.xlsx",
        "GET /dashboard/form-275u",
        "GET /dashboard/form-275u.pdf",
        "GET /dashboard/form-275u.xlsx",
        "GET /dashboard/matching",
        "GET /dashboard/tax-advice",
        "POST /dashboard/account/change-password",
        "POST /dashboard/account/sessions/revoke-others",
        "POST /dashboard/account/sessions/{session_id}/revoke",
        "POST /dashboard/fixed-assets/deregister",
        "POST /dashboard/fixed-assets/register",
        "POST /dashboard/fixed-assets/rename",
        "PUT /dashboard/bank/{tx_id}/notes",
        "PUT /dashboard/bank/{tx_id}/toggle-doc-na",
        "PUT /dashboard/bank/{tx_id}/toggle-lock",
        "PUT /dashboard/document/{doc_id}/notes",
    }
)


def _filled(template: str) -> str:
    """A request path the router dispatches to ``template``."""

    def value(match: re.Match) -> str:
        name = match.group(1).split(":")[0]
        if "iban" in name:
            return IBAN
        if name in ("file_id", "doc_id", "document_id", "file_hash"):
            return MD5
        if "year" in name:
            return "2025"
        return "1"

    return re.sub(r"\{([^}]+)\}", value, template)


def _user_dashboard_routes(app) -> set[str]:
    from komptine.auth import _NORMAL_USER_PREFIXES

    found = set()
    for route in dispatch_order(app.routes):
        template = route_template(route)
        if not template.startswith("/dashboard"):
            continue
        path = _filled(template)
        if any(path.startswith(prefix) for prefix in _NORMAL_USER_PREFIXES):
            found |= {f"{m} {template}" for m in route_methods(route) if m != "HEAD"}
    return found


def test_the_api_tables_are_the_reviewed_ones():
    for code, reviewed in (
        (_API_SUPERUSER_ROUTES, REVIEWED_SUPERUSER_ROUTES),
        (_API_USER_ROUTES, REVIEWED_USER_ROUTES),
        (_API_FISCALISTE_ROUTES, REVIEWED_FISCALISTE_ROUTES),
    ):
        assert {"added": sorted(code - reviewed), "removed": sorted(reviewed - code)} == {
            "added": [],
            "removed": [],
        }


def test_the_dashboard_a_user_opens_is_the_reviewed_one(app):
    opened = _user_dashboard_routes(app)
    assert {
        "added": sorted(opened - REVIEWED_USER_DASHBOARD),
        "removed": sorted(REVIEWED_USER_DASHBOARD - opened),
    } == {"added": [], "removed": []}


def test_every_user_prefix_opens_a_page(app):
    """A prefix that matches no route grants nothing, and hides that it grants nothing."""
    from komptine.auth import _NORMAL_USER_PREFIXES

    templates = [
        _filled(route_template(r))
        for r in dispatch_order(app.routes)
        if route_template(r).startswith("/dashboard")
    ]
    dead = [p for p in _NORMAL_USER_PREFIXES if not any(t.startswith(p) for t in templates)]
    assert dead == []


@pytest.mark.parametrize("route", sorted(REVIEWED_SUPERUSER_ROUTES))
@pytest.mark.parametrize(("login", "role"), [("clerk", "user"), ("viewer", "fiscaliste")])
def test_each_superuser_route_refuses_the_lower_roles(client, fake, route, login, role):
    method, template = route.split(" ", 1)
    before = _snapshot(fake)
    response = client.request(method, _filled(template), json=None, auth=(login, "pw"))
    assert response.status_code == 403, route
    assert response.json() == {"detail": f"Forbidden for the '{role}' role."}
    assert _snapshot(fake) == before


@pytest.mark.parametrize("route", sorted(REVIEWED_USER_ROUTES - REVIEWED_FISCALISTE_ROUTES))
def test_each_user_route_refuses_the_fiscaliste(client, fake, route):
    method, template = route.split(" ", 1)
    before = _snapshot(fake)
    response = client.request(method, _filled(template), json=None, auth=("viewer", "pw"))
    assert response.status_code == 403, route
    assert response.json() == {"detail": "Forbidden for the 'fiscaliste' role."}
    assert _snapshot(fake) == before


# ---------------------------------------------------------------------------
# lecteur: a read-only API reader, 20 routes and nothing else
#
# Deliberately minimal. A route outside the list answers 403 by design;
# widening it is one line in auth._API_LECTEUR_ROUTES plus this copy, by a
# pull request the maintainer approves. A literal copy, as above.
# ---------------------------------------------------------------------------

REVIEWED_LECTEUR_ROUTES = frozenset(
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

LECTEUR_FILE = b"%PDF-1.4 synthetic invoice of Alpha NV\n"


def _seed_lecteur_books(fake, files_dir, monkeypatch) -> dict:
    """A supplier, one bank payment, its entry, and its invoice with a stored file."""
    from komptine import storage
    from komptine.utils import compute_md5

    monkeypatch.setenv("KOMPTINE_FILES_DIR", str(files_dir))
    md5 = compute_md5(LECTEUR_FILE)
    storage.upload_file(md5, LECTEUR_FILE, "f1.pdf", "application/pdf")
    conn = fake()
    try:
        conn.execute(
            "INSERT INTO accounts (code, label, account_type) VALUES "
            "('604000', 'Purchases', 'expense'), ('550000', 'Bank', 'asset')"
        )
        conn.execute("INSERT INTO bank_accounts (iban, account_code) VALUES (?, '550000')", (IBAN,))
        entity_id = conn.execute("INSERT INTO entities (name) VALUES ('Alpha NV')").lastrowid
        tx_id = conn.execute(
            "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
            "counterparty_name, bank_ref, import_batch, entity_id) "
            "VALUES (?, '2025-03-12', '2025-03-12', '-1210.00', 'Alpha NV', 'ref-1', 'b1', ?)",
            (IBAN, entity_id),
        ).lastrowid
        entry_id = conn.execute(
            "INSERT INTO journal_entries (entry_date, journal_code, description, "
            "bank_transaction_id) VALUES ('2025-03-12', 'FIN', 'Alpha NV F-1', ?)",
            (tx_id,),
        ).lastrowid
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (?, '604000', '1210.00', '0'), (?, '550000', '0', '1210.00')",
            (entry_id, entry_id),
        )
        conn.execute(
            "INSERT INTO document_files (id, filename, content_type, file_size) "
            "VALUES (?, 'f1.pdf', 'application/pdf', ?)",
            (md5, len(LECTEUR_FILE)),
        )
        conn.execute(
            "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            "currency, source_file, file_key, entity_id) VALUES (?, 'hash-f1', "
            "'purchase_invoice', 'Alpha NV', 'F-1', '2025-03-10', '1000.00', '210.00', "
            "'1210.00', 'EUR', 'f1.pdf', ?, ?)",
            (md5, md5, entity_id),
        )
        conn.execute(
            "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
            "VALUES (?, ?, '1210.00', '2025-03-10')",
            (entry_id, md5),
        )
        conn.execute(
            "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
            "VALUES ('quarter', 2025, 1, '2025-04-20', '{}')"
        )
        conn.execute(
            "INSERT INTO document_parse_attempts (file_hash, document_type, "
            "supplier_or_customer, amount_incl_vat) "
            "VALUES (?, 'purchase_invoice', 'Alpha NV', '1210.00')",
            (md5,),
        )
        conn.commit()
    finally:
        conn.close()
    return {"entity_id": entity_id, "tx_id": tx_id, "entry_id": entry_id, "doc_id": md5}


def _lecteur_token(fake) -> dict:
    """A bearer header for 'reader', its token issued as the operator's CLI issues one."""
    conn = fake()
    try:
        _record, token = issue_token(conn, "reader", "external reader")
    finally:
        conn.close()
    return {"Authorization": f"Bearer {token}"}


def test_the_lecteur_routes_are_the_reviewed_ones(app):
    assert {
        "added": sorted(_API_LECTEUR_ROUTES - REVIEWED_LECTEUR_ROUTES),
        "removed": sorted(REVIEWED_LECTEUR_ROUTES - _API_LECTEUR_ROUTES),
    } == {"added": [], "removed": []}
    assert len(_API_LECTEUR_ROUTES) == 20
    # Every one is a read the app has: a filing for a gone route grants nothing.
    assert _registered_routes(app) >= _API_LECTEUR_ROUTES
    assert all(route.startswith("GET ") for route in _API_LECTEUR_ROUTES)
    # Reads a 'user' already makes: the role widens nobody's access.
    assert _API_LECTEUR_ROUTES <= _API_USER_ROUTES


def test_is_api_allowed_for_lecteur(users_file):
    assert is_api_allowed("GET", "/documents/{doc_id}/file", "reader")
    assert is_api_allowed("HEAD", "/files/hashes", "reader")
    assert not is_api_allowed("POST", "/documents", "reader")
    assert not is_api_allowed("GET", "/reports/pnl", "reader")
    assert not is_api_allowed("GET", "/auth/tokens", "reader")
    assert not is_api_allowed("GET", "/no-such-route", "reader")


def test_a_lecteur_token_reaches_its_20_routes_and_nothing_else(app, client, fake):
    """The walk: every registered route and method, with a lecteur token.

    The 20 answer; every other route (dashboard pages and token routes
    included) answers 403 before its handler runs, and nothing is written.
    komptine's public paths (the login page, the health check, static files)
    answer everyone, as they always did, and are not walked.
    """
    headers = _lecteur_token(fake)

    def written(snapshot: dict) -> dict:
        # The token's last_used_at moves with every call: authentication, not a write.
        tokens = [row[:5] + row[6:] for row in snapshot["api_tokens"]]
        return {**snapshot, "api_tokens": tokens}

    before = written(_snapshot(fake))
    answered, refused = set(), set()
    for route in dispatch_order(app.routes):
        template = route_template(route)
        if is_public_path(template):
            continue
        for method in sorted(route_methods(route) - {"HEAD"}):
            key = f"{method} {template}"
            response = client.request(
                method, _filled(template), headers=headers, follow_redirects=False
            )
            (refused if response.status_code == 403 else answered).add(key)
    assert answered == set(REVIEWED_LECTEUR_ROUTES)
    assert "GET /dashboard/documents" in refused
    assert "GET /dashboard/" in refused
    assert {"GET /auth/tokens", "POST /auth/tokens", "DELETE /auth/tokens/{token_id}"} <= refused
    assert written(_snapshot(fake)) == before


def test_a_lecteur_is_refused_with_its_role_named(client, fake):
    headers = _lecteur_token(fake)
    response = client.post("/documents", json={}, headers=headers)
    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden for the 'lecteur' role."}
    page = client.get("/dashboard/bank", headers=headers, follow_redirects=False)
    assert page.status_code == 403
    assert page.headers["content-type"].startswith("text/html")


def test_a_lecteur_session_is_held_to_the_same_list(client, fake):
    conn = fake()
    try:
        session = create_session(conn, "reader")
    finally:
        conn.close()
    client.cookies.set("komptine_session", session)
    try:
        assert client.get("/accounts").status_code == 200
        assert client.get("/reports/trial-balance").status_code == 403
        assert client.get("/dashboard/documents", follow_redirects=False).status_code == 403
    finally:
        client.cookies.clear()


def test_the_20_answer_without_an_anthropic_key(client, fake, tmp_path, monkeypatch):
    """None of the 20 runs a model: with no key, and no client that can be built, each answers."""
    import anthropic

    def no_model(*_args, **_kwargs):
        raise AssertionError("a lecteur read tried to build an Anthropic client")

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(anthropic, "Anthropic", no_model)
    ids = _seed_lecteur_books(fake, tmp_path / "files", monkeypatch)
    headers = _lecteur_token(fake)
    year = {"from": "2025-01-01", "to": "2025-12-31"}
    doc = ids["doc_id"]
    calls = {
        "GET /entities": ("/entities", None),
        "GET /entities/{entity_id}": (f"/entities/{ids['entity_id']}", None),
        "GET /bank/transactions": ("/bank/transactions", {**year, "entity_id": ids["entity_id"]}),
        "GET /bank/transactions/{tx_id}": (f"/bank/transactions/{ids['tx_id']}", None),
        "GET /reports/pnl-by-entity": ("/reports/pnl-by-entity", year),
        "GET /journal/entries": ("/journal/entries", {**year, "bank_tx_id": ids["tx_id"]}),
        "GET /journal/entries/{entry_id}": (f"/journal/entries/{ids['entry_id']}", None),
        "GET /reports/ledger/{account_code}": ("/reports/ledger/604000", year),
        "GET /accounts": ("/accounts", None),
        "GET /documents": ("/documents", {**year, "search": "Alpha"}),
        "GET /documents/{doc_id}": (f"/documents/{doc}", None),
        "GET /documents/{doc_id}/parse-history": (f"/documents/{doc}/parse-history", None),
        "GET /documents/{doc_id}/file": (f"/documents/{doc}/file", None),
        "GET /files/hashes": ("/files/hashes", None),
        "GET /vat/return": ("/vat/return", {"year": 2025, "period": 1}),
        "GET /vat/reconcile": ("/vat/reconcile", {"year": 2025, "period": 1}),
        "GET /vat/reconcile-summary": (
            "/vat/reconcile-summary",
            {"year_from": 2025, "year_to": 2025},
        ),
        "GET /vat/filing-mode": ("/vat/filing-mode", None),
        "GET /vat/prepare": ("/vat/prepare", {"year": 2025, "quarter": 1}),
        "GET /journal/entries/{entry_id}/linked-documents": (
            f"/journal/entries/{ids['entry_id']}/linked-documents",
            None,
        ),
    }
    assert set(calls) == set(REVIEWED_LECTEUR_ROUTES)
    # komptine prepares no return for this company (filing mode off): its own 409, not a refusal.
    expected = {"GET /vat/prepare": 409}
    for route, (path, params) in calls.items():
        response = client.get(path, params=params, headers=headers)
        assert response.status_code == expected.get(route, 200), (route, response.text)
    # The two fields a reader joins on are there.
    entries = client.get("/journal/entries", params={"bank_tx_id": ids["tx_id"]}, headers=headers)
    assert [e["bank_transaction_id"] for e in entries.json()] == [ids["tx_id"]]
    document = client.get(f"/documents/{doc}", headers=headers).json()
    assert document["file_key"] == doc
    assert document["entity_id"] == ids["entity_id"]
    assert client.get(f"/documents/{doc}/file", headers=headers).content == LECTEUR_FILE
    assert client.get("/files/hashes", headers=headers).json() == [doc]
    linked = client.get(f"/journal/entries/{ids['entry_id']}/linked-documents", headers=headers)
    assert [d["document_id"] for d in linked.json()] == [doc]
    filed = client.get("/vat/reconcile", params={"year": 2025, "period": 1}, headers=headers)
    assert filed.json()["filed"] is not None


def test_a_lecteur_cannot_send_the_vat_reads_into_an_unbounded_quarter_loop(
    client, fake, monkeypatch
):
    """An out-of-range year answers 400 before either quarter loop runs."""
    import komptine.vat
    import komptine.vat_filing
    from komptine.vat_filing import enable_vat_filing

    def reached(*_args, **_kwargs):
        raise AssertionError("a quarter loop ran over an unchecked period")

    conn = fake()
    try:
        # No end: the prepared quarters run from the start to whatever year is asked.
        enable_vat_filing(conn, start="2026-Q3", basis="synthetic company", username="tester")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(komptine.vat, "_iter_quarters", reached)
    monkeypatch.setattr(komptine.vat_filing, "_covered_quarters", reached)
    headers = _lecteur_token(fake)
    for path, params in (
        ("/vat/return", {"year": 999999, "period": 1}),
        ("/vat/reconcile", {"year": 999999, "period": 1}),
        ("/vat/prepare", {"year": 999999, "quarter": 1}),
        ("/vat/reconcile-summary", {"year_to": 999999}),
        ("/vat/reconcile-summary", {"year_from": 999999}),
        ("/vat/return", {"year": 2026, "period": 9}),
        ("/vat/return", {"year": 2026, "period": 1, "period_type": "decade"}),
    ):
        response = client.get(path, params=params, headers=headers)
        assert response.status_code == 400, (path, params, response.text)


def test_vat_line_replacement_has_no_headline_query_switch(app):
    operation = app.openapi()["paths"]["/documents/{doc_id}/vat-lines"]["put"]
    assert not any(p["in"] == "query" for p in operation.get("parameters", []))


def test_retired_headline_query_still_recalculates_amounts(client, fake):
    _seed_document(fake)
    response = client.put(
        f"/documents/{DOC}/vat-lines?update_headline=false",
        json={"vat_lines": NEW_LINES},
        auth=("boss", "pw"),
    )
    assert response.status_code == 200, response.text
    _lines, amounts, audit = _vat_state(fake)
    assert amounts == ("5000.00", "1050.00", "6050.00")
    assert [(user, action) for user, action, _changes in audit] == [("boss", "replace_vat_lines")]
