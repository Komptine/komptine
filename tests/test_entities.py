"""Tests for entity management."""

from __future__ import annotations

import pytest

from komptine.entities import (
    DEFAULT_PLACE_NAMES,
    _is_card_iban,
    _normalize,
    _normalize_iban,
    _pick_canonical,
    add_alias,
    add_iban,
    add_vat_number,
    aggregate_entities,
    auto_link_document_entity,
    backfill_entity_links,
    bulk_delete_entities,
    check_iban_entity_conflicts,
    company_name_noise,
    create_entity,
    delete_entity,
    find_entity_by_alias,
    find_entity_by_iban,
    find_entity_by_vat,
    get_entity,
    learn_iban,
    list_aliases,
    list_entities,
    list_ibans,
    map_name,
    merge_entities,
    name_noise,
    recheck_entity_links,
    remove_alias,
    remove_iban,
    resolve_or_create_entity,
    update_entity,
)
from komptine.exceptions import ValidationError
from tests.synthetic import fake_iban, fake_vat, valid_iban


def _dotted(vat: str) -> str:
    """``BE0000000012`` spelled ``BE0000.000.012``."""
    digits = vat.removeprefix("BE")
    return f"BE{digits[:4]}.{digits[4:7]}.{digits[7:]}"


# Synthetic identifiers (tests/synthetic.py) standing for suppliers' real ones.
THETA_VAT = _dotted(fake_vat(10))
EPSILON_VAT = _dotted(fake_vat(11))
SUPPLIER_VAT = _dotted(fake_vat(1))
SUPPLIER_CORE = fake_vat(1).removeprefix("BE")[1:]  # canonical: no country, no leading 0
#: One number in every spelling a lookup must accept (fake_vat(12)).
CROSS_VAT = fake_vat(12)
CROSS_DIGITS = CROSS_VAT.removeprefix("BE")
CROSS_CORE = CROSS_DIGITS[1:]
#: The number the normalisation tests store (fake_vat(13)).
NORM_VAT = fake_vat(13)
NORM_CORE = NORM_VAT.removeprefix("BE")[1:]
UPSILON_IBAN = fake_iban(11)
UPSILON_IBAN_SPACED = "BE 00 0000 0000 0011"  # the same IBAN as a statement prints it


@pytest.fixture
def ent_db(db_conn):
    """DB with schema for entity tests."""
    return db_conn


# --- Normalization ---

#: The normaliser as it runs with komptine's own place names only (no company setting).
_DEFAULT_NOISE = name_noise(DEFAULT_PLACE_NAMES)


def _n(name: str) -> str:
    return _normalize(name, _DEFAULT_NOISE)


def test_normalize_strips_legal_suffix():
    assert _n("Alpha NV") == "ALPHA"
    assert _n("ALPHA SA") == "ALPHA"
    assert _n("De Voorbeeld bvba") == "DE VOORBEELD"


def test_normalize_strips_location():
    assert _n("EXEMPLE ANTWERPEN") == "EXEMPLE"
    assert _n("EPSILON GENT") == "EPSILON"


def test_normalize_strips_both():
    assert _n("Epsilon BVBA Gent") == "EPSILON"


def test_normalize_strips_store_numbers():
    assert _n("1234 KAPPA BRUSSEL") == "KAPPA"
    assert _n("1234 KAPPA BRUSSEL BRUSSEL") == "KAPPA"
    assert _n("LAMBDA 5678") == "LAMBDA"
    assert _n("MU ANTWERPEN 4321") == "MU"


def test_normalize_strips_branch_codes():
    assert _n("KAPPA 100 ANDERLECHT") == "KAPPA"
    assert _n("KAPPA 200 CHARLEROI") == "KAPPA"
    assert _n("MU 12 LEUVEN") == "MU"


def test_normalize_deduplicates_words():
    assert _n("KAPPA ANDERLECHT ANDERLECHT") == "KAPPA"
    assert _n("MU BRUSSEL BRUSSEL") == "MU"
    assert _n("NU GENT GENT") == "NU"


def test_normalize_strips_store_suffix():
    assert _n("EXEMPLE ANDERLECHT-STORE") == "EXEMPLE"
    assert _n("EXEMPLE GENT-STORE GENT") == "EXEMPLE"


def test_normalize_strips_payment_prefix():
    assert _n("CCV*SIGMA BRUSSEL") == "SIGMA"
    assert _n("CCV*EXEMPLE PNEUS SA CHARLEROI") == "EXEMPLE PNEUS"


def test_normalize_strips_ecommerce_suffix():
    assert _n("EXEMPLE AIR E-CO") == "EXEMPLE AIR"


def test_normalize_deduplicates_repeated_name():
    assert _n("IOTA SA IOTA SA") == "IOTA"


def test_normalize_preserves_core():
    assert _n("EXEMPLE RIDE HELP.EXEMPLE.CO") == "EXEMPLE RIDE HELP.EXEMPLE.CO"


@pytest.mark.parametrize(
    "place",
    ["Antwerpen", "Gent", "Charleroi", "Liège", "LIEGE", "Bruxelles", "Brussel", "Anderlecht",
     "Schaerbeek", "Schaarbeek", "Brugge", "Namur", "Leuven"],
)  # fmt: skip
def test_the_default_place_names_are_belgiums_large_towns(place):
    """The municipalities of 100,000 inhabitants or more, by their official names."""
    assert _n(f"KAPPA {place}") == "KAPPA"


def test_a_smaller_town_is_left_to_the_company():
    assert _n("KAPPA EXEMPLEDORP") == "KAPPA EXEMPLEDORP"
    noise = name_noise((*DEFAULT_PLACE_NAMES, "exempledorp", "st.voorbeeld-l"))
    assert _normalize("KAPPA EXEMPLEDORP", noise) == "KAPPA"
    assert _normalize("KAPPA ST.VOORBEELD-L", noise) == "KAPPA"
    # A recorded name is literal: its dot matches a dot, nothing else.
    assert _normalize("KAPPA STXVOORBEELD-L", noise) == "KAPPA STXVOORBEELD-L"
    # A place name inside a name is never stripped: only the last words are.
    assert _normalize("EXEMPLEDORP KAPPA", noise) == "EXEMPLEDORP KAPPA"


def test_the_company_place_names_join_the_defaults(ent_db):
    from komptine.company import set_company

    assert company_name_noise(ent_db).pattern == _DEFAULT_NOISE.pattern
    set_company(ent_db, {"place_names": "Exempledorp"}, username="tester")
    noise = company_name_noise(ent_db)
    assert _normalize("KAPPA EXEMPLEDORP", noise) == "KAPPA"
    assert _normalize("KAPPA GENT", noise) == "KAPPA"


def test_aggregation_groups_the_names_once_stripped_of_the_company_places(ent_db):
    from komptine.company import set_company

    for ref, name in (("R1", "KAPPA EXEMPLEDORP"), ("R2", "KAPPA GENT")):
        ent_db.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, bank_ref, "
            "import_batch) VALUES ('BE123', '2025-01-15', '2025-01-15', '-10', ?, ?, 'b1')",
            (name, ref),
        )
    set_company(ent_db, {"place_names": "exempledorp"}, username="tester")
    ent_db.commit()
    result = aggregate_entities(ent_db)
    assert result.entities_created == 1
    assert result.bank_txns_linked == 2


def test_pick_canonical_prefers_mixed_case():
    names = ["ALPHA NV", "Alpha nv", "ALPHA SA"]
    assert _pick_canonical(names) == "Alpha nv"


def test_pick_canonical_longest_when_all_upper():
    names = ["ALPHA", "ALPHA NV", "ALPHA SA"]
    assert _pick_canonical(names) == "ALPHA NV"


# --- CRUD ---


def test_create_entity(ent_db):
    e = create_entity(ent_db, "Alpha NV", "supplier")
    assert e.id is not None
    assert e.name == "Alpha NV"
    assert e.entity_type == "supplier"


def test_create_entity_invalid_type(ent_db):
    with pytest.raises(ValidationError, match="Invalid"):
        create_entity(ent_db, "Test", "invalid_type")


def test_get_entity(ent_db):
    e = create_entity(ent_db, "Alpha NV")
    found = get_entity(ent_db, e.id)
    assert found is not None
    assert found.name == "Alpha NV"


def test_get_entity_not_found(ent_db):
    assert get_entity(ent_db, 9999) is None


def test_list_entities(ent_db):
    create_entity(ent_db, "Alpha")
    create_entity(ent_db, "Beta")
    entities = list_entities(ent_db)
    assert len(entities) == 2
    assert entities[0].name == "Alpha"


def test_update_entity(ent_db):
    e = create_entity(ent_db, "Old Name")
    updated = update_entity(ent_db, e.id, name="New Name")
    assert updated.name == "New Name"


def test_update_entity_partial(ent_db):
    e = create_entity(ent_db, "Acme", notes="hello")
    updated = update_entity(ent_db, e.id, notes="world")
    assert updated.notes == "world"
    assert updated.name == "Acme"


def test_update_entity_set_null(ent_db):
    e = create_entity(ent_db, "Acme", notes="some notes")
    updated = update_entity(ent_db, e.id, notes=None)
    assert updated.notes is None
    assert updated.name == "Acme"


def test_update_entity_not_found(ent_db):
    with pytest.raises(ValidationError, match="not found"):
        update_entity(ent_db, 9999, name="X")


def test_delete_entity(ent_db):
    e = create_entity(ent_db, "Temp")
    delete_entity(ent_db, e.id)
    assert get_entity(ent_db, e.id) is None


def test_delete_entity_with_counterparty_rules(ent_db):
    """Deleting an entity also removes its counterparty_rules rows (issue #83)."""
    e = create_entity(ent_db, "RuleCo")
    add_alias(ent_db, e.id, "RULECO BV", "bank")
    ent_db.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES ('600000', 'Purchases', 'expense')"
    )
    ent_db.execute(
        "INSERT INTO counterparty_rules (entity_id, default_account_code) VALUES (?, '600000')",
        (e.id,),
    )
    ent_db.commit()
    delete_entity(ent_db, e.id)
    assert get_entity(ent_db, e.id) is None
    rules_left = ent_db.execute(
        "SELECT COUNT(*) FROM counterparty_rules WHERE entity_id = ?", (e.id,)
    ).fetchone()[0]
    assert rules_left == 0
    aliases_left = ent_db.execute(
        "SELECT COUNT(*) FROM entity_aliases WHERE entity_id = ?", (e.id,)
    ).fetchone()[0]
    assert aliases_left == 0


def test_delete_entity_not_found(ent_db):
    with pytest.raises(ValidationError, match="not found"):
        delete_entity(ent_db, 9999)


# --- Aliases ---


def test_add_and_list_aliases(ent_db):
    e = create_entity(ent_db, "Alpha")
    add_alias(ent_db, e.id, "ALPHA NV", "bank")
    add_alias(ent_db, e.id, "Alpha SA", "document")
    aliases = list_aliases(ent_db, e.id)
    assert len(aliases) == 2


def test_add_alias_duplicate(ent_db):
    e = create_entity(ent_db, "Alpha")
    add_alias(ent_db, e.id, "ALPHA NV")
    with pytest.raises(ValidationError, match="already exists"):
        add_alias(ent_db, e.id, "ALPHA NV")


def test_add_alias_entity_not_found(ent_db):
    with pytest.raises(ValidationError, match="not found"):
        add_alias(ent_db, 9999, "test")


def test_remove_alias(ent_db):
    e = create_entity(ent_db, "Alpha")
    a = add_alias(ent_db, e.id, "ALPHA NV")
    remove_alias(ent_db, a.id)
    assert list_aliases(ent_db, e.id) == []


def test_find_entity_by_alias(ent_db):
    e = create_entity(ent_db, "Alpha")
    add_alias(ent_db, e.id, "ALPHA NV")
    found = find_entity_by_alias(ent_db, "alpha nv")
    assert found is not None
    assert found.id == e.id


def test_find_entity_by_alias_not_found(ent_db):
    assert find_entity_by_alias(ent_db, "nonexistent") is None


# --- map_name (alias + backfill) ---


def _make_bank_tx(conn, iban, date, amount, name, ref, entity_id=None):
    """Insert a bank transaction for map_name testing."""
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, entity_id) "
        "VALUES (?, 'EUR', ?, ?, ?, ?, ?, 'test', ?)",
        (iban, date, date, amount, name, ref, entity_id),
    )


def test_map_name_creates_alias_and_backfills(ent_db):
    """map_name should create an alias and update bank txs/docs with matching name."""
    e = create_entity(ent_db, "Alpha")

    ent_db.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES ('5500', 'Bank', 'asset')"
    )
    ent_db.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, ?, ?)",
        ("BE00000000001234", "EUR", "5500"),
    )
    _make_bank_tx(ent_db, "BE00000000001234", "2024-01-01", "100.00", "ALPHA NV", "REF1")
    _make_bank_tx(ent_db, "BE00000000001234", "2024-01-02", "200.00", "Other Corp", "REF2")
    ent_db.commit()

    result = map_name(ent_db, e.id, "ALPHA NV", "bank")

    assert result["alias"]["alias"] == "ALPHA NV"
    assert result["alias"]["entity_id"] == e.id
    assert result["bank_transactions_updated"] == 1
    assert result["documents_updated"] == 0

    # Verify entity_id was set
    row = ent_db.execute(
        "SELECT entity_id FROM bank_transactions WHERE bank_ref = 'REF1'"
    ).fetchone()
    assert row["entity_id"] == e.id

    # Verify unrelated tx was NOT updated
    row2 = ent_db.execute(
        "SELECT entity_id FROM bank_transactions WHERE bank_ref = 'REF2'"
    ).fetchone()
    assert row2["entity_id"] is None


def test_map_name_does_not_overwrite_existing_entity(ent_db):
    """map_name should only update rows where entity_id IS NULL."""
    e1 = create_entity(ent_db, "Alpha")
    e2 = create_entity(ent_db, "Other")

    ent_db.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES ('5500', 'Bank', 'asset')"
    )
    ent_db.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, ?, ?)",
        ("BE00000000001234", "EUR", "5500"),
    )
    _make_bank_tx(ent_db, "BE00000000001234", "2024-01-01", "100.00", "ALPHA NV", "REF1", e2.id)
    ent_db.commit()

    result = map_name(ent_db, e1.id, "ALPHA NV", "bank")
    assert result["bank_transactions_updated"] == 0

    row = ent_db.execute(
        "SELECT entity_id FROM bank_transactions WHERE bank_ref = 'REF1'"
    ).fetchone()
    assert row["entity_id"] == e2.id


# --- Aggregation ---


def test_aggregate_creates_entities(ent_db):
    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-15", "2025-01-15", "-100", "ALPHA NV", "REF001", "b1"),
    )
    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-16", "2025-01-16", "-200", "Alpha nv", "REF002", "b1"),
    )
    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-17", "2025-01-17", "-50", "ALPHA SA", "REF003", "b1"),
    )
    ent_db.commit()

    result = aggregate_entities(ent_db)
    assert result.entities_created == 1
    assert result.aliases_created == 2  # "ALPHA NV" and "Alpha nv" collide case-insensitively
    assert result.bank_txns_linked == 3

    entities = list_entities(ent_db)
    assert len(entities) == 1

    aliases = list_aliases(ent_db, entities[0].id)
    assert len(aliases) == 2


def test_aggregate_links_documents(ent_db):
    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-15", "2025-01-15", "-100", "DE VOORBEELD NV", "REF001", "b1"),
    )
    ent_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc1",
            "hash1",
            "purchase_invoice",
            "R. DE VOORBEELD NV",
            "INV-001",
            "2025-01-15",
            "100",
            "21",
            "121",
            "test.csv",
        ),
    )
    ent_db.commit()

    result = aggregate_entities(ent_db)
    assert result.entities_created >= 1
    assert result.bank_txns_linked == 1
    assert result.documents_linked == 1


def test_aggregate_idempotent(ent_db):
    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-15", "2025-01-15", "-100", "Epsilon", "REF001", "b1"),
    )
    ent_db.commit()

    aggregate_entities(ent_db)
    result2 = aggregate_entities(ent_db)
    assert result2.entities_created == 0
    assert result2.aliases_created == 0


def test_aggregate_learns_ibans(ent_db):
    """aggregate_entities should auto-learn IBANs from newly linked transactions."""
    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "counterparty_account, bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-01-15",
            "2025-01-15",
            "-100",
            "Acme Corp",
            "BE55 1234 5678 9012",
            "REF001",
            "b1",
        ),
    )
    ent_db.commit()

    result = aggregate_entities(ent_db)
    assert result.entities_created == 1
    assert result.bank_txns_linked == 1

    entity = list_entities(ent_db)[0]
    ibans = ent_db.execute(
        "SELECT iban FROM entity_ibans WHERE entity_id = ?", (entity.id,)
    ).fetchall()
    assert len(ibans) == 1
    assert ibans[0]["iban"] == "BE55123456789012"


# --- Merge ---


def test_merge_entities(ent_db):
    e1 = create_entity(ent_db, "Alpha NV")
    e2 = create_entity(ent_db, "ALPHA SA")
    add_alias(ent_db, e1.id, "Alpha NV")
    add_alias(ent_db, e2.id, "ALPHA SA")

    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, entity_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-15", "2025-01-15", "-100", "ALPHA SA", "REF001", "b1", e2.id),
    )
    ent_db.commit()

    merge_entities(ent_db, e1.id, e2.id)

    assert get_entity(ent_db, e2.id) is None
    aliases = list_aliases(ent_db, e1.id)
    assert len(aliases) == 2

    tx = ent_db.execute(
        "SELECT entity_id FROM bank_transactions WHERE bank_ref = 'REF001'"
    ).fetchone()
    assert tx["entity_id"] == e1.id


def test_merge_self_raises(ent_db):
    e = create_entity(ent_db, "Test")
    with pytest.raises(ValidationError, match="itself"):
        merge_entities(ent_db, e.id, e.id)


# --- resolve_or_create_entity ---


def test_resolve_by_vat(ent_db):
    e = create_entity(ent_db, "Theta SA", vat_number=THETA_VAT)
    found, created = resolve_or_create_entity(
        ent_db, "Theta", vat_number=THETA_VAT, role="supplier"
    )
    assert found.id == e.id
    assert created is False


def test_resolve_by_alias(ent_db):
    e = create_entity(ent_db, "Epsilon NV")
    add_alias(ent_db, e.id, "EPSILON", source="bank")
    found, created = resolve_or_create_entity(ent_db, "EPSILON", role="supplier")
    assert found.id == e.id
    assert created is False


def test_resolve_creates_new_entity(ent_db):
    entity, created = resolve_or_create_entity(
        ent_db, "New Supplier BVBA", vat_number="BE0999.888.777", country_code="BE", role="supplier"
    )
    assert created is True
    assert entity.name == "New Supplier BVBA"
    # Alias should be created
    alias_match = find_entity_by_alias(ent_db, "New Supplier BVBA")
    assert alias_match is not None
    assert alias_match.id == entity.id


def test_resolve_creates_without_vat(ent_db):
    entity, created = resolve_or_create_entity(ent_db, "Simple Supplier", role="supplier")
    assert created is True
    assert entity.name == "Simple Supplier"


def test_resolve_vat_takes_priority_over_alias(ent_db):
    e1 = create_entity(ent_db, "Company A")
    add_alias(ent_db, e1.id, "Ambiguous Name", source="bank")

    e2 = create_entity(ent_db, "Company B", vat_number="BE0111.222.333")

    found, created = resolve_or_create_entity(
        ent_db, "Ambiguous Name", vat_number="BE0111.222.333", role="supplier"
    )
    assert found.id == e2.id
    assert created is False


def test_resolve_by_vat_adds_supplier_name_as_alias(ent_db):
    """When entity is found by VAT, the supplier name should be added as alias."""
    e = create_entity(ent_db, "Theta SA", vat_number=THETA_VAT)
    # Resolve with a different supplier name spelling
    found, created = resolve_or_create_entity(
        ent_db, "THETA", vat_number=THETA_VAT, role="supplier"
    )
    assert found.id == e.id
    assert created is False
    # The new name should now be a registered alias
    alias_match = find_entity_by_alias(ent_db, "THETA")
    assert alias_match is not None
    assert alias_match.id == e.id


def test_resolve_by_vat_duplicate_alias_ignored(ent_db):
    """If supplier name already exists as alias, resolve_or_create_entity should not fail."""
    e = create_entity(ent_db, "Epsilon NV", vat_number=EPSILON_VAT)
    add_alias(ent_db, e.id, "Epsilon NV", source="bank")
    # Resolve with the same name — alias already exists, should not raise
    found, created = resolve_or_create_entity(
        ent_db, "Epsilon NV", vat_number=EPSILON_VAT, role="supplier"
    )
    assert found.id == e.id
    assert created is False


# --- auto_link_document_entity ---


def test_auto_link_document_entity_by_alias(ent_db):
    """Document with a known alias gets entity_id set."""
    from komptine.documents import get_document

    e = create_entity(ent_db, "Omicron NV")
    add_alias(ent_db, e.id, "Omicron NV", source="document")
    ent_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_x",
            "hx",
            "purchase_invoice",
            "Omicron NV",
            "INV-99",
            "2025-03-01",
            "100",
            "21",
            "121",
            "test.csv",
        ),
    )
    ent_db.commit()

    result = auto_link_document_entity(ent_db, "doc_x")
    assert result == e.id
    row = ent_db.execute("SELECT entity_id FROM documents WHERE id = 'doc_x'").fetchone()
    assert row["entity_id"] == e.id
    doc = get_document(ent_db, "doc_x")
    assert doc.entity_id == e.id


def test_auto_link_document_entity_by_vat(ent_db):
    """Document with a known supplier VAT gets linked via VAT lookup."""
    e = create_entity(ent_db, "VatCo")
    add_vat_number(ent_db, e.id, "BE0444.555.666", country_code="BE")
    ent_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, supplier_vat) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_v",
            "hv",
            "purchase_invoice",
            "Unknown Name",
            "INV-77",
            "2025-03-01",
            "200",
            "42",
            "242",
            "test.csv",
            "BE0444.555.666",
        ),
    )
    ent_db.commit()

    result = auto_link_document_entity(ent_db, "doc_v")
    assert result == e.id


# --- cross-format VAT matching ---


def test_find_entity_by_vat_cross_format(ent_db):
    """find_entity_by_vat matches regardless of VAT number formatting."""
    e = create_entity(ent_db, "CrossFmt BVBA")
    add_vat_number(ent_db, e.id, _dotted(CROSS_VAT), country_code="BE")

    # All these formats should find the same entity
    assert find_entity_by_vat(ent_db, _dotted(CROSS_VAT)).id == e.id
    assert find_entity_by_vat(ent_db, CROSS_VAT).id == e.id
    assert find_entity_by_vat(ent_db, CROSS_DIGITS).id == e.id
    assert find_entity_by_vat(ent_db, CROSS_CORE).id == e.id
    assert find_entity_by_vat(ent_db, "BE 0000 000 012").id == e.id


def test_find_entity_by_vat_stored_without_dots(ent_db):
    """Stored as bare digits, found with formatted search."""
    e = create_entity(ent_db, "BareCo")
    add_vat_number(ent_db, e.id, CROSS_DIGITS, country_code="BE")

    assert find_entity_by_vat(ent_db, _dotted(CROSS_VAT)).id == e.id
    assert find_entity_by_vat(ent_db, CROSS_CORE).id == e.id


def test_auto_link_document_entity_vat_cross_format(ent_db):
    """Document with bare-digit supplier_vat matches entity with formatted VAT."""
    e = create_entity(ent_db, "FmtCo")
    add_vat_number(ent_db, e.id, "BE0444.555.666", country_code="BE")
    ent_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, supplier_vat) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_cf",
            "hcf",
            "purchase_invoice",
            "Unknown",
            "INV-CF",
            "2025-03-01",
            "100",
            "21",
            "121",
            "test.csv",
            "444555666",
        ),
    )
    ent_db.commit()

    result = auto_link_document_entity(ent_db, "doc_cf")
    assert result == e.id


def test_auto_link_document_entity_no_match(ent_db):
    """Document with no matching alias or VAT returns None."""
    ent_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_n",
            "hn",
            "purchase_invoice",
            "Nobody Inc",
            "INV-88",
            "2025-03-01",
            "50",
            "10",
            "60",
            "test.csv",
        ),
    )
    ent_db.commit()

    result = auto_link_document_entity(ent_db, "doc_n")
    assert result is None
    row = ent_db.execute("SELECT entity_id FROM documents WHERE id = 'doc_n'").fetchone()
    assert row["entity_id"] is None


# --- VAT normalization ---


def test_vat_number_normalized_on_create(ent_db):
    """create_entity normalizes the VAT number stored in entity_vat_numbers."""
    from komptine.entities import list_vat_numbers

    e = create_entity(ent_db, "NormCo", vat_number=_dotted(NORM_VAT))
    vats = list_vat_numbers(ent_db, e.id)
    assert len(vats) == 1
    assert vats[0].vat_number == NORM_CORE
    assert vats[0].country_code == "BE"


def test_vat_number_normalized_on_add(ent_db):
    """add_vat_number normalizes to canonical form."""
    e = create_entity(ent_db, "AddCo")
    vn = add_vat_number(ent_db, e.id, "be 0000-000.012")
    assert vn.vat_number == CROSS_CORE
    assert vn.country_code == "BE"


def test_vat_number_dedup_across_formats(ent_db):
    """Adding same VAT in a different format is rejected as duplicate."""
    e = create_entity(ent_db, "DedupCo", vat_number=NORM_VAT)
    with pytest.raises(ValidationError, match="already exists"):
        add_vat_number(ent_db, e.id, _dotted(NORM_VAT))
    with pytest.raises(ValidationError, match="already exists"):
        add_vat_number(ent_db, e.id, NORM_CORE)


def test_find_entity_by_vat_bare_digits(ent_db):
    """9-digit bare core matches entity stored with full BE prefix."""
    e = create_entity(ent_db, "BareLookup", vat_number=NORM_VAT)
    assert find_entity_by_vat(ent_db, NORM_CORE).id == e.id


def test_create_entity_no_vat(ent_db):
    """Entity can be created without a VAT number."""
    from komptine.entities import list_vat_numbers

    e = create_entity(ent_db, "NoVatCo")
    vats = list_vat_numbers(ent_db, e.id)
    assert len(vats) == 0


# --- backfill_entity_links ---


def test_backfill_entity_links(ent_db):
    """Backfill links documents and bank transactions with known aliases."""
    e = create_entity(ent_db, "Omicron NV")
    add_alias(ent_db, e.id, "Omicron NV", source="document")
    add_alias(ent_db, e.id, "OMICRON", source="bank")

    # Unlinked document
    ent_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_b",
            "hb",
            "purchase_invoice",
            "Omicron NV",
            "INV-50",
            "2025-04-01",
            "100",
            "21",
            "121",
            "test.csv",
        ),
    )
    # Unlinked bank transaction
    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-04-01", "2025-04-01", "-121", "OMICRON", "REF-B1", "b1"),
    )
    ent_db.commit()

    linked = backfill_entity_links(ent_db)
    assert linked == 2

    doc_row = ent_db.execute("SELECT entity_id FROM documents WHERE id = 'doc_b'").fetchone()
    assert doc_row["entity_id"] == e.id
    tx_row = ent_db.execute(
        "SELECT entity_id FROM bank_transactions WHERE bank_ref = 'REF-B1'"
    ).fetchone()
    assert tx_row["entity_id"] == e.id


def test_backfill_idempotent(ent_db):
    """Running backfill twice links nothing the second time."""
    e = create_entity(ent_db, "TestCo")
    add_alias(ent_db, e.id, "TestCo", source="manual")
    ent_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_idem",
            "hi",
            "purchase_invoice",
            "TestCo",
            "INV-1",
            "2025-05-01",
            "10",
            "2",
            "12",
            "test.csv",
        ),
    )
    ent_db.commit()

    assert backfill_entity_links(ent_db) == 1
    assert backfill_entity_links(ent_db) == 0


# --- IBAN management ---


def test_normalize_iban():
    assert _normalize_iban(UPSILON_IBAN_SPACED) == UPSILON_IBAN
    assert _normalize_iban(UPSILON_IBAN) == UPSILON_IBAN
    assert _normalize_iban("be00-0000-0000-0011") == UPSILON_IBAN
    assert _normalize_iban("BE00.0000.0000.0011") == UPSILON_IBAN


def test_add_iban(ent_db):
    e = create_entity(ent_db, "Upsilon")
    iban = add_iban(ent_db, e.id, UPSILON_IBAN_SPACED)
    assert iban.iban == UPSILON_IBAN
    assert iban.entity_id == e.id


def test_add_iban_duplicate_raises(ent_db):
    e = create_entity(ent_db, "Upsilon")
    add_iban(ent_db, e.id, UPSILON_IBAN)
    with pytest.raises(ValidationError, match="already registered"):
        add_iban(ent_db, e.id, UPSILON_IBAN_SPACED)


def test_list_ibans(ent_db):
    e = create_entity(ent_db, "Upsilon")
    add_iban(ent_db, e.id, UPSILON_IBAN)
    add_iban(ent_db, e.id, fake_iban(3))
    ibans = list_ibans(ent_db, e.id)
    assert len(ibans) == 2
    assert {i.iban for i in ibans} == {fake_iban(3), UPSILON_IBAN}


def test_remove_iban(ent_db):
    e = create_entity(ent_db, "Upsilon")
    iban = add_iban(ent_db, e.id, UPSILON_IBAN)
    remove_iban(ent_db, iban.id)
    assert list_ibans(ent_db, e.id) == []


def test_remove_iban_not_found(ent_db):
    with pytest.raises(ValidationError, match="not found"):
        remove_iban(ent_db, 9999)


def test_find_entity_by_iban(ent_db):
    e = create_entity(ent_db, "Upsilon")
    add_iban(ent_db, e.id, UPSILON_IBAN)
    found = find_entity_by_iban(ent_db, UPSILON_IBAN_SPACED)
    assert found is not None
    assert found.id == e.id


def test_find_entity_by_iban_not_found(ent_db):
    assert find_entity_by_iban(ent_db, "XX00000000000000") is None


def test_backfill_entity_links_by_iban(ent_db):
    """Backfill links bank transactions by counterparty_account IBAN."""
    e = create_entity(ent_db, "Upsilon")
    add_iban(ent_db, e.id, UPSILON_IBAN)

    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "counterparty_account, bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-06-01",
            "2025-06-01",
            "-200",
            "UNKNOWN NAME",
            UPSILON_IBAN_SPACED,
            "REF-IBAN1",
            "b1",
        ),
    )
    ent_db.commit()

    linked = backfill_entity_links(ent_db)
    assert linked == 1

    tx_row = ent_db.execute(
        "SELECT entity_id FROM bank_transactions WHERE bank_ref = 'REF-IBAN1'"
    ).fetchone()
    assert tx_row["entity_id"] == e.id


def test_merge_entities_moves_ibans(ent_db):
    """Merge moves IBANs from source to target entity."""
    e1 = create_entity(ent_db, "Upsilon")
    e2 = create_entity(ent_db, "Upsilon SA")
    add_alias(ent_db, e1.id, "Upsilon")
    add_alias(ent_db, e2.id, "Upsilon SA")
    add_iban(ent_db, e2.id, UPSILON_IBAN)

    merge_entities(ent_db, e1.id, e2.id)

    ibans = list_ibans(ent_db, e1.id)
    assert len(ibans) == 1
    assert ibans[0].iban == UPSILON_IBAN


# --- Card IBAN detection ---


def test_is_card_iban():
    none: frozenset[str] = frozenset()
    assert _is_card_iban("EUR100000001", none)
    assert _is_card_iban("EUR100000002", none)
    assert _is_card_iban("eur100000001", none)
    assert not _is_card_iban(UPSILON_IBAN, none)
    assert not _is_card_iban(fake_iban(16, "DE"), none)
    assert not _is_card_iban(fake_iban(17, "FR"), none)
    assert _is_card_iban(fake_iban(17, "FR").lower(), frozenset({fake_iban(17, "FR")}))


def test_a_processor_iban_comes_from_the_company_settings(ent_db):
    """No processor's IBAN is built into komptine: each company records its own."""
    from komptine.company import set_company
    from komptine.entities import _auto_learn_ibans, card_payment_ibans

    processor = valid_iban(41)
    alpha = create_entity(ent_db, "Alpha NV")
    assert card_payment_ibans(ent_db) == frozenset()

    set_company(
        ent_db, {"card_payment_ibans": f" {processor[:4]} {processor[4:]} , "}, username="tester"
    )
    ent_db.commit()
    assert card_payment_ibans(ent_db) == {processor}
    assert learn_iban(ent_db, alpha.id, processor) is None

    ent_db.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES ('550', 'Bank', 'asset')"
    )
    ent_db.execute(
        "INSERT INTO bank_transactions (bank_account, currency, tx_date, booking_date, amount,"
        " counterparty_name, counterparty_account, entity_id, account_code, import_batch)"
        " VALUES ('BE00', 'EUR', '2025-03-03', '2025-03-03', '45.10', 'Alpha NV', ?, ?,"
        " '550', 't')",
        (processor, alpha.id),
    )
    ent_db.commit()
    assert _auto_learn_ibans(ent_db) == 0
    assert list_ibans(ent_db, alpha.id) == []


# --- IBAN auto-learning ---


def test_learn_iban_new(ent_db):
    e = create_entity(ent_db, "Upsilon")
    result = learn_iban(ent_db, e.id, UPSILON_IBAN)
    assert result is not None
    assert result.iban == UPSILON_IBAN
    ibans = list_ibans(ent_db, e.id)
    assert len(ibans) == 1


def test_learn_iban_skips_card(ent_db):
    e = create_entity(ent_db, "Exemple Ride")
    result = learn_iban(ent_db, e.id, "EUR100000001")
    assert result is None
    ibans = list_ibans(ent_db, e.id)
    assert len(ibans) == 0


def test_learn_iban_skips_already_registered(ent_db):
    e = create_entity(ent_db, "Upsilon")
    add_iban(ent_db, e.id, UPSILON_IBAN)
    result = learn_iban(ent_db, e.id, UPSILON_IBAN)
    assert result is None
    ibans = list_ibans(ent_db, e.id)
    assert len(ibans) == 1


def test_learn_iban_skips_if_other_entity_owns(ent_db):
    e1 = create_entity(ent_db, "Upsilon")
    e2 = create_entity(ent_db, "Other")
    add_iban(ent_db, e1.id, UPSILON_IBAN)
    result = learn_iban(ent_db, e2.id, UPSILON_IBAN)
    assert result is None


def test_learn_iban_empty_string(ent_db):
    e = create_entity(ent_db, "Test")
    assert learn_iban(ent_db, e.id, "") is None
    assert learn_iban(ent_db, e.id, "   ") is None


def test_learn_iban_rejects_attachment_filename(ent_db):
    """A counterparty_account carrying an expense-attachment filename is junk.

    A payment to a person can get the filename below as its
    counterparty_account from a shifted IbanFirst "justificatifs" export;
    learning it would create a phantom entity IBAN that raises a false
    IBAN-conflict on the dashboard coverage checks.
    """
    e = create_entity(ent_db, "Jean Exemple")
    result = learn_iban(ent_db, e.id, "Exemple, Jean_2025-03-13_expense-1000000000001-01.pdf")
    assert result is None
    assert list_ibans(ent_db, e.id) == []


def test_learn_iban_rejects_free_text(ent_db):
    e = create_entity(ent_db, "Test")
    for junk in ("FRAIS", "Achat / vente de devises", "transfert argent"):
        assert learn_iban(ent_db, e.id, junk) is None
    assert list_ibans(ent_db, e.id) == []


def test_learn_iban_accepts_bare_account_number(ent_db):
    """Digits-only account numbers (non-IBAN countries) are still learnable."""
    e = create_entity(ent_db, "US Supplier")
    result = learn_iban(ent_db, e.id, "123456789012")
    assert result is not None
    assert result.iban == "123456789012"


# --- Backfill auto-learns IBANs ---


def _insert_bank_tx(conn, iban, counterparty_name, entity_id=None, ref="REF"):
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "counterparty_account, bank_ref, import_batch, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-06-01",
            "2025-06-01",
            "-200",
            counterparty_name,
            iban,
            ref,
            "b1",
            entity_id,
        ),
    )
    conn.commit()


def test_backfill_auto_learns_ibans(ent_db):
    """After alias-based linking, IBANs from linked txs are auto-learned."""
    e = create_entity(ent_db, "Upsilon")
    add_alias(ent_db, e.id, "UPSILON SA")
    _insert_bank_tx(ent_db, UPSILON_IBAN, "UPSILON SA", ref="REF1")

    backfill_entity_links(ent_db)

    ibans = list_ibans(ent_db, e.id)
    assert len(ibans) == 1
    assert ibans[0].iban == UPSILON_IBAN


def test_backfill_does_not_learn_card_ibans(ent_db):
    """Card-payment aggregator codes are never auto-learned."""
    e = create_entity(ent_db, "Exemple Ride")
    add_alias(ent_db, e.id, "EXEMPLE RIDE")
    _insert_bank_tx(ent_db, "EUR100000001", "EXEMPLE RIDE", ref="REF2")

    backfill_entity_links(ent_db)

    ibans = list_ibans(ent_db, e.id)
    assert len(ibans) == 0


def test_backfill_does_not_learn_attachment_filenames(ent_db):
    """A junk counterparty_account (attachment filename) is never learned."""
    e = create_entity(ent_db, "Jean Exemple")
    add_alias(ent_db, e.id, "JEAN EXEMPLE")
    _insert_bank_tx(
        ent_db,
        "Exemple, Jean_2025-03-13_expense-1000000000001-01.pdf",
        "JEAN EXEMPLE",
        ref="REF6",
    )

    backfill_entity_links(ent_db)

    assert list_ibans(ent_db, e.id) == []


def test_backfill_does_not_learn_shared_ibans(ent_db):
    """IBANs used by multiple entities are not auto-learned."""
    e1 = create_entity(ent_db, "Entity A")
    e2 = create_entity(ent_db, "Entity B")
    add_alias(ent_db, e1.id, "ENTITY A")
    add_alias(ent_db, e2.id, "ENTITY B")
    _insert_bank_tx(ent_db, fake_iban(6), "ENTITY A", ref="REF3")
    _insert_bank_tx(ent_db, fake_iban(6), "ENTITY B", ref="REF4")

    backfill_entity_links(ent_db)

    ibans_a = list_ibans(ent_db, e1.id)
    ibans_b = list_ibans(ent_db, e2.id)
    assert len(ibans_a) == 0
    assert len(ibans_b) == 0


# --- IBAN-based backfill adds aliases ---


def test_backfill_iban_adds_alias(ent_db):
    """When a bank tx is linked by IBAN, its counterparty_name becomes an alias."""
    e = create_entity(ent_db, "Upsilon")
    add_iban(ent_db, e.id, UPSILON_IBAN)
    _insert_bank_tx(ent_db, UPSILON_IBAN, "UPSILON SA/NV", ref="REF5")

    linked = backfill_entity_links(ent_db)
    assert linked == 1

    aliases = list_aliases(ent_db, e.id)
    alias_names = [a.alias for a in aliases]
    assert "UPSILON SA/NV" in alias_names


def test_backfill_iban_does_not_duplicate_alias(ent_db):
    """If the counterparty name is already an alias, no duplicate is created."""
    e = create_entity(ent_db, "Upsilon")
    add_iban(ent_db, e.id, UPSILON_IBAN)
    add_alias(ent_db, e.id, "UPSILON SA/NV")
    _insert_bank_tx(ent_db, UPSILON_IBAN, "UPSILON SA/NV", ref="REF6")

    backfill_entity_links(ent_db)

    aliases = list_aliases(ent_db, e.id)
    assert sum(1 for a in aliases if a.alias == "UPSILON SA/NV") == 1


# --- IBAN priority in backfill ---


def test_backfill_iban_before_alias(ent_db):
    """IBAN matching takes priority over alias matching."""
    e_iban = create_entity(ent_db, "Upsilon (IBAN)")
    e_alias = create_entity(ent_db, "Upsilon (Alias)")
    add_iban(ent_db, e_iban.id, UPSILON_IBAN)
    add_alias(ent_db, e_alias.id, "UPSILON SA")

    _insert_bank_tx(ent_db, UPSILON_IBAN, "UPSILON SA", ref="REF7")

    backfill_entity_links(ent_db)

    tx_row = ent_db.execute(
        "SELECT entity_id FROM bank_transactions WHERE bank_ref = 'REF7'"
    ).fetchone()
    assert tx_row["entity_id"] == e_iban.id


# --- Conflict detection ---


def test_check_iban_entity_conflicts(ent_db):
    """Detect when assigned entity differs from IBAN-resolved entity."""
    e1 = create_entity(ent_db, "Upsilon")
    e2 = create_entity(ent_db, "Other Corp")
    add_iban(ent_db, e1.id, UPSILON_IBAN)

    # Transaction has IBAN matching e1 but is assigned to e2
    _insert_bank_tx(ent_db, UPSILON_IBAN, "SOMETHING", entity_id=e2.id, ref="REF8")

    conflicts = check_iban_entity_conflicts(ent_db)
    assert len(conflicts) == 1
    assert conflicts[0]["tx_id"] is not None
    assert conflicts[0]["assigned_entity_id"] == e2.id
    assert conflicts[0]["iban_entity_id"] == e1.id


def test_check_iban_entity_conflicts_none_when_matching(ent_db):
    """No conflict when assigned entity matches IBAN entity."""
    e = create_entity(ent_db, "Upsilon")
    add_iban(ent_db, e.id, UPSILON_IBAN)
    _insert_bank_tx(ent_db, UPSILON_IBAN, "UPSILON", entity_id=e.id, ref="REF9")

    conflicts = check_iban_entity_conflicts(ent_db)
    assert len(conflicts) == 0


# --- dry_run ---


def test_aggregate_dry_run_no_side_effects(ent_db):
    """aggregate_entities(dry_run=True) must not create entities or link records."""
    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-15", "2025-01-15", "-100", "DRY RUN NV", "REF_DR1", "b1"),
    )
    ent_db.commit()

    result = aggregate_entities(ent_db, dry_run=True)
    assert result.entities_created == 1
    assert result.bank_txns_linked == 1

    # Nothing persisted
    assert list_entities(ent_db) == []
    row = ent_db.execute(
        "SELECT entity_id FROM bank_transactions WHERE bank_ref = 'REF_DR1'"
    ).fetchone()
    assert row["entity_id"] is None


def test_aggregate_dry_run_then_real_run(ent_db):
    """A dry_run followed by a real run should produce the same result."""
    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-15", "2025-01-15", "-50", "Sequential Corp", "REF_SEQ", "b1"),
    )
    ent_db.commit()

    dry = aggregate_entities(ent_db, dry_run=True)
    real = aggregate_entities(ent_db, dry_run=False)
    assert dry.entities_created == real.entities_created
    assert dry.bank_txns_linked == real.bank_txns_linked
    assert len(list_entities(ent_db)) == 1


def test_backfill_dry_run_no_side_effects(ent_db):
    """backfill_entity_links(dry_run=True) must not update any rows."""
    e = create_entity(ent_db, "Backfill Target")
    add_alias(ent_db, e.id, "BACKFILL TARGET")
    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-15", "2025-01-15", "-100", "BACKFILL TARGET", "REF_BF", "b1"),
    )
    ent_db.commit()

    linked = backfill_entity_links(ent_db, dry_run=True)
    assert linked >= 1

    row = ent_db.execute(
        "SELECT entity_id FROM bank_transactions WHERE bank_ref = 'REF_BF'"
    ).fetchone()
    assert row["entity_id"] is None


# --- recheck entity links ---


def test_recheck_detects_reassignment(ent_db):
    """recheck_entity_links detects docs/bank txs that would change entity."""
    old = create_entity(ent_db, "Old Entity")
    new = create_entity(ent_db, "New Entity")
    add_alias(ent_db, old.id, "SUPPLIER-X", source="manual")

    # Document currently linked to old entity
    ent_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_rc1",
            "hrc1",
            "purchase_invoice",
            "SUPPLIER-X",
            "INV-RC1",
            "2025-04-01",
            "100",
            "21",
            "121",
            "test.csv",
            old.id,
        ),
    )
    ent_db.commit()

    # Now reassign the alias to the new entity
    ent_db.execute("DELETE FROM entity_aliases WHERE alias = 'SUPPLIER-X'")
    add_alias(ent_db, new.id, "SUPPLIER-X", source="manual")

    result = recheck_entity_links(ent_db, dry_run=True)
    assert result.reassigned_docs == 1
    assert result.new_linked_docs == 0
    assert len(result.details) == 1
    assert result.details[0]["change"] == "reassign"
    assert result.details[0]["current_entity_id"] == old.id
    assert result.details[0]["resolved_entity_id"] == new.id

    # Dry run should not change the database
    doc = ent_db.execute("SELECT entity_id FROM documents WHERE id = 'doc_rc1'").fetchone()
    assert doc["entity_id"] == old.id


def test_recheck_applies_reassignment(ent_db):
    """recheck_entity_links with dry_run=False actually updates rows."""
    old = create_entity(ent_db, "Old Entity")
    new = create_entity(ent_db, "New Entity")
    add_alias(ent_db, old.id, "SUPPLIER-Y", source="manual")

    ent_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_rc2",
            "hrc2",
            "purchase_invoice",
            "SUPPLIER-Y",
            "INV-RC2",
            "2025-04-01",
            "100",
            "21",
            "121",
            "test.csv",
            old.id,
        ),
    )
    ent_db.commit()

    ent_db.execute("DELETE FROM entity_aliases WHERE alias = 'SUPPLIER-Y'")
    add_alias(ent_db, new.id, "SUPPLIER-Y", source="manual")

    result = recheck_entity_links(ent_db, dry_run=False)
    assert result.reassigned_docs == 1

    doc = ent_db.execute("SELECT entity_id FROM documents WHERE id = 'doc_rc2'").fetchone()
    assert doc["entity_id"] == new.id


def test_recheck_new_links_and_reassigns(ent_db):
    """recheck_entity_links handles both new links and reassignments."""
    e1 = create_entity(ent_db, "Entity A")
    e2 = create_entity(ent_db, "Entity B")
    add_alias(ent_db, e1.id, "COUNTER-A", source="bank")
    add_alias(ent_db, e2.id, "DOC-SUPPLIER", source="document")

    # Bank tx with no entity (new link)
    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-04-01", "2025-04-01", "-50", "COUNTER-A", "REF-RC1", "b1"),
    )
    # Document linked to wrong entity (reassignment)
    ent_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_rc3",
            "hrc3",
            "purchase_invoice",
            "DOC-SUPPLIER",
            "INV-RC3",
            "2025-04-01",
            "100",
            "21",
            "121",
            "test.csv",
            e1.id,
        ),
    )
    ent_db.commit()

    result = recheck_entity_links(ent_db, dry_run=True)
    assert result.new_linked_bank == 1
    assert result.reassigned_docs == 1
    assert len(result.details) == 2


def test_recheck_no_changes_when_correct(ent_db):
    """recheck_entity_links returns no changes when all links are correct."""
    e = create_entity(ent_db, "Correct Entity")
    add_alias(ent_db, e.id, "CORRECT-NAME", source="manual")

    ent_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_rc4",
            "hrc4",
            "purchase_invoice",
            "CORRECT-NAME",
            "INV-RC4",
            "2025-04-01",
            "100",
            "21",
            "121",
            "test.csv",
            e.id,
        ),
    )
    ent_db.commit()

    result = recheck_entity_links(ent_db, dry_run=True)
    assert result.reassigned_docs == 0
    assert result.new_linked_docs == 0
    assert result.reassigned_bank == 0
    assert result.new_linked_bank == 0
    assert len(result.details) == 0


def test_recheck_bank_iban_reassignment(ent_db):
    """recheck_entity_links detects bank tx IBAN-based reassignment."""
    old = create_entity(ent_db, "Old IBAN Entity")
    new = create_entity(ent_db, "New IBAN Entity")
    add_iban(ent_db, old.id, "BE68539007547034")

    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "counterparty_account, bank_ref, import_batch, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-04-01",
            "2025-04-01",
            "-200",
            "IBAN COUNTER",
            "BE68539007547034",
            "REF-IBAN1",
            "b1",
            old.id,
        ),
    )
    ent_db.commit()

    # Reassign the IBAN to the new entity
    ent_db.execute("DELETE FROM entity_ibans WHERE iban = 'BE68539007547034'")
    add_iban(ent_db, new.id, "BE68539007547034")

    result = recheck_entity_links(ent_db, dry_run=True)
    assert result.reassigned_bank == 1
    assert result.details[0]["current_entity_id"] == old.id
    assert result.details[0]["resolved_entity_id"] == new.id

    # Dry run: no change
    tx = ent_db.execute(
        "SELECT entity_id FROM bank_transactions WHERE bank_ref = 'REF-IBAN1'"
    ).fetchone()
    assert tx["entity_id"] == old.id


# --- bulk delete ---


def test_bulk_delete_entities(ent_db):
    """bulk_delete_entities removes entities and cleans up all dependents."""
    e1 = create_entity(ent_db, "Junk One")
    e2 = create_entity(ent_db, "Junk Two")
    add_alias(ent_db, e1.id, "JUNK ONE")
    add_alias(ent_db, e2.id, "JUNK TWO")

    result = bulk_delete_entities(ent_db, [e1.id, e2.id])
    assert result.deleted == 2
    assert result.aliases_removed == 2
    assert result.not_found == []

    assert list_entities(ent_db) == []


def test_bulk_delete_not_found(ent_db):
    """Non-existent IDs are reported in not_found without error."""
    result = bulk_delete_entities(ent_db, [99999, 99998])
    assert result.deleted == 0
    assert sorted(result.not_found) == [99998, 99999]


def test_bulk_delete_unlinks_bank_and_docs(ent_db):
    """Bulk delete nullifies entity_id on bank transactions and documents."""
    e = create_entity(ent_db, "Linked Entity")
    ent_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, entity_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-15", "2025-01-15", "-100", "Linked Entity", "REF_BD", "b1", e.id),
    )
    ent_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_bd",
            "hash_bd",
            "purchase_invoice",
            "Linked Entity",
            "INV-BD",
            "2025-01-15",
            "100",
            "21",
            "121",
            "test.csv",
            e.id,
        ),
    )
    ent_db.commit()

    result = bulk_delete_entities(ent_db, [e.id])
    assert result.deleted == 1
    assert result.bank_txns_unlinked == 1
    assert result.documents_unlinked == 1

    tx = ent_db.execute(
        "SELECT entity_id FROM bank_transactions WHERE bank_ref = 'REF_BD'"
    ).fetchone()
    assert tx["entity_id"] is None

    doc = ent_db.execute("SELECT entity_id FROM documents WHERE id = 'doc_bd'").fetchone()
    assert doc["entity_id"] is None


def test_bulk_delete_empty_list(ent_db):
    """Empty list is a no-op."""
    result = bulk_delete_entities(ent_db, [])
    assert result.deleted == 0


# --- VAT number suggestions ---

_DOC_INSERT = (
    "INSERT INTO documents "
    "(id, composite_hash, document_type, supplier_or_customer, document_number, "
    "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, "
    "supplier_vat, entity_id, is_void, not_invoice_or_assimilated) "
    "VALUES (?, ?, 'purchase_invoice', ?, ?, '2024-01-01', '100', '21', '121', "
    "'test.csv', ?, ?, 0, 0)"
)


def test_suggest_vat_numbers_basic(ent_db):
    """suggest_vat_numbers finds unique VAT-to-entity mappings from documents."""
    from komptine.entities import suggest_vat_numbers

    ent_db.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (1, 'Supplier A', 'supplier')"
    )
    ent_db.execute(_DOC_INSERT, ("d1", "h1", "Supplier A", "INV-1", SUPPLIER_VAT, 1))
    ent_db.execute(_DOC_INSERT, ("d2", "h2", "Supplier A", "INV-2", SUPPLIER_VAT, 1))
    ent_db.commit()

    suggestions, conflicts = suggest_vat_numbers(ent_db)
    assert len(suggestions) == 1
    assert len(conflicts) == 0
    assert suggestions[0].entity_name == "Supplier A"
    assert suggestions[0].vat_number_canonical == SUPPLIER_CORE
    assert suggestions[0].doc_count == 2
    assert suggestions[0].already_assigned is False


def test_suggest_vat_numbers_returns_conflicts(ent_db):
    """VAT numbers mapped to multiple entities appear as conflicts."""
    from komptine.entities import suggest_vat_numbers

    ent_db.execute("INSERT INTO entities (id, name, entity_type) VALUES (1, 'A', 'supplier')")
    ent_db.execute("INSERT INTO entities (id, name, entity_type) VALUES (2, 'B', 'supplier')")
    ent_db.execute(_DOC_INSERT, ("d1", "h1", "A", "INV-1", SUPPLIER_VAT, 1))
    ent_db.execute(_DOC_INSERT, ("d2", "h2", "B", "INV-2", SUPPLIER_VAT, 2))
    ent_db.commit()

    suggestions, conflicts = suggest_vat_numbers(ent_db)
    assert len(suggestions) == 0
    assert len(conflicts) == 1
    assert conflicts[0].vat_number_canonical == SUPPLIER_CORE
    assert conflicts[0].vat_number_canonical == SUPPLIER_CORE
    assert len(conflicts[0].entities) == 2
    entity_names = {e["entity_name"] for e in conflicts[0].entities}
    assert entity_names == {"A", "B"}


def test_suggest_vat_numbers_marks_already_assigned(ent_db):
    """VAT numbers already in entity_vat_numbers are flagged."""
    from komptine.entities import suggest_vat_numbers

    ent_db.execute("INSERT INTO entities (id, name, entity_type) VALUES (1, 'A', 'supplier')")
    ent_db.execute(
        "INSERT INTO entity_vat_numbers (entity_id, vat_number, country_code) VALUES (1, ?, 'BE')",
        (SUPPLIER_CORE,),
    )
    ent_db.execute(_DOC_INSERT, ("d1", "h1", "A", "INV-1", SUPPLIER_VAT, 1))
    ent_db.commit()

    suggestions, _ = suggest_vat_numbers(ent_db)
    assert len(suggestions) == 1
    assert suggestions[0].already_assigned is True


def test_suggest_vat_numbers_excludes_own_company(ent_db):
    """Own company VAT is never suggested."""
    from komptine.entities import suggest_vat_numbers

    ent_db.execute(
        "INSERT INTO company_info (key, value) VALUES ('vat_number', ?)", (SUPPLIER_VAT,)
    )
    ent_db.execute("INSERT INTO entities (id, name, entity_type) VALUES (1, 'Self', 'supplier')")
    ent_db.execute(_DOC_INSERT, ("d1", "h1", "Self", "INV-1", SUPPLIER_VAT, 1))
    ent_db.commit()

    suggestions, _ = suggest_vat_numbers(ent_db)
    assert len(suggestions) == 0


# --- find_entity_by_llm ---


def test_find_entity_by_llm_no_api_key(ent_db, monkeypatch):
    """Returns None when ANTHROPIC_API_KEY is not set."""
    from komptine.entities import find_entity_by_llm

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("KOMPTINE_ENTITY_LLM", "anthropic")
    create_entity(ent_db, "Theta SA", vat_number=THETA_VAT)
    assert find_entity_by_llm(ent_db, "Theta Group") is None


def test_find_entity_by_llm_no_entities(ent_db, monkeypatch):
    """Returns None when entity list is empty."""
    from komptine.entities import find_entity_by_llm

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("KOMPTINE_ENTITY_LLM", "anthropic")
    assert find_entity_by_llm(ent_db, "Some Supplier") is None


def _mock_llm_response(text):
    """Create a mock anthropic module with a preset response."""
    from unittest.mock import MagicMock

    mock_response = MagicMock()
    block = MagicMock(text=text)
    block.type = "text"  # real content blocks are typed; the parser filters by type
    mock_response.content = [block]
    mock_client = MagicMock()
    mock_client.messages.create.return_value = mock_response
    mock_module = MagicMock()
    mock_module.Anthropic.return_value = mock_client
    return mock_module


def test_find_entity_by_llm_match(ent_db, monkeypatch):
    """Returns matched entity when LLM finds a match."""
    import json
    import sys

    from komptine.entities import find_entity_by_llm

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("KOMPTINE_ENTITY_LLM", "anthropic")
    e = create_entity(ent_db, "Theta SA", vat_number=THETA_VAT)

    mock = _mock_llm_response(json.dumps({"match": True, "entity_id": e.id}))
    monkeypatch.setitem(sys.modules, "anthropic", mock)
    result = find_entity_by_llm(ent_db, "Theta Group NV")

    assert result is not None
    assert result.id == e.id


def test_find_entity_by_llm_no_match(ent_db, monkeypatch):
    """Returns None when LLM finds no match."""
    import json
    import sys

    from komptine.entities import find_entity_by_llm

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("KOMPTINE_ENTITY_LLM", "anthropic")
    create_entity(ent_db, "Theta SA")

    mock = _mock_llm_response(json.dumps({"match": False}))
    monkeypatch.setitem(sys.modules, "anthropic", mock)
    result = find_entity_by_llm(ent_db, "Totally New Company")

    assert result is None


def test_find_entity_by_llm_api_error(ent_db, monkeypatch):
    """Returns None gracefully on API error."""
    import sys
    from unittest.mock import MagicMock

    from komptine.entities import find_entity_by_llm

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("KOMPTINE_ENTITY_LLM", "anthropic")
    create_entity(ent_db, "Theta SA")

    mock_module = MagicMock()
    mock_module.Anthropic.side_effect = RuntimeError("API down")
    monkeypatch.setitem(sys.modules, "anthropic", mock_module)
    result = find_entity_by_llm(ent_db, "Theta Group")

    assert result is None


def test_find_entity_by_llm_invalid_entity_id(ent_db, monkeypatch):
    """Returns None when LLM returns an entity_id that doesn't exist."""
    import json
    import sys

    from komptine.entities import find_entity_by_llm

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("KOMPTINE_ENTITY_LLM", "anthropic")
    create_entity(ent_db, "Theta SA")

    mock = _mock_llm_response(json.dumps({"match": True, "entity_id": 99999}))
    monkeypatch.setitem(sys.modules, "anthropic", mock)
    result = find_entity_by_llm(ent_db, "Some Company")

    assert result is None


def test_find_entity_by_llm_markdown_json(ent_db, monkeypatch):
    """Handles LLM response wrapped in markdown code block."""
    import sys

    from komptine.entities import find_entity_by_llm

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("KOMPTINE_ENTITY_LLM", "anthropic")
    e = create_entity(ent_db, "Theta SA")

    wrapped = '```json\n{"match": true, "entity_id": ' + str(e.id) + "}\n```"
    mock = _mock_llm_response(wrapped)
    monkeypatch.setitem(sys.modules, "anthropic", mock)
    result = find_entity_by_llm(ent_db, "Theta Group")

    assert result is not None
    assert result.id == e.id


def test_resolve_or_create_with_llm_fallback(ent_db, monkeypatch):
    """LLM fallback matches before creating a new entity."""
    import json
    import sys

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("KOMPTINE_ENTITY_LLM", "anthropic")
    e = create_entity(ent_db, "Theta SA", vat_number=THETA_VAT)

    mock = _mock_llm_response(json.dumps({"match": True, "entity_id": e.id}))
    monkeypatch.setitem(sys.modules, "anthropic", mock)
    found, created = resolve_or_create_entity(
        ent_db,
        "Theta Group NV",
        use_llm_fallback=True,
        role="supplier",
    )

    assert found.id == e.id
    assert created is False
    alias = find_entity_by_alias(ent_db, "Theta Group NV")
    assert alias is not None
    assert alias.id == e.id


def test_resolve_or_create_llm_fallback_no_match_creates(ent_db, monkeypatch):
    """When LLM finds no match, a new entity is created."""
    import json
    import sys

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("KOMPTINE_ENTITY_LLM", "anthropic")
    create_entity(ent_db, "Theta SA")

    mock = _mock_llm_response(json.dumps({"match": False}))
    monkeypatch.setitem(sys.modules, "anthropic", mock)
    found, created = resolve_or_create_entity(
        ent_db,
        "Brand New Corp",
        use_llm_fallback=True,
        role="supplier",
    )

    assert created is True
    assert found.name == "Brand New Corp"


def test_resolve_or_create_llm_disabled_by_default(ent_db, monkeypatch):
    """Without use_llm_fallback, LLM is never called."""
    from unittest.mock import patch

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("KOMPTINE_ENTITY_LLM", "anthropic")
    create_entity(ent_db, "Theta SA")

    with patch("komptine.entities.find_entity_by_llm") as mock_llm:
        found, created = resolve_or_create_entity(
            ent_db,
            "Brand New Corp",
            role="supplier",
        )

    mock_llm.assert_not_called()
    assert created is True


def test_add_alias_crossentity_raises_not_dberror(ent_db):
    """An alias already owned by another entity must raise ValidationError (which
    _ensure_alias suppresses), never a raw DB/stream error."""
    from komptine.entities import _ensure_alias, add_alias, create_entity, find_entity_by_alias
    from komptine.exceptions import ValidationError

    a = create_entity(ent_db, "Alpha SA")
    b = create_entity(ent_db, "Beta SA")
    add_alias(ent_db, a.id, "Shared Name", source="document")
    with pytest.raises(ValidationError, match="already exists"):
        add_alias(ent_db, b.id, "Shared Name", source="document")
    # _ensure_alias swallows it and leaves the alias with its original owner
    _ensure_alias(ent_db, b.id, "Shared Name")
    assert find_entity_by_alias(ent_db, "Shared Name").id == a.id


def test_ubl_batch_entity_llm_needs_a_model_named(monkeypatch):
    """Off by default: the flag alone sends nothing, and says what to set."""
    from click.testing import CliRunner

    from komptine.cli import main

    monkeypatch.delenv("KOMPTINE_ENTITY_LLM", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")  # a key alone is no consent
    result = CliRunner().invoke(main, ["import", "ubl-batch", "--apply", "--entity-llm"])
    assert result.exit_code != 0
    assert "KOMPTINE_ENTITY_LLM" in result.output


def test_entity_llm_backend_selector(monkeypatch):
    """Off unless asked: a key alone is no consent, and an unknown value is refused."""
    from komptine.entities import _resolve_entity_llm_backend

    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.delenv("KOMPTINE_ENTITY_LLM", raising=False)
    assert _resolve_entity_llm_backend(None) is None
    assert _resolve_entity_llm_backend("off") is None
    monkeypatch.setenv("KOMPTINE_ENTITY_LLM", "anthropic")
    assert _resolve_entity_llm_backend(None) == "anthropic"
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert _resolve_entity_llm_backend(None) is None
    with pytest.raises(ValidationError, match="off or anthropic"):
        _resolve_entity_llm_backend("other")
