"""Who decided is read back, not just written.

The vehicle register's dashboard posts logged nothing, while the API routes
doing the same writes did. Several decision writers audited, but no test read
the row, so dropping it still passed: the API's ``liberalites`` and
``car_benefit`` branches never ran, the blank-username guards of
``set_company``, ``bnb_identity`` and ``clear_annex_text`` never ran, and
``close_year``'s ``closed_by`` was never asserted. Rows are read back from a
fresh connection.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from komptine.exceptions import ValidationError
from tests.dbtemplate import apply_schema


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
    seed.execute(
        "INSERT INTO accounts (code, label, account_type) "
        "VALUES ('6140', 'Frais de voiture', 'expense')"
    )
    seed.commit()
    seed.close()
    for target in (
        "komptine.db.get_connection",
        "komptine.api.get_connection",
        "komptine.dashboard.get_connection",
    ):
        monkeypatch.setattr(target, _connect, raising=False)
    return _connect


@pytest.fixture
def client(connect, monkeypatch):
    from komptine.api import create_app

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    with TestClient(create_app()) as c:
        yield c


def _audit(connect, entity_type: str) -> list[dict]:
    conn = connect()
    try:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT username, action, entity_id, changes FROM audit_log "
                "WHERE entity_type = ? ORDER BY id",
                (entity_type,),
            )
        ]
    finally:
        conn.close()
    for r in rows:
        r["changes"] = json.loads(r["changes"]) if r["changes"] else None
    return rows


# --- the vehicle register's dashboard posts ------------------------------------------------


def test_the_dashboard_vehicle_register_is_audited_like_the_api(client, connect):
    added = client.post(
        "/dashboard/vehicles/add",
        data={
            "description": "Utilitaire",
            "fuel_type": "diesel",
            "acquisition_date": "2024-02-01",
            "co2_gkm": "150",
        },
        follow_redirects=False,
    )
    assert added.status_code == 303, added.text
    [created] = _audit(connect, "vehicle")
    vehicle_id = created["entity_id"]
    assert created["action"] == "create"
    assert created["changes"]["vehicle"]["new"]["co2_gkm"] == 150

    for path in ("add-account", "remove-account"):
        response = client.post(
            f"/dashboard/vehicles/{vehicle_id}/{path}",
            data={"account_code": "6140"},
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text
    assert [(r["action"], r["entity_id"]) for r in _audit(connect, "vehicle_expense_mapping")] == [
        ("create", f"{vehicle_id}/6140"),
        ("delete", f"{vehicle_id}/6140"),
    ]

    deleted = client.post(f"/dashboard/vehicles/{vehicle_id}/delete", follow_redirects=False)
    assert deleted.status_code == 303, deleted.text
    assert [r["action"] for r in _audit(connect, "vehicle")] == ["create", "delete"]
    assert _audit(connect, "vehicle")[1]["changes"]["vehicle"]["old"]["description"] == (
        "Utilitaire"
    )


# --- the API's BizTax decision branches --------------------------------------------------


def test_the_liberalites_decision_is_audited(client, connect):
    response = client.put(
        "/biztax/filing-data/liberalites?year=2025",
        json={"amount": "1500.00", "basis": "reçu fiscal de l'ASBL Delta"},
    )
    assert response.status_code == 200, response.text
    [row] = _audit(connect, "biztax_filing")
    assert (row["action"], row["entity_id"], row["username"]) == (
        "update",
        "2025:liberalites",
        "system",
    )
    assert row["changes"]["liberalites"] == {
        "old": None,
        "new": "1500.00 (reçu fiscal de l'ASBL Delta)",
    }


def test_the_car_benefit_decision_is_audited(client, connect):
    response = client.put(
        "/biztax/filing-data/car_benefit?year=2025",
        json={
            "atn_amount": "2400.00",
            "employer_pays_fuel": True,
            "basis": "fiches de paie 2025, ligne ATN",
        },
    )
    assert response.status_code == 200, response.text
    [row] = _audit(connect, "biztax_filing_data")
    assert (row["action"], row["entity_id"]) == ("create", "2025/car_benefit")
    assert row["changes"]["data"]["new"]["atn_amount"] == "2400.00"
    assert row["changes"]["data"]["new"]["basis"] == "fiches de paie 2025, ligne ATN"


def test_closing_a_year_records_who_closed_it(client, connect):
    response = client.post(
        "/fiscal-periods/close-year", json={"year": 2025, "force_warnings": True}
    )
    assert response.status_code == 200, response.text
    conn = connect()
    closed_by = conn.execute("SELECT closed_by FROM year_snapshots WHERE year = 2025").fetchone()
    conn.close()
    assert closed_by[0] == "system"


# --- the blank-username guards -----------------------------------------------------------


def test_identity_writers_refuse_an_anonymous_change(connect):
    from komptine.bnb_identity import clear_annex_text, set_annex_text
    from komptine.company import set_company

    conn = connect()
    with pytest.raises(ValidationError, match="username"):
        set_company(conn, {"name": "Alpha NV"}, username="  ")
    with pytest.raises(ValidationError, match="username"):
        set_annex_text(conn, 2025, "valuation", "Règles d'évaluation.", username="")
    set_annex_text(conn, 2025, "valuation", "Règles d'évaluation.", username="jean")
    with pytest.raises(ValidationError, match="username"):
        clear_annex_text(conn, 2025, "valuation", username=" ")
    conn.commit()
    conn.close()
    assert [r["username"] for r in _audit(connect, "bnb_filing_data")] == ["jean"]
    assert _audit(connect, "company_info") == []


# --- a vehicle deletion is one transaction -----------------------------------


def _car_with_two_assets(connect) -> str:
    from komptine.fixed_assets import add_asset
    from komptine.vehicles import add_expense_account, add_vehicle, set_asset_vehicle

    conn = connect()
    for code, label, kind in (
        ("2400", "Matériel roulant", "asset"),
        ("2409", "Amortissements matériel roulant", "asset"),
        ("6302", "Dotations aux amortissements", "expense"),
    ):
        conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
            (code, label, kind),
        )
    vehicle_id = add_vehicle(
        conn,
        description="Utilitaire Exemple",
        fuel_type="diesel",
        acquisition_date="2025-02-01",
        co2_gkm=190,
    )
    add_expense_account(conn, vehicle_id, "6140")
    for label in ("Carrosserie", "Aménagement"):
        asset = add_asset(conn, label, "2400", "6302", "2409", "2025-02-01", "5500", 5)
        set_asset_vehicle(conn, asset, vehicle_id, username="tester", reason="the asset is the car")
    conn.commit()
    conn.close()
    return vehicle_id


def _state(connect, vehicle_id: str) -> tuple:
    conn = connect()
    try:
        linked = conn.execute(
            "SELECT COUNT(*) FROM fixed_assets WHERE vehicle_id = ?", (vehicle_id,)
        ).fetchone()[0]
        mapped = conn.execute(
            "SELECT COUNT(*) FROM vehicle_expense_mapping WHERE vehicle_id = ?", (vehicle_id,)
        ).fetchone()[0]
        exists = conn.execute(
            "SELECT COUNT(*) FROM vehicles WHERE id = ?", (vehicle_id,)
        ).fetchone()[0]
    finally:
        conn.close()
    unlinks = [
        r for r in _audit(connect, "fixed_asset") if r["changes"]["vehicle_id"]["new"] is None
    ]
    return linked, mapped, exists, len(unlinks)


def _delete(connect, monkeypatch, vehicle_id: str):
    from komptine.api import create_app

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    with TestClient(create_app(), raise_server_exceptions=False) as c:
        return c.delete(f"/vehicles/{vehicle_id}")


def test_a_failure_after_the_first_unlink_leaves_every_link(connect, monkeypatch):
    import komptine.vehicles

    vehicle_id = _car_with_two_assets(connect)
    real = komptine.vehicles.set_asset_vehicle
    calls = []

    def _second_fails(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise RuntimeError("injected after the first unlink")
        return real(*args, **kwargs)

    monkeypatch.setattr(komptine.vehicles, "set_asset_vehicle", _second_fails)
    response = _delete(connect, monkeypatch, vehicle_id)
    assert response.status_code == 500
    assert _state(connect, vehicle_id) == (2, 1, 1, 0)


def test_a_failure_before_the_final_deletion_leaves_every_link(connect, monkeypatch):
    vehicle_id = _car_with_two_assets(connect)
    conn = connect()
    conn.execute(
        "CREATE TRIGGER refuse_vehicle_delete BEFORE DELETE ON vehicles "
        "BEGIN SELECT RAISE(ABORT, 'injected before the vehicle goes'); END"
    )
    conn.commit()
    conn.close()
    response = _delete(connect, monkeypatch, vehicle_id)
    assert response.status_code >= 400
    assert _state(connect, vehicle_id) == (2, 1, 1, 0)


def test_a_deletion_that_succeeds_still_unlinks_and_audits_everything(connect, monkeypatch):
    vehicle_id = _car_with_two_assets(connect)
    response = _delete(connect, monkeypatch, vehicle_id)
    assert response.status_code == 200, response.text
    assert _state(connect, vehicle_id) == (0, 0, 0, 2)
    assert [r["action"] for r in _audit(connect, "vehicle")] == ["delete"]
