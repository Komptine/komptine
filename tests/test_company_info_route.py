"""The company's identity has one writer, whatever the path.

``PUT /company-info/{key}`` did a raw ``INSERT OR REPLACE`` of any key: no modulo-97
check, no audit row, and no lock on the numbers once something was filed under them.
``komptine db set-company`` wrote the name the same way. Both now go through
``company.set_company``; the route audits any other key it stores.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from komptine.company import set_company
from tests.dbtemplate import apply_schema
from tests.synthetic import fake_vat, valid_vat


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
    vat = valid_vat(7)
    set_company(
        seed,
        {
            "name": "Exemple SRL",
            "vat_number": vat,
            "enterprise_number": vat[2:],
            "legal_form": "app",
        },
        username="setup",
    )
    seed.commit()
    seed.close()
    for target in (
        "komptine.db.get_connection",
        "komptine.api.get_connection",
        "komptine.cli.get_connection",
    ):
        monkeypatch.setattr(target, _connect)
    return _connect


@pytest.fixture
def client(connect, monkeypatch):
    from komptine.api import create_app

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    with TestClient(create_app()) as c:
        yield c


def _value(connect, key: str):
    conn = connect()
    try:
        row = conn.execute("SELECT value FROM company_info WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None
    finally:
        conn.close()


def _audit(connect, key: str) -> list[dict]:
    conn = connect()
    try:
        return [
            {"username": r["username"], "changes": json.loads(r["changes"])}
            for r in conn.execute(
                "SELECT username, changes FROM audit_log "
                "WHERE entity_type = 'company_info' AND entity_id = ? ORDER BY id",
                (key,),
            )
        ]
    finally:
        conn.close()


def test_a_number_alone_cannot_be_replaced(client, connect):
    """The VAT and enterprise numbers are checked together: one alone names another company."""
    before = _value(connect, "enterprise_number")
    response = client.put("/company-info/enterprise_number", json={"value": valid_vat(8)[2:]})
    assert response.status_code == 400, response.text
    assert _value(connect, "enterprise_number") == before


def test_a_filed_companys_model_cannot_change(client, connect):
    conn = connect()
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2025, '2026-07-01T00:00:00', 'marie')"
    )
    conn.commit()
    conn.close()

    response = client.put("/company-info/legal_form", json={"value": "kap"})

    assert response.status_code == 400, response.text
    assert "cannot change" in response.json()["detail"]
    assert _value(connect, "legal_form") == "app"


def test_a_vat_number_with_wrong_check_digits_is_refused(client, connect):
    before = _value(connect, "vat_number")
    response = client.put("/company-info/vat_number", json={"value": fake_vat(5)})
    assert response.status_code == 400, response.text
    assert _value(connect, "vat_number") == before


def test_a_rename_is_recorded_and_audited(client, connect):
    response = client.put("/company-info/name", json={"value": "Exemple Renommée SRL"})
    assert response.status_code == 200, response.text
    assert response.json() == {"key": "name", "value": "Exemple Renommée SRL"}
    assert _value(connect, "name") == "Exemple Renommée SRL"


def test_another_key_is_stored_and_audited_with_its_previous_value(client, connect):
    first = client.put("/company-info/pnl_year_groups", json={"value": "[[2020, 2021]]"})
    second = client.put("/company-info/pnl_year_groups", json={"value": "[[2021, 2022]]"})
    assert (first.status_code, second.status_code) == (200, 200)
    assert _value(connect, "pnl_year_groups") == "[[2021, 2022]]"
    assert [a["changes"]["value"] for a in _audit(connect, "pnl_year_groups")] == [
        {"old": None, "new": "[[2020, 2021]]"},
        {"old": "[[2020, 2021]]", "new": "[[2021, 2022]]"},
    ]
    assert {a["username"] for a in _audit(connect, "pnl_year_groups")} == {"system"}


def test_the_start_date_goes_through_its_writer(client, connect):
    """Its writer needs a basis and audits it; the route no longer stores it as given."""
    bare = client.put("/company-info/constitution_date", json={"value": "2025-08-19"})
    assert bare.status_code == 400, bare.text
    assert "basis" in bare.json()["detail"]
    assert _value(connect, "constitution_date") is None

    done = client.put(
        "/company-info/constitution_date", json={"value": "2025-08-19", "basis": "KBO extract"}
    )
    assert done.status_code == 200, done.text
    assert _value(connect, "constitution_date") == "2025-08-19"
    (audit,) = _audit(connect, "constitution_date")
    assert audit["changes"]["basis"] == {"old": None, "new": "KBO extract"}

    bad = client.put("/company-info/constitution_date", json={"value": "19/08/2025", "basis": "x"})
    assert bad.status_code == 400, bad.text


def test_the_start_date_is_refused_over_a_whole_first_annuity(client, connect):
    """A sole proprietor's asset of the starting year keeps its pro rata share (#51)."""
    from decimal import Decimal

    from komptine.fixed_assets import add_asset

    conn = connect()
    set_company(conn, {"legal_form": "pp"}, username="setup")
    for code, label, kind in (
        ("240", "Mobilier", "asset"),
        ("2409", "Amortissements", "asset"),
        ("6302", "Dotations", "expense"),
    ):
        conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
            (code, label, kind),
        )
    add_asset(
        conn,
        label="Laptop",
        asset_account="240",
        depreciation_account="6302",
        accumulated_account="2409",
        acquisition_date="2025-09-01",
        acquisition_cost=Decimal("1200.00"),
        useful_life_years=3,
        full_first_year=True,
    )
    conn.commit()
    conn.close()

    answer = client.put(
        "/company-info/constitution_date", json={"value": "2025-08-19", "basis": "KBO extract"}
    )
    assert answer.status_code == 400, answer.text
    assert "61/88" in answer.json()["detail"]
    assert _value(connect, "constitution_date") is None


@pytest.mark.parametrize("key", ["vat_filing", "vat_filing_start", "vat_filing_end"])
def test_the_vat_filing_is_written_by_its_own_routes(client, connect, key):
    answer = client.put(f"/company-info/{key}", json={"value": "2026-Q1"})
    assert answer.status_code == 400, answer.text
    assert "/vat/filing-mode" in answer.json()["detail"]
    assert _value(connect, key) is None


def test_db_set_company_needs_who_and_goes_through_the_writer(connect):
    from komptine.cli import main

    refused = CliRunner().invoke(main, ["db", "set-company", "Exemple Bis SRL"])
    assert refused.exit_code != 0
    assert "username" in refused.output
    assert _value(connect, "name") == "Exemple SRL"

    done = CliRunner().invoke(main, ["db", "set-company", "Exemple Bis SRL", "--username", "marie"])
    assert done.exit_code == 0, done.output
    assert _value(connect, "name") == "Exemple Bis SRL"


def _store_as_given(connect, key: str, value: str) -> None:
    """What the route did before it went through the key's writer: stored as given."""
    conn = connect()
    conn.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES (?, ?)", (key, value))
    conn.commit()
    conn.close()


def test_a_start_date_stored_as_given_is_corrected_through_the_route(client, connect):
    """« 19/08/2025 », stored before the route used the writer: the loader refuses it, and
    the writer read it first, so nothing could correct it. It now reads the value as it is
    written for its audit, and checks the replacement on its own."""
    from komptine.biztax import load_constitution_date

    _store_as_given(connect, "constitution_date", "19/08/2025")
    conn = connect()
    with pytest.raises(ValueError, match="not an ISO date"):
        load_constitution_date(conn)
    conn.close()

    done = client.put(
        "/company-info/constitution_date", json={"value": "2025-08-19", "basis": "KBO extract"}
    )
    assert done.status_code == 200, done.text
    conn = connect()
    assert load_constitution_date(conn) == "2025-08-19"
    conn.close()
    (audit,) = _audit(connect, "constitution_date")
    assert audit["changes"]["value"] == {"old": "19/08/2025", "new": "2025-08-19"}


def test_a_bound_stored_as_given_is_replaced_by_its_writer_or_the_exact_date(client, connect):
    """« 2024 » is no date: it bounds nothing, and either writer replaces it."""
    _store_as_given(connect, "constituted_before", "2024")
    done = client.put(
        "/company-info/constituted_before", json={"value": "2024-01-01", "basis": "KBO extract"}
    )
    assert done.status_code == 200, done.text
    assert _value(connect, "constituted_before") == "2024-01-01"

    _store_as_given(connect, "constituted_before", "2024")
    done = client.put(
        "/company-info/constitution_date", json={"value": "2025-08-19", "basis": "the deed"}
    )
    assert done.status_code == 200, done.text
    assert _value(connect, "constituted_before") is None
    assert _value(connect, "constitution_date") == "2025-08-19"


def test_a_start_date_is_written_one_way_and_carries_one_answer(connect):
    """« 20240101 » read as a date on Python 3.11 and was compared as text with a bound; a
    bound beside an exact date gave the company two answers, and left one that did not
    read in place."""
    from komptine.biztax import (
        load_constituted_before,
        load_constitution_date,
        save_constituted_before,
        save_constitution_date,
    )

    conn = connect()
    with pytest.raises(ValueError, match="written like 2025-08-19"):
        save_constitution_date(conn, "20240101", basis="KBO extract", username="t")
    save_constitution_date(conn, " 2024-01-01 ", basis="KBO extract", username="t")
    assert load_constitution_date(conn) == "2024-01-01"
    with pytest.raises(ValueError, match="exact constitution date 2024-01-01 is recorded"):
        save_constituted_before(conn, "2025-01-01", basis="KBO extract", username="t")

    conn.execute("UPDATE company_info SET value = '19/08/2025' WHERE key = 'constitution_date'")
    save_constituted_before(conn, "2024-01-01", basis="KBO extract", username="t")
    assert load_constitution_date(conn) is None
    assert load_constituted_before(conn) == "2024-01-01"
    conn.close()
