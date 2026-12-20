"""Tests for entity export/import (cross-company transfer)."""

from __future__ import annotations

import pytest

from komptine.db import get_memory_connection, init_db
from komptine.entity_transfer import (
    EXPORT_VERSION,
    export_entities,
    import_entities,
)
from tests.synthetic import fake_iban, fake_vat

#: A supplier's VAT number (synthetic, tests/synthetic.py).
EPSILON_VAT = fake_vat(11)


def _fresh_db():
    """Create an in-memory DB with schema and a base account for rules."""
    conn = get_memory_connection()
    init_db(conn)
    conn.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES ('6190', 'Telecom', 'expense')"
    )
    conn.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES ('6110', 'Rent', 'expense')"
    )
    conn.commit()
    return conn


def _seed_entity(
    conn,
    eid,
    name,
    etype="supplier",
    aliases=None,
    vat_numbers=None,
    ibans=None,
    rule=None,
):
    """Insert an entity with related records directly."""
    conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (?, ?, ?)",
        (eid, name, etype),
    )
    for a in aliases or []:
        conn.execute(
            "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (?, ?, 'manual')",
            (eid, a),
        )
    for vn in vat_numbers or []:
        conn.execute(
            "INSERT INTO entity_vat_numbers (entity_id, vat_number, country_code) "
            "VALUES (?, ?, 'BE')",
            (eid, vn),
        )
    for iban in ibans or []:
        conn.execute(
            "INSERT INTO entity_ibans (entity_id, iban) VALUES (?, ?)",
            (eid, iban),
        )
    if rule:
        conn.execute(
            "INSERT INTO counterparty_rules (entity_id, default_account_code, description) "
            "VALUES (?, ?, ?)",
            (eid, rule["account"], rule.get("desc")),
        )
    conn.commit()


@pytest.fixture
def source_db():
    conn = _fresh_db()
    yield conn
    conn.close()


@pytest.fixture
def target_db():
    conn = _fresh_db()
    yield conn
    conn.close()


class TestExport:
    def test_export_all(self, source_db):
        _seed_entity(source_db, 10, "Epsilon", aliases=["EPSILON BV"], vat_numbers=[EPSILON_VAT])
        _seed_entity(source_db, 20, "Theta", aliases=["THETA SA"])

        data = export_entities(source_db)
        assert data["komptine_entity_export"] == EXPORT_VERSION
        assert len(data["entities"]) == 2
        assert data["entities"][0]["id"] == 10
        assert data["entities"][0]["aliases"] == [{"alias": "EPSILON BV", "source": "manual"}]
        assert data["entities"][0]["vat_numbers"] == [
            {"vat_number": EPSILON_VAT, "country_code": "BE"}
        ]

    def test_export_filtered(self, source_db):
        _seed_entity(source_db, 10, "Epsilon")
        _seed_entity(source_db, 20, "Theta")
        _seed_entity(source_db, 30, "Orange")

        data = export_entities(source_db, entity_ids=[10, 30])
        assert len(data["entities"]) == 2
        names = {e["name"] for e in data["entities"]}
        assert names == {"Epsilon", "Orange"}

    def test_export_includes_rules(self, source_db):
        _seed_entity(source_db, 10, "Epsilon", rule={"account": "6190", "desc": "Telecom"})

        data = export_entities(source_db)
        rules = data["entities"][0]["rules"]
        assert len(rules) == 1
        assert rules[0]["default_account_code"] == "6190"
        assert rules[0]["description"] == "Telecom"

    def test_export_includes_ibans(self, source_db):
        _seed_entity(source_db, 10, "Epsilon", ibans=["BE68539007547034"])

        data = export_entities(source_db)
        assert data["entities"][0]["ibans"] == ["BE68539007547034"]

    def test_export_empty(self, source_db):
        data = export_entities(source_db)
        assert data["entities"] == []


class TestImportBasic:
    def test_roundtrip(self, source_db, target_db):
        _seed_entity(
            source_db,
            10,
            "Epsilon",
            aliases=["EPSILON BV", "Epsilon NV"],
            vat_numbers=[EPSILON_VAT],
            ibans=["BE68539007547034"],
            rule={"account": "6190", "desc": "Telecom"},
        )
        data = export_entities(source_db)
        result = import_entities(target_db, data)

        assert result.entities_created == 1
        assert result.entities_matched == 0
        assert result.entities_remapped == 0
        assert result.aliases_added == 2
        assert result.vat_numbers_added == 1
        assert result.ibans_added == 1
        assert result.rules_added == 1
        assert result.id_map == {10: 10}

        row = target_db.execute("SELECT name FROM entities WHERE id = 10").fetchone()
        assert row["name"] == "Epsilon"

    def test_preserves_id(self, target_db):
        data = {
            "komptine_entity_export": EXPORT_VERSION,
            "entities": [
                {
                    "id": 42,
                    "name": "ACME",
                    "entity_type": "supplier",
                    "aliases": [],
                    "vat_numbers": [],
                    "ibans": [],
                    "rules": [],
                },
            ],
        }
        result = import_entities(target_db, data)
        assert result.entities_created == 1
        assert result.id_map[42] == 42

        row = target_db.execute("SELECT id, name FROM entities WHERE id = 42").fetchone()
        assert row["name"] == "ACME"

    def test_invalid_version(self, target_db):
        data = {"komptine_entity_export": "99.0", "entities": []}
        with pytest.raises(ValueError, match="Unsupported export version"):
            import_entities(target_db, data)

    def test_import_empty(self, target_db):
        data = {"komptine_entity_export": EXPORT_VERSION, "entities": []}
        result = import_entities(target_db, data)
        assert result.entities_created == 0


class TestImportIdConflict:
    def test_remaps_id_on_clash(self, target_db):
        """If target has a different entity at the same ID, remap."""
        _seed_entity(target_db, 10, "Existing Co")

        data = {
            "komptine_entity_export": EXPORT_VERSION,
            "entities": [
                {
                    "id": 10,
                    "name": "Different Co",
                    "entity_type": "supplier",
                    "aliases": [{"alias": "DIFF CO", "source": "manual"}],
                    "vat_numbers": [],
                    "ibans": [],
                    "rules": [],
                },
            ],
        }
        result = import_entities(target_db, data)

        assert result.entities_remapped == 1
        assert result.id_map[10] != 10
        new_id = result.id_map[10]

        row = target_db.execute("SELECT name FROM entities WHERE id = ?", (new_id,)).fetchone()
        assert row["name"] == "Different Co"

        alias = target_db.execute(
            "SELECT entity_id FROM entity_aliases WHERE alias = 'DIFF CO'"
        ).fetchone()
        assert alias["entity_id"] == new_id


class TestImportMatching:
    def test_match_by_vat(self, target_db):
        _seed_entity(target_db, 5, "Epsilon", vat_numbers=[EPSILON_VAT])

        data = {
            "komptine_entity_export": EXPORT_VERSION,
            "entities": [
                {
                    "id": 99,
                    "name": "Epsilon BV",
                    "entity_type": "supplier",
                    "aliases": [{"alias": "Epsilon NV", "source": "manual"}],
                    "vat_numbers": [{"vat_number": EPSILON_VAT, "country_code": "BE"}],
                    "ibans": [],
                    "rules": [],
                },
            ],
        }
        result = import_entities(target_db, data)

        assert result.entities_matched == 1
        assert result.entities_created == 0
        assert result.id_map[99] == 5
        assert result.aliases_added == 1
        assert result.vat_numbers_skipped == 1

    def test_match_by_iban(self, target_db):
        _seed_entity(target_db, 5, "Epsilon", ibans=["BE68539007547034"])

        data = {
            "komptine_entity_export": EXPORT_VERSION,
            "entities": [
                {
                    "id": 99,
                    "name": "Epsilon BV",
                    "entity_type": "supplier",
                    "aliases": [],
                    "vat_numbers": [],
                    "ibans": ["BE68539007547034"],
                    "rules": [],
                },
            ],
        }
        result = import_entities(target_db, data)

        assert result.entities_matched == 1
        assert result.id_map[99] == 5
        assert result.ibans_skipped == 1

    def test_match_by_alias(self, target_db):
        _seed_entity(target_db, 5, "Epsilon", aliases=["EPSILON BV"])

        data = {
            "komptine_entity_export": EXPORT_VERSION,
            "entities": [
                {
                    "id": 99,
                    "name": "Epsilon SA",
                    "entity_type": "supplier",
                    "aliases": [{"alias": "epsilon bv", "source": "bank"}],
                    "vat_numbers": [],
                    "ibans": [],
                    "rules": [],
                },
            ],
        }
        result = import_entities(target_db, data)

        assert result.entities_matched == 1
        assert result.id_map[99] == 5
        assert result.aliases_skipped == 1

    def test_match_by_id_and_name(self, target_db):
        _seed_entity(target_db, 10, "Epsilon")

        data = {
            "komptine_entity_export": EXPORT_VERSION,
            "entities": [
                {
                    "id": 10,
                    "name": "epsilon",
                    "entity_type": "supplier",
                    "aliases": [{"alias": "Epsilon NV", "source": "manual"}],
                    "vat_numbers": [],
                    "ibans": [],
                    "rules": [],
                },
            ],
        }
        result = import_entities(target_db, data)

        assert result.entities_matched == 1
        assert result.id_map[10] == 10
        assert result.aliases_added == 1


class TestImportDuplicates:
    def test_skips_duplicate_alias(self, target_db):
        _seed_entity(target_db, 5, "Epsilon", aliases=["EPSILON BV"])

        data = {
            "komptine_entity_export": EXPORT_VERSION,
            "entities": [
                {
                    "id": 5,
                    "name": "Epsilon",
                    "entity_type": "supplier",
                    "aliases": [
                        {"alias": "EPSILON BV", "source": "manual"},
                        {"alias": "Epsilon SA", "source": "bank"},
                    ],
                    "vat_numbers": [],
                    "ibans": [],
                    "rules": [],
                },
            ],
        }
        result = import_entities(target_db, data)

        assert result.aliases_skipped == 1
        assert result.aliases_added == 1

    def test_skips_duplicate_vat(self, target_db):
        _seed_entity(target_db, 5, "Epsilon", vat_numbers=[EPSILON_VAT])

        data = {
            "komptine_entity_export": EXPORT_VERSION,
            "entities": [
                {
                    "id": 5,
                    "name": "Epsilon",
                    "entity_type": "supplier",
                    "aliases": [],
                    "vat_numbers": [
                        {"vat_number": EPSILON_VAT, "country_code": "BE"},
                        {"vat_number": "NL123456789B01", "country_code": "NL"},
                    ],
                    "ibans": [],
                    "rules": [],
                },
            ],
        }
        result = import_entities(target_db, data)

        assert result.vat_numbers_skipped == 1
        assert result.vat_numbers_added == 1

    def test_skips_duplicate_iban(self, target_db):
        _seed_entity(target_db, 5, "Epsilon", ibans=["BE68539007547034"])

        data = {
            "komptine_entity_export": EXPORT_VERSION,
            "entities": [
                {
                    "id": 5,
                    "name": "Epsilon",
                    "entity_type": "supplier",
                    "aliases": [],
                    "vat_numbers": [],
                    "ibans": ["BE68539007547034", fake_iban(18, "NL")],
                    "rules": [],
                },
            ],
        }
        result = import_entities(target_db, data)

        assert result.ibans_skipped == 1
        assert result.ibans_added == 1


class TestImportRules:
    def test_adds_rule(self, target_db):
        data = {
            "komptine_entity_export": EXPORT_VERSION,
            "entities": [
                {
                    "id": 10,
                    "name": "Epsilon",
                    "entity_type": "supplier",
                    "aliases": [],
                    "vat_numbers": [],
                    "ibans": [],
                    "rules": [
                        {
                            "default_account_code": "6190",
                            "description": "Telecom",
                            "account_code_incoming": None,
                            "account_code_outgoing": None,
                        }
                    ],
                },
            ],
        }
        result = import_entities(target_db, data)
        assert result.rules_added == 1

        row = target_db.execute(
            "SELECT default_account_code, description FROM counterparty_rules WHERE entity_id = 10"
        ).fetchone()
        assert row["default_account_code"] == "6190"
        assert row["description"] == "Telecom"

    def test_skips_rule_when_entity_already_has_one(self, target_db):
        _seed_entity(target_db, 10, "Epsilon", rule={"account": "6110"})

        data = {
            "komptine_entity_export": EXPORT_VERSION,
            "entities": [
                {
                    "id": 10,
                    "name": "epsilon",
                    "entity_type": "supplier",
                    "aliases": [],
                    "vat_numbers": [],
                    "ibans": [],
                    "rules": [
                        {
                            "default_account_code": "6190",
                            "description": "Telecom",
                            "account_code_incoming": None,
                            "account_code_outgoing": None,
                        }
                    ],
                },
            ],
        }
        result = import_entities(target_db, data)
        assert result.rules_skipped == 1
        assert result.rules_added == 0

        row = target_db.execute(
            "SELECT default_account_code FROM counterparty_rules WHERE entity_id = 10"
        ).fetchone()
        assert row["default_account_code"] == "6110"

    def test_warns_on_missing_account(self, target_db):
        data = {
            "komptine_entity_export": EXPORT_VERSION,
            "entities": [
                {
                    "id": 10,
                    "name": "ACME",
                    "entity_type": "supplier",
                    "aliases": [],
                    "vat_numbers": [],
                    "ibans": [],
                    "rules": [
                        {
                            "default_account_code": "9999",
                            "description": "Missing",
                            "account_code_incoming": None,
                            "account_code_outgoing": None,
                        }
                    ],
                },
            ],
        }
        result = import_entities(target_db, data)
        assert result.rules_skipped == 1
        assert result.rules_added == 0
        assert any("9999" in w for w in result.warnings)

    def test_warns_on_missing_directional_account(self, target_db):
        data = {
            "komptine_entity_export": EXPORT_VERSION,
            "entities": [
                {
                    "id": 10,
                    "name": "ACME",
                    "entity_type": "supplier",
                    "aliases": [],
                    "vat_numbers": [],
                    "ibans": [],
                    "rules": [
                        {
                            "default_account_code": "6190",
                            "description": "Test",
                            "account_code_incoming": "8888",
                            "account_code_outgoing": None,
                        }
                    ],
                },
            ],
        }
        result = import_entities(target_db, data)
        assert result.rules_skipped == 1
        assert any("8888" in w for w in result.warnings)
