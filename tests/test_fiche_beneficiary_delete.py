"""A 281.50 beneficiary's identity can be erased, except where a filed year rests on it.

The identity holds a person's name, address and national number.
Deleting it is audited with who and why, never with the values deleted.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from komptine.exceptions import KomptineError, ValidationError
from komptine.fiches import delete_beneficiary, mark_fiches_filed


def _beneficiary(conn, entity_id: int = 7) -> None:
    conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (?, 'Jean Exemple', 'supplier')",
        (entity_id,),
    )
    conn.execute(
        "INSERT INTO fiche_beneficiaries (entity_id, is_individual, first_name, last_name, "
        "address, city, postcode, fiscal_id) "
        "VALUES (?, 1, 'Jean', 'Exemple', 'Rue de l''Exemple 1', 'Bruxelles', '1000', ?)",
        (entity_id, "SYNTHETIC-ID-0001"),
    )
    conn.commit()


def _slips_naming(entity_id: int):
    def compute(_conn, _year, **_kw):
        return SimpleNamespace(fiches=[SimpleNamespace(entity_ids=[entity_id])], dispensed=[])

    return compute


def test_the_identity_is_deleted_and_the_audit_keeps_no_value(db_conn):
    _beneficiary(db_conn)
    delete_beneficiary(db_conn, 7, username="admin", reason="entered for the wrong person")
    db_conn.commit()

    assert db_conn.execute("SELECT COUNT(*) FROM fiche_beneficiaries").fetchone()[0] == 0
    audit = db_conn.execute(
        "SELECT username, action, entity_type, entity_id, changes FROM audit_log"
        " WHERE entity_type = 'fiche_beneficiary'"
    ).fetchone()
    assert (audit["username"], audit["action"], str(audit["entity_id"])) == ("admin", "delete", "7")
    changes = json.loads(audit["changes"])
    assert changes["reason"]["new"] == "entered for the wrong person"
    assert "fiscal_id" in changes["identity"]["old"]
    for value in ("SYNTHETIC-ID-0001", "Exemple", "Bruxelles"):
        assert value not in audit["changes"]


def test_a_filed_year_that_names_the_beneficiary_keeps_it(db_conn, monkeypatch):
    _beneficiary(db_conn)
    mark_fiches_filed(db_conn, 2024, reference="synthetic")
    monkeypatch.setattr("komptine.fiches.compute_fiches", _slips_naming(7))

    with pytest.raises(KomptineError, match="2024, marked filed"):
        delete_beneficiary(db_conn, 7, username="admin", reason="erase")
    assert db_conn.execute("SELECT COUNT(*) FROM fiche_beneficiaries").fetchone()[0] == 1


def test_a_filed_year_without_the_beneficiary_does_not_hold_it(db_conn, monkeypatch):
    _beneficiary(db_conn)
    mark_fiches_filed(db_conn, 2024, reference="synthetic")
    monkeypatch.setattr("komptine.fiches.compute_fiches", _slips_naming(99))

    delete_beneficiary(db_conn, 7, username="admin", reason="erase")
    assert db_conn.execute("SELECT COUNT(*) FROM fiche_beneficiaries").fetchone()[0] == 0


@pytest.mark.parametrize(("username", "reason"), [("", "erase"), ("admin", " ")])
def test_who_and_why_are_required(db_conn, username, reason):
    _beneficiary(db_conn)
    with pytest.raises(ValidationError):
        delete_beneficiary(db_conn, 7, username=username, reason=reason)


def test_an_entity_without_an_identity_is_refused(db_conn):
    with pytest.raises(ValidationError, match="no 281.50 beneficiary identity"):
        delete_beneficiary(db_conn, 7, username="admin", reason="erase")


def test_the_cli_deletes_and_says_so(db_conn, monkeypatch):
    from komptine.cli import main

    _beneficiary(db_conn)
    monkeypatch.setattr("komptine.cli._get_conn", lambda _ctx: _KeepOpen(db_conn))
    result = CliRunner().invoke(
        main,
        ["fiches", "delete-beneficiary", "7", "--reason", "erase", "--username", "admin"],
    )
    assert result.exit_code == 0, result.output
    assert "deleted" in result.output
    assert db_conn.execute("SELECT COUNT(*) FROM fiche_beneficiaries").fetchone()[0] == 0


class _KeepOpen:
    """The test's connection, which the command may commit but must not close."""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def close(self):
        pass
