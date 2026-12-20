"""PATCH /vehicles/{id}: an explicit null is a value where the column takes NULL.

The fuel and CO2 rule reads the vehicle as it will stand. A diesel car
corrected to electric must lose its CO2 in the same request, so the route keeps an
explicit ``co2_gkm: null`` instead of dropping it like an absent field.
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from komptine.api import create_app
from tests.dbtemplate import apply_schema


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "vehicles.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    seed.close()
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    monkeypatch.setattr("komptine.db.get_connection", _connect)
    monkeypatch.setattr("komptine.api.get_connection", _connect)
    with TestClient(create_app()) as c:
        c.connect = _connect
        yield c


def _diesel(client) -> str:
    response = client.post(
        "/vehicles",
        json={
            "description": "Utilitaire Exemple",
            "fuel_type": "diesel",
            "co2_gkm": 190,
            "acquisition_date": "2025-02-01",
            "license_plate": "1-ABC-123",
        },
    )
    assert response.status_code in (200, 201), response.text
    return response.json()["id"]


def _stored(client, vehicle_id: str) -> dict:
    conn = client.connect()
    row = conn.execute("SELECT * FROM vehicles WHERE id = ?", (vehicle_id,)).fetchone()
    conn.close()
    return dict(row)


def test_a_diesel_car_is_corrected_to_electric_in_one_request(client):
    vehicle_id = _diesel(client)
    response = client.patch(
        f"/vehicles/{vehicle_id}", json={"fuel_type": "electric", "co2_gkm": None}
    )
    assert response.status_code == 200, response.text
    stored = _stored(client, vehicle_id)
    assert (stored["fuel_type"], stored["co2_gkm"]) == ("electric", None)


def test_an_incomplete_change_is_still_refused(client):
    vehicle_id = _diesel(client)
    for change in ({"co2_gkm": None}, {"fuel_type": "electric"}):
        assert client.patch(f"/vehicles/{vehicle_id}", json=change).status_code == 400, change
    stored = _stored(client, vehicle_id)
    assert (stored["fuel_type"], stored["co2_gkm"]) == ("diesel", 190)


def test_a_null_elsewhere_still_means_unchanged(client):
    """A null description or acquisition date leaves the field as it was; a plate may go."""
    vehicle_id = _diesel(client)
    response = client.patch(
        f"/vehicles/{vehicle_id}",
        json={"description": None, "acquisition_date": None, "license_plate": None},
    )
    assert response.status_code == 200, response.text
    stored = _stored(client, vehicle_id)
    assert stored["description"] == "Utilitaire Exemple"
    assert stored["acquisition_date"] == "2025-02-01"
    assert stored["license_plate"] is None
