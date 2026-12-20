"""The BNB writes go through the audited, filed-year-aware writers.

The export page's generic save wrote ``bnb_filing_data`` with no username and no
audit, for any key: a posted ``prior_override`` was stored unchecked and broke the
page. ``komptine bnb prepare`` seeded the identity through the generic writer, so it
could change what a later BNB-filed year inherits. Rows are read back from a
fresh connection.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from komptine import bnb
from komptine.exceptions import KomptineError, ValidationError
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


def _sections(connect) -> dict[str, dict]:
    conn = connect()
    try:
        return {
            r["section_key"]: json.loads(r["data"])
            for r in conn.execute("SELECT section_key, data FROM bnb_filing_data WHERE year = 2025")
        }
    finally:
        conn.close()


def _audit(connect) -> list[tuple[str, str, str]]:
    conn = connect()
    try:
        return [
            (r["username"], r["action"], r["entity_id"])
            for r in conn.execute(
                "SELECT username, action, entity_id FROM audit_log "
                "WHERE entity_type = 'bnb_filing_data' ORDER BY id"
            )
        ]
    finally:
        conn.close()


def _post(client, section: str, data: dict):
    return client.post(
        f"/dashboard/export/filing/{section}",
        data={"year": "2025", "schema": "micro", **data},
        follow_redirects=False,
    )


# --- the export page's generic save -----------------------------------------------------


def test_a_section_saved_on_the_export_page_is_audited(client, connect):
    response = _post(client, "csa", {"sans_objet": "on"})
    assert response.status_code == 303, response.text
    assert _sections(connect) == {"csa": {"sans_objet": True}}
    assert _audit(connect) == [("system", "create", "2025/csa")]


@pytest.mark.parametrize("section", ["prior_override", "debt_maturity", "anything"])
def test_the_page_records_only_what_a_filer_types(client, connect, section):
    response = _post(client, section, {"assets": "{}"})
    assert response.status_code == 400
    assert _sections(connect) == {}
    assert _audit(connect) == []


def test_an_annex_text_goes_through_its_writer(client, connect):
    assert _post(client, "valuation", {"text": "  "}).status_code == 400
    assert _sections(connect) == {}
    response = _post(client, "valuation", {"text": "Valeur d'acquisition."})
    assert response.status_code == 303, response.text
    assert _sections(connect) == {"valuation": {"text": "Valeur d'acquisition."}}
    assert _audit(connect) == [("system", "create", "2025/valuation")]


# --- komptine bnb prepare: the identity seed ---------------------------------------------


def _director(last_name: str, end: str | None = None) -> dict:
    director = {"first_name": "Jean", "last_name": last_name, "function": "zaakvoerder"}
    if end:
        director["end"] = end
    return director


def test_the_seed_never_changes_what_a_filed_year_inherits(connect):
    """2023 lists two directors, one whose mandate ended with 2023; 2025 is BNB-filed
    and inherits both. Seeding 2024 would copy the one still in office, and 2025
    would show one: the seed is refused and writes nothing."""
    from komptine.bnb_identity import seed_identification_from_prior

    conn = connect()
    bnb.save_filing_data(
        conn, 2023, "2.1", {"directors": [_director("Alpha", end="2023-12-31"), _director("Beta")]}
    )
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2025, '2026-06-30T00:00:00', 'marie')"
    )
    conn.commit()
    with pytest.raises(ValidationError, match="2025 is BNB-filed and inherits the directors"):
        seed_identification_from_prior(conn, 2024, username="jean")
    assert bnb.load_filing_data(conn, 2024, "2.1") is None
    assert len(bnb.load_directors(conn, 2025)["directors"]) == 2
    conn.close()


def test_the_seed_is_audited(connect):
    from komptine.bnb_identity import seed_identification_from_prior

    conn = connect()
    bnb.save_filing_data(conn, 2024, "2.1", {"directors": [_director("Beta")]})
    seeded = seed_identification_from_prior(conn, 2025, username="jean")
    conn.commit()
    conn.close()
    assert seeded == {"identification": "none", "directors": "copied"}
    assert _audit(connect) == [("jean", "create", "2025/2.1")]


# --- the filed-year lock of the generic delete ----------------------------------------------


def test_a_filed_year_keeps_its_sections(connect):
    conn = connect()
    bnb.save_filing_data(conn, 2025, "csa", {"sans_objet": True})
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2025, '2026-06-30T00:00:00', 'marie')"
    )
    conn.commit()
    with pytest.raises(KomptineError, match="BNB annual accounts are filed"):
        bnb.delete_filing_data(conn, 2025, "csa")
    assert bnb.load_filing_data(conn, 2025, "csa") == {"sans_objet": True}
    conn.close()
