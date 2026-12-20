"""The journal writers and the asset's tax positions leave readable audit rows.

A create audits, a delete keeps its reason, ``deleted_by`` and audit row;
``DELETE /journal/entries/{id}`` refuses a blank reason, the ``PUT`` audit records a
line's description, currency and original amount, and ``PATCH /fixed-assets``
changes the Cadre VI category and the attestation only with a reason, and audits it.
Every row here is read back from a fresh connection.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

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
    for code, label, kind in (
        ("2400", "Mobilier", "asset"),
        ("2409", "Amortissements mobilier", "asset"),
        ("5500", "Banque", "asset"),
        ("6110", "Entretien", "expense"),
        ("6302", "Dotations aux amortissements", "expense"),
    ):
        seed.execute(
            "INSERT INTO accounts (code, label, account_type) VALUES (?, ?, ?)", (code, label, kind)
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


ENTRY = {
    "date": "2025-04-02",
    "journal_code": "OD",
    "description": "Facture Gamma BV",
    "lines": [
        {
            "account_code": "6110",
            "debit": "92.00",
            "credit": "0",
            "description": "Entretien",
            "original_currency": "USD",
            "original_amount": "100.00",
        },
        {"account_code": "5500", "debit": "0", "credit": "92.00"},
    ],
}


def _create_entry(client) -> int:
    response = client.post("/journal/entries", json=ENTRY)
    assert response.status_code == 201, response.text
    return response.json()["entry_id"]


# --- the journal writers -------------------------------------------------------------


def test_creating_an_entry_audits_every_field_of_its_lines(client, connect):
    entry_id = _create_entry(client)
    [row] = _audit(connect, "journal_entry")
    assert (row["action"], row["entity_id"]) == ("create", str(entry_id))
    first = row["changes"]["lines"]["new"][0]
    assert (first["description"], first["original_currency"], first["original_amount"]) == (
        "Entretien",
        "USD",
        "100.00",
    )


def test_an_update_of_a_lines_description_or_currency_is_audited(client, connect):
    """The PUT diff compared accounts and amounts only: a changed currency or
    original amount left no audit row."""
    entry_id = _create_entry(client)
    changed = json.loads(json.dumps(ENTRY))
    changed["lines"][0]["original_amount"] = "101.00"
    changed["lines"][0]["description"] = "Entretien (corrigé)"
    response = client.put(f"/journal/entries/{entry_id}", json=changed)
    assert response.status_code == 200, response.text
    create, update = _audit(connect, "journal_entry")
    assert update["action"] == "update"
    old, new = update["changes"]["lines"]["old"][0], update["changes"]["lines"]["new"][0]
    assert (old["original_amount"], new["original_amount"]) == ("100.00", "101.00")
    assert new["description"] == "Entretien (corrigé)"


def test_a_deletion_needs_a_reason_and_keeps_who_and_why(client, connect):
    entry_id = _create_entry(client)
    blank = client.request("DELETE", f"/journal/entries/{entry_id}", json={"reason": " "})
    assert blank.status_code == 400
    response = client.request(
        "DELETE", f"/journal/entries/{entry_id}", json={"reason": "booked twice"}
    )
    assert response.status_code == 200, response.text

    conn = connect()
    deletion = dict(
        conn.execute("SELECT reason, deleted_by, lines_json FROM entry_deletions").fetchone()
    )
    conn.close()
    assert (deletion["reason"], deletion["deleted_by"]) == ("booked twice", "system")
    assert json.loads(deletion["lines_json"])[0]["original_currency"] == "USD"
    delete = _audit(connect, "journal_entry")[-1]
    assert delete["action"] == "delete"
    assert delete["changes"]["reason"]["new"] == "booked twice"
    assert delete["changes"]["lines"]["old"][0]["description"] == "Entretien"


def test_the_writer_refuses_a_blank_reason_whoever_calls_it(connect):
    from komptine.exceptions import ValidationError
    from komptine.journal import JournalEntryLine, create_journal_entry, delete_journal_entry

    conn = connect()
    entry_id = create_journal_entry(
        conn,
        "2025-04-02",
        "OD",
        "x",
        [
            JournalEntryLine("6110", Decimal("1"), Decimal("0")),
            JournalEntryLine("5500", Decimal("0"), Decimal("1")),
        ],
    )
    with pytest.raises(ValidationError, match="reason"):
        delete_journal_entry(conn, entry_id, "  ")
    assert conn.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0] == 1
    conn.close()


def test_the_cli_deletion_records_who_deleted_it(client, connect):
    from komptine.cli import main

    entry_id = _create_entry(client)
    runner = CliRunner()
    missing = runner.invoke(main, ["journal", "delete", str(entry_id), "--reason", "twice"])
    assert missing.exit_code != 0
    assert "--username" in missing.output
    done = runner.invoke(
        main, ["journal", "delete", str(entry_id), "--reason", "twice", "--username", "jean"]
    )
    assert done.exit_code == 0, done.output
    conn = connect()
    deleted_by = conn.execute("SELECT deleted_by FROM entry_deletions").fetchone()[0]
    conn.close()
    assert deleted_by == "jean"
    assert [(r["action"], r["username"]) for r in _audit(connect, "journal_entry")] == [
        ("create", "system"),
        ("delete", "jean"),
    ]


# --- PATCH /fixed-assets: the tax positions --------------------------------------------


def _asset(connect) -> int:
    from komptine.fixed_assets import add_asset

    conn = connect()
    asset_id = add_asset(conn, "Machine A", "2400", "6302", "2409", "2025-02-01", "5000", 5)
    conn.commit()
    conn.close()
    return asset_id


def _asset_row(connect, asset_id: int) -> tuple:
    conn = connect()
    row = conn.execute(
        "SELECT deduction_category, deduction_attestation, label FROM fixed_assets WHERE id = ?",
        (asset_id,),
    ).fetchone()
    conn.close()
    return tuple(row)


def test_a_tax_position_needs_a_reason(client, connect):
    asset_id = _asset(connect)
    for body in (
        {"deduction_category": "energy"},
        {"deduction_attestation": "REG-1", "reason": ""},
        {"deduction_category": "none", "label": "Pompe", "reason": "  "},
    ):
        response = client.patch(f"/fixed-assets/{asset_id}", json=body)
        assert response.status_code == 400, body
    assert _asset_row(connect, asset_id) == (None, None, "Machine A")
    assert _audit(connect, "fixed_asset") == []


def test_both_tax_positions_are_audited_with_their_reason(client, connect):
    asset_id = _asset(connect)
    response = client.patch(
        f"/fixed-assets/{asset_id}",
        json={
            "deduction_category": "energy",
            "deduction_attestation": "REG-2025-14",
            "label": "Machine",
            "reason": "attestation reçue",
        },
    )
    assert response.status_code == 200, response.text
    assert _asset_row(connect, asset_id) == ("energy", "REG-2025-14", "Machine")
    category, attestation = _audit(connect, "fixed_asset")
    assert category["changes"]["deduction_category"] == {"old": None, "new": "energy"}
    assert attestation["changes"]["deduction_attestation"] == {"old": None, "new": "REG-2025-14"}
    assert attestation["changes"]["reason"]["new"] == "attestation reçue"


def test_other_fields_still_need_no_reason(client, connect):
    asset_id = _asset(connect)
    response = client.patch(f"/fixed-assets/{asset_id}", json={"label": "Pompe"})
    assert response.status_code == 200, response.text
    assert _asset_row(connect, asset_id)[2] == "Pompe"
    unknown = client.patch(f"/fixed-assets/{asset_id}", json={"label": "P", "reason": "x"})
    assert unknown.status_code == 400


def test_a_refused_request_writes_nothing(client, connect):
    """A valid category beside an attestation that is no text: the whole request is refused."""
    asset_id = _asset(connect)
    response = client.patch(
        f"/fixed-assets/{asset_id}",
        json={
            "deduction_category": "energy",
            "deduction_attestation": {"invalid": "object"},
            "reason": "test synthétique",
        },
    )
    assert response.status_code == 400, response.text
    assert _asset_row(connect, asset_id) == (None, None, "Machine A")
    assert _audit(connect, "fixed_asset") == []


def test_a_writer_refusing_last_takes_back_what_came_before(client, connect, monkeypatch):
    """The label and the category written first are not kept when the attestation fails."""
    from komptine.exceptions import ValidationError

    asset_id = _asset(connect)

    def _refuse(*_args, **_kwargs):
        raise ValidationError("attestation refused")

    monkeypatch.setattr("komptine.fixed_assets.set_deduction_attestation", _refuse)
    response = client.patch(
        f"/fixed-assets/{asset_id}",
        json={
            "label": "Machine B",
            "deduction_category": "energy",
            "deduction_attestation": "REG-2025-14",
            "reason": "attestation reçue",
        },
    )
    assert response.status_code == 400, response.text
    assert _asset_row(connect, asset_id) == (None, None, "Machine A")
    assert _audit(connect, "fixed_asset") == []
