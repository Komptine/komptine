"""Tests for counterparty rules."""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.entities import add_alias, create_entity
from komptine.exceptions import AccountNotFoundError, ValidationError
from komptine.matching import (
    add_rule,
    auto_book_bank_to_account,
    book_bank_transaction,
    bulk_rebook,
    get_rule_for_entity,
    list_rules,
    maybe_create_rule,
    remove_rule,
)


@pytest.fixture
def _rules_setup(db_conn):
    """DB with accounts, periods, entities, and bank transactions for rules tests."""
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "6190", "Téléphone", "expense")
    add_account(db_conn, "700", "Ventes", "income")
    add_account(db_conn, "411", "TVA à récupérer", "asset")
    add_account(db_conn, "451", "TVA à payer", "liability")

    epsilon = create_entity(db_conn, "Epsilon")
    add_alias(db_conn, epsilon.id, "Epsilon BV", "manual")
    delta_machines = create_entity(db_conn, "Delta Machines")
    add_alias(db_conn, delta_machines.id, "Delta Machines", "manual")

    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )

    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, entity_id, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-01-15",
            "2025-01-15",
            "-87.63",
            "Epsilon BV",
            "REF001",
            "b1",
            epsilon.id,
            "550",
        ),
    )
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, entity_id, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-02-01",
            "2025-02-01",
            "-450.00",
            "Delta Machines",
            "REF002",
            "b1",
            delta_machines.id,
            "550",
        ),
    )
    db_conn.commit()

    return db_conn, epsilon, delta_machines


@pytest.fixture
def conn(_rules_setup):
    return _rules_setup[0]


@pytest.fixture
def epsilon(_rules_setup):
    return _rules_setup[1]


@pytest.fixture
def delta_machines(_rules_setup):
    return _rules_setup[2]


# --- CRUD ---


def test_add_rule(conn, epsilon):
    rule = add_rule(conn, epsilon.id, "6190", description="Internet subscription")
    assert rule.id is not None
    assert rule.entity_id == epsilon.id
    assert rule.entity_name == "Epsilon"
    assert rule.default_account_code == "6190"


def test_add_rule_invalid_account(conn, epsilon):
    with pytest.raises(AccountNotFoundError):
        add_rule(conn, epsilon.id, "9999")


def test_add_rule_invalid_entity(conn):
    with pytest.raises(ValidationError, match="not found"):
        add_rule(conn, 99999, "6190")


def test_list_rules(conn, epsilon, delta_machines):
    add_rule(conn, epsilon.id, "6190")
    add_rule(conn, delta_machines.id, "6110")
    rules = list_rules(conn)
    assert len(rules) == 2


def test_list_rules_empty(conn):
    assert list_rules(conn) == []


def test_remove_rule(conn, epsilon):
    rule = add_rule(conn, epsilon.id, "6190")
    remove_rule(conn, rule.id)
    assert list_rules(conn) == []


def test_remove_rule_not_found(conn):
    with pytest.raises(ValidationError, match="not found"):
        remove_rule(conn, 9999)


# --- Entity rule resolution ---


def test_get_rule_for_entity(conn, epsilon):
    add_rule(conn, epsilon.id, "6190")
    result = get_rule_for_entity(conn, epsilon.id)
    assert result is not None
    assert result.default_account_code == "6190"


def test_get_rule_for_entity_no_match(conn):
    assert get_rule_for_entity(conn, 99999) is None


# --- maybe_create_rule ---


def test_maybe_create_rule_creates_rule(conn, epsilon):
    """Booking a tx with an entity and no rule should auto-create a rule."""
    book_bank_transaction(conn, 1, "6190")
    rule = maybe_create_rule(conn, 1, "6190")
    assert rule is not None
    assert rule.entity_id == epsilon.id
    assert rule.default_account_code == "6190"
    assert get_rule_for_entity(conn, epsilon.id) is not None


def test_maybe_create_rule_skips_when_rule_exists(conn, epsilon):
    """Should not create a duplicate rule if one already exists."""
    add_rule(conn, epsilon.id, "6110")
    result = maybe_create_rule(conn, 1, "6190")
    assert result is None
    # Original rule unchanged
    assert get_rule_for_entity(conn, epsilon.id).default_account_code == "6110"


def test_maybe_create_rule_skips_when_no_entity(conn):
    """Tx without entity_id should not create a rule."""
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-03-01", "2025-03-01", "-50.00", "Unknown Co", "REF099", "b2", "550"),
    )
    conn.commit()
    tx_id = conn.execute("SELECT id FROM bank_transactions WHERE bank_ref = 'REF099'").fetchone()[
        "id"
    ]
    result = maybe_create_rule(conn, tx_id, "6190")
    assert result is None


def test_maybe_create_rule_skips_category_rule(conn, epsilon):
    """If entity is covered by a category rule, don't create a direct rule."""
    conn.execute("UPDATE entities SET category = 'telecom' WHERE id = ?", (epsilon.id,))
    conn.commit()
    add_rule(conn, category="telecom", account_code="6190")
    result = maybe_create_rule(conn, 1, "6110")
    assert result is None


# --- auto_book_bank_to_account ---


def test_auto_book_bank_to_account_with_rules(conn, epsilon):
    add_rule(conn, epsilon.id, "6190", description="Internet")
    result = auto_book_bank_to_account(conn)
    assert len(result.booked) == 1
    assert result.booked[0].bank_tx_id == 1


def test_auto_book_bank_to_account_dry_run(conn, epsilon):
    add_rule(conn, epsilon.id, "6190")
    result = auto_book_bank_to_account(conn, dry_run=True)
    assert len(result.booked) == 1

    entries = conn.execute("SELECT COUNT(*) as cnt FROM journal_entries").fetchone()["cnt"]
    assert entries == 0


def test_auto_book_bank_to_account_multiple_rules(conn, epsilon, delta_machines):
    add_rule(conn, epsilon.id, "6190")
    add_rule(conn, delta_machines.id, "6110")
    result = auto_book_bank_to_account(conn)
    assert len(result.booked) == 2


def test_auto_book_bank_to_account_no_matching_rules(conn):
    telecom = create_entity(conn, "Exemple Telecom")
    add_rule(conn, telecom.id, "6190")
    result = auto_book_bank_to_account(conn)
    assert len(result.booked) == 0
    assert result.no_rule_match >= 1


def test_auto_book_bank_to_account_idempotent(conn, epsilon):
    add_rule(conn, epsilon.id, "6190")
    auto_book_bank_to_account(conn)
    result = auto_book_bank_to_account(conn)
    assert len(result.booked) == 0


def test_auto_book_rolls_back_on_failure(conn, epsilon, delta_machines, monkeypatch):
    """If any booking fails, the entire batch rolls back."""
    add_rule(conn, epsilon.id, "6190")
    add_rule(conn, delta_machines.id, "6110")
    original_book = book_bank_transaction
    call_count = 0

    def _failing_book(c, tx_id, *a, **kw):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("simulated failure on second booking")
        return original_book(c, tx_id, *a, **kw)

    monkeypatch.setattr("komptine.matching.book_bank_transaction", _failing_book)
    with pytest.raises(RuntimeError, match="simulated failure"):
        auto_book_bank_to_account(conn)

    entries = conn.execute("SELECT COUNT(*) as cnt FROM journal_entries").fetchone()["cnt"]
    assert entries == 0


def test_auto_book_rejects_unmapped_counterparties(conn, epsilon):
    """Auto-book refuses to run when unbooked txs have unmapped counterparties."""
    add_rule(conn, epsilon.id, "6190")
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES ('BE123', '2025-03-01', '2025-03-01', '-50.00', "
        "'Unknown Corp', 'REF_UNMAPPED', 'b1', '550')"
    )
    conn.commit()
    with pytest.raises(ValidationError, match="unmapped counterparties"):
        auto_book_bank_to_account(conn)


def test_auto_book_bank_to_account_matches_free_comm(conn):
    acme = create_entity(conn, "Acme Corp")
    add_alias(conn, acme.id, "Acme Corp", "manual")
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, free_comm, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE123', '2025-03-01', '2025-03-01', '-50.00', "
        "'Payment for Acme Corp services', 'REF003', 'b1', '550', ?)",
        (acme.id,),
    )
    conn.commit()
    add_rule(conn, acme.id, "6190")
    result = auto_book_bank_to_account(conn)
    assert any(b.description.startswith("TX #") and "6190" in b.description for b in result.booked)


# --- Direction-aware rules ---


def test_add_rule_with_direction(conn):
    add_account(conn, "615", "Services et biens divers", "expense")
    add_account(conn, "7440", "Produits locatifs", "income")
    tenant = create_entity(conn, "Exemple")
    rule = add_rule(
        conn,
        tenant.id,
        "615",
        account_code_incoming="7440",
        account_code_outgoing="615",
        description="Rent in, subcontractor out",
    )
    assert rule.account_code_incoming == "7440"
    assert rule.account_code_outgoing == "615"


def test_resolve_incoming(conn):
    add_account(conn, "615", "Services et biens divers", "expense")
    add_account(conn, "7440", "Produits locatifs", "income")
    tenant = create_entity(conn, "Exemple")
    rule = add_rule(
        conn,
        tenant.id,
        "615",
        account_code_incoming="7440",
        account_code_outgoing="615",
    )
    code = rule.resolve(Decimal("100"))
    assert code == "7440"


def test_resolve_outgoing(conn):
    add_account(conn, "615", "Services et biens divers", "expense")
    tenant = create_entity(conn, "Exemple")
    rule = add_rule(
        conn,
        tenant.id,
        "615",
        account_code_outgoing="615",
    )
    code = rule.resolve(Decimal("-50"))
    assert code == "615"


def test_resolve_fallback_to_default(conn, epsilon):
    rule = add_rule(conn, epsilon.id, "6190")
    code = rule.resolve(Decimal("100"))
    assert code == "6190"


def test_auto_book_bank_to_account_direction_aware(conn):
    add_account(conn, "615", "Services et biens divers", "expense")
    add_account(conn, "7440", "Produits locatifs", "income")
    tenant = create_entity(conn, "Exemple")
    add_alias(conn, tenant.id, "Jean Exemple", "manual")
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, entity_id, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-01",
            "2025-03-01",
            "200.00",
            "Jean Exemple",
            "REF003",
            "b1",
            tenant.id,
            "550",
        ),
    )
    conn.commit()

    add_rule(
        conn,
        tenant.id,
        "615",
        account_code_incoming="7440",
        account_code_outgoing="615",
    )

    result = auto_book_bank_to_account(conn)
    tenant_bookings = [b.description for b in result.booked if "Exemple" in b.description]
    assert len(tenant_bookings) == 1
    assert "7440" in tenant_bookings[0]


def test_list_rules_with_direction(conn, epsilon):
    add_account(conn, "7440", "Produits locatifs", "income")
    add_rule(
        conn,
        epsilon.id,
        "6190",
        account_code_incoming="7440",
    )
    rules = list_rules(conn)
    assert len(rules) == 1
    assert rules[0].account_code_incoming == "7440"
    assert rules[0].account_code_outgoing is None


# --- Bulk rebook ---


def test_bulk_rebook(conn, epsilon, delta_machines):
    add_rule(conn, epsilon.id, "6190")
    add_rule(conn, delta_machines.id, "6110")
    auto_book_bank_to_account(conn)

    results = bulk_rebook(conn, "6190", "700")
    assert len(results) == 1
    assert results[0].old_account == "6190"
    assert results[0].new_account == "700"

    line = conn.execute(
        "SELECT account_code FROM journal_entry_lines "
        "WHERE entry_id = ? AND account_code NOT LIKE '5%'",
        (results[0].new_entry_id,),
    ).fetchone()
    assert line["account_code"] == "700"


def test_bulk_rebook_with_pattern(conn, epsilon, delta_machines):
    add_rule(conn, epsilon.id, "6190")
    add_rule(conn, delta_machines.id, "6190")
    auto_book_bank_to_account(conn)

    results = bulk_rebook(conn, "6190", "700", counterparty_pattern="Epsilon")
    assert len(results) == 1
    assert results[0].counterparty == "Epsilon BV"


def test_bulk_rebook_dry_run(conn, epsilon):
    add_rule(conn, epsilon.id, "6190")
    auto_book_bank_to_account(conn)

    results = bulk_rebook(conn, "6190", "700", dry_run=True)
    assert len(results) == 1
    assert results[0].new_entry_id == 0

    line = conn.execute(
        "SELECT account_code FROM journal_entry_lines WHERE account_code = '6190'"
    ).fetchone()
    assert line is not None


# --- Category rules ---


@pytest.fixture
def _category_setup(db_conn):
    """DB with accounts, entities (with categories), and bank transactions."""
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6120", "Fournitures", "expense")
    add_account(db_conn, "6190", "Téléphone", "expense")
    add_account(db_conn, "700", "Ventes", "income")

    shop_a = create_entity(db_conn, "Shop A", category="office-supplies")
    shop_b = create_entity(db_conn, "Shop B", category="office-supplies")
    epsilon = create_entity(db_conn, "Epsilon")
    add_alias(db_conn, epsilon.id, "Epsilon BV", "manual")

    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )

    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, entity_id, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-10", "2025-01-10", "-25.00", "Shop A", "REFA", "b1", shop_a.id, "550"),
    )
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, entity_id, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-11", "2025-01-11", "-15.00", "Shop B", "REFB", "b1", shop_b.id, "550"),
    )
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, entity_id, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-01-12",
            "2025-01-12",
            "-60.00",
            "Epsilon BV",
            "REFC",
            "b1",
            epsilon.id,
            "550",
        ),
    )
    db_conn.commit()

    return db_conn, shop_a, shop_b, epsilon


def test_add_category_rule(_category_setup):
    conn, shop_a, shop_b, epsilon = _category_setup
    rule = add_rule(
        conn, category="office-supplies", account_code="6120", description="Office supplies"
    )
    assert rule.id is not None
    assert rule.entity_id is None
    assert rule.category == "office-supplies"
    assert rule.default_account_code == "6120"


def test_add_rule_requires_entity_or_category(_category_setup):
    conn = _category_setup[0]
    with pytest.raises(ValidationError, match="Either entity_id or category"):
        add_rule(conn, account_code="6120")


def test_add_rule_rejects_both_entity_and_category(_category_setup):
    conn, shop_a, _, _ = _category_setup
    with pytest.raises(ValidationError, match="Cannot set both"):
        add_rule(conn, entity_id=shop_a.id, category="office-supplies", account_code="6120")


def test_list_rules_includes_category_rules(_category_setup):
    conn, shop_a, _, epsilon = _category_setup
    add_rule(conn, entity_id=epsilon.id, account_code="6190")
    add_rule(conn, category="office-supplies", account_code="6120")
    rules = list_rules(conn)
    assert len(rules) == 2
    cat_rules = [r for r in rules if r.category]
    assert len(cat_rules) == 1
    assert cat_rules[0].category == "office-supplies"


def test_get_rule_for_entity_falls_back_to_category(_category_setup):
    """Entity without a direct rule uses its category rule."""
    conn, shop_a, shop_b, _ = _category_setup
    add_rule(conn, category="office-supplies", account_code="6120")
    rule = get_rule_for_entity(conn, shop_a.id)
    assert rule is not None
    assert rule.default_account_code == "6120"
    assert rule.category == "office-supplies"


def test_entity_rule_takes_priority_over_category(_category_setup):
    """Direct entity rule wins over category rule."""
    conn, shop_a, _, _ = _category_setup
    add_rule(conn, category="office-supplies", account_code="6120")
    add_rule(conn, entity_id=shop_a.id, account_code="6190")
    rule = get_rule_for_entity(conn, shop_a.id)
    assert rule.default_account_code == "6190"


def test_auto_book_with_category_rule(_category_setup):
    """Auto-book uses category rule when no entity rule exists."""
    conn, shop_a, shop_b, epsilon = _category_setup
    add_rule(conn, category="office-supplies", account_code="6120")
    add_rule(conn, entity_id=epsilon.id, account_code="6190")
    result = auto_book_bank_to_account(conn)
    assert len(result.booked) == 3
    booked_accounts = {b.bank_tx_id: b.description for b in result.booked}
    assert "6120" in booked_accounts[1]  # Shop A → category rule
    assert "6120" in booked_accounts[2]  # Shop B → category rule
    assert "6190" in booked_accounts[3]  # Epsilon → entity rule


def test_auto_book_entity_rule_overrides_category(_category_setup):
    """Entity-specific rule overrides category rule in auto-book."""
    conn, shop_a, shop_b, _ = _category_setup
    add_rule(conn, category="office-supplies", account_code="6120")
    add_rule(conn, entity_id=shop_a.id, account_code="6190")
    result = auto_book_bank_to_account(conn)
    booked_accounts = {b.bank_tx_id: b.description for b in result.booked}
    assert "6190" in booked_accounts[1]  # Shop A → entity rule (override)
    assert "6120" in booked_accounts[2]  # Shop B → category rule


def test_no_category_no_fallback(_category_setup):
    """Entity without a category gets no category fallback."""
    conn, _, _, epsilon = _category_setup
    add_rule(conn, category="office-supplies", account_code="6120")
    rule = get_rule_for_entity(conn, epsilon.id)
    assert rule is None


@pytest.mark.parametrize(
    ("text", "matches"),
    [("Alpha Supply", True), ("ALPHA SUPPLY", True), ("Other supplier", False), ("", False)],
)
def test_auto_book_matches_rule_alias_text(conn, text, matches):
    """A mapped counterparty without a rule can use another rule's alias text."""
    supplier = create_entity(conn, "Alpha NV")
    add_alias(conn, supplier.id, "Alpha Supply", "manual")
    add_rule(conn, supplier.id, "6190")
    conn.execute(
        "UPDATE bank_transactions SET counterparty_name = ?, free_comm = NULL WHERE id = 1",
        (text,),
    )
    conn.commit()
    result = auto_book_bank_to_account(conn, dry_run=True)
    assert bool(result.booked) is matches
    if matches:
        (booking,) = result.booked
        assert booking.bank_tx_id == 1
        assert booking.account_code == "6190"
        assert booking.match_source == "text_rule"
