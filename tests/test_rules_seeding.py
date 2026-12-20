"""Tests for seed_rules_from_history and the rules seed/audit CLI."""

from __future__ import annotations

import sqlite3

import pytest
from click.testing import CliRunner

from komptine.accounts import add_account
from komptine.cli import main
from komptine.db import init_db
from komptine.entities import create_entity
from komptine.matching import (
    add_rule,
    auto_book_bank_to_account,
    book_bank_transaction,
    list_rules,
    seed_rules_from_history,
)


def _seed_accounts(conn):
    add_account(conn, "550", "Banque", "asset")
    add_account(conn, "580", "Virements internes", "asset")
    add_account(conn, "6110", "Entretien", "expense")
    add_account(conn, "6190", "Téléphone", "expense")
    add_account(conn, "615", "Services et biens divers", "expense")
    add_account(conn, "700", "Ventes", "income")
    conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    conn.commit()


def _add_tx(conn, amount, entity_id, ref, tx_date="2024-06-15", counterparty="Some CP"):
    cursor = conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, entity_id, account_code) "
        "VALUES ('BE123', ?, ?, ?, ?, ?, 'b1', ?, '550')",
        (tx_date, tx_date, amount, counterparty, ref, entity_id),
    )
    conn.commit()
    return cursor.lastrowid


def _book_txs(conn, entity_id, account_code, amounts, prefix, tx_date="2024-06-15"):
    """Insert and book one bank tx per amount; returns the tx ids."""
    tx_ids = []
    for i, amount in enumerate(amounts):
        tx_id = _add_tx(conn, amount, entity_id, f"{prefix}{i}", tx_date=tx_date)
        book_bank_transaction(conn, tx_id, account_code)
        tx_ids.append(tx_id)
    return tx_ids


@pytest.fixture
def conn(db_conn):
    _seed_accounts(db_conn)
    return db_conn


# --- Proposals: thresholds ---


def test_proposes_dominant_outgoing_account(conn):
    telenet = create_entity(conn, "Telenet")
    _book_txs(conn, telenet.id, "6190", ["-50.00", "-60.00", "-70.00"], "T")

    proposals = seed_rules_from_history(conn, 2024)
    assert len(proposals) == 1
    p = proposals[0]
    assert p["entity_id"] == telenet.id
    assert p["entity_name"] == "Telenet"
    assert p["direction"] == "outgoing"
    assert p["account_code"] == "6190"
    assert p["tx_count"] == 3
    assert p["purity"] == 1.0
    assert p["action"] == "create"
    # Dry-run by default: nothing created
    assert list_rules(conn) == []


def test_min_count_blocks_single_tx(conn):
    telenet = create_entity(conn, "Telenet")
    _book_txs(conn, telenet.id, "6190", ["-50.00"], "T")

    proposals = seed_rules_from_history(conn, 2024, min_count=2)
    assert proposals[0]["action"] == "skip_low_count"

    proposals = seed_rules_from_history(conn, 2024, min_count=1)
    assert proposals[0]["action"] == "create"


def test_min_purity_blocks_impure_history(conn):
    telenet = create_entity(conn, "Telenet")
    _book_txs(conn, telenet.id, "6190", ["-50.00", "-60.00"], "T")
    _book_txs(conn, telenet.id, "6110", ["-10.00"], "U")

    proposals = seed_rules_from_history(conn, 2024, min_purity=0.9)
    assert len(proposals) == 1
    p = proposals[0]
    assert p["account_code"] == "6190"  # dominant
    assert p["tx_count"] == 2
    assert abs(p["purity"] - 2 / 3) < 1e-9
    assert p["action"] == "skip_impure"

    proposals = seed_rules_from_history(conn, 2024, min_purity=0.6)
    assert proposals[0]["action"] == "create"


def test_only_target_year_considered(conn):
    telenet = create_entity(conn, "Telenet")
    _book_txs(conn, telenet.id, "6190", ["-50.00", "-60.00"], "T", tx_date="2023-06-15")

    assert seed_rules_from_history(conn, 2024) == []


# --- Existing rules are never overwritten ---


def test_existing_entity_rule_never_overwritten(conn):
    telenet = create_entity(conn, "Telenet")
    _book_txs(conn, telenet.id, "6190", ["-50.00", "-60.00"], "T")
    add_rule(conn, telenet.id, "6110", description="manual")

    proposals = seed_rules_from_history(conn, 2024, apply=True)
    assert len(proposals) == 1
    assert proposals[0]["action"] == "skip_existing"

    rules = list_rules(conn)
    assert len(rules) == 1
    assert rules[0].default_account_code == "6110"
    assert rules[0].description == "manual"


def test_existing_category_rule_blocks_entity_seed(conn):
    shop = create_entity(conn, "Shop A", category="office-supplies")
    _book_txs(conn, shop.id, "6190", ["-25.00", "-35.00"], "S")
    add_rule(conn, category="office-supplies", account_code="6110")

    proposals = seed_rules_from_history(conn, 2024, apply=True)
    assert proposals[0]["action"] == "skip_existing"
    assert len(list_rules(conn)) == 1  # only the category rule


# --- Apply + auto_book integration ---


def test_apply_creates_rule_used_by_auto_book(conn):
    telenet = create_entity(conn, "Telenet")
    _book_txs(conn, telenet.id, "6190", ["-50.00", "-60.00", "-70.00"], "T")

    proposals = seed_rules_from_history(conn, 2024, apply=True)
    assert proposals[0]["action"] == "create"
    assert "rule_id" in proposals[0]

    rules = list_rules(conn)
    assert len(rules) == 1
    assert rules[0].entity_id == telenet.id
    assert rules[0].default_account_code == "6190"
    assert rules[0].id == proposals[0]["rule_id"]

    # A new 2025 tx for the same entity auto-books to the seeded account
    new_tx = _add_tx(conn, "-88.00", telenet.id, "NEW1", tx_date="2025-03-01")
    result = auto_book_bank_to_account(conn)
    assert [b.bank_tx_id for b in result.booked] == [new_tx]

    line = conn.execute(
        "SELECT jel.account_code FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE je.bank_transaction_id = ? AND jel.account_code NOT LIKE '55%'",
        (new_tx,),
    ).fetchone()
    assert line["account_code"] == "6190"


def test_apply_is_idempotent(conn):
    telenet = create_entity(conn, "Telenet")
    _book_txs(conn, telenet.id, "6190", ["-50.00", "-60.00"], "T")

    seed_rules_from_history(conn, 2024, apply=True)
    proposals = seed_rules_from_history(conn, 2024, apply=True)
    assert proposals[0]["action"] == "skip_existing"
    assert len(list_rules(conn)) == 1


# --- Direction mapping ---


def test_both_directions_different_accounts(conn):
    tenant = create_entity(conn, "Exemple")
    _book_txs(conn, tenant.id, "615", ["-100.00", "-200.00", "-300.00"], "O")
    _book_txs(conn, tenant.id, "700", ["150.00", "250.00"], "I")

    proposals = seed_rules_from_history(conn, 2024, apply=True)
    by_dir = {p["direction"]: p for p in proposals}
    assert by_dir["outgoing"]["action"] == "create"
    assert by_dir["outgoing"]["account_code"] == "615"
    assert by_dir["incoming"]["action"] == "create"
    assert by_dir["incoming"]["account_code"] == "700"

    rules = list_rules(conn)
    assert len(rules) == 1
    rule = rules[0]
    assert rule.account_code_outgoing == "615"
    assert rule.account_code_incoming == "700"
    assert rule.default_account_code == "615"  # busier direction


def test_both_directions_same_account_single_default(conn):
    entity = create_entity(conn, "Refundable")
    _book_txs(conn, entity.id, "6190", ["-50.00", "-60.00"], "O")
    _book_txs(conn, entity.id, "6190", ["10.00", "20.00"], "I")  # refunds

    seed_rules_from_history(conn, 2024, apply=True)
    rules = list_rules(conn)
    assert len(rules) == 1
    assert rules[0].default_account_code == "6190"
    assert rules[0].account_code_incoming is None
    assert rules[0].account_code_outgoing is None


def test_one_qualifying_direction_pins_directional_code(conn):
    """Mixed activity where only outgoing qualifies pins the outgoing code."""
    entity = create_entity(conn, "Mixed")
    _book_txs(conn, entity.id, "615", ["-100.00", "-200.00", "-300.00"], "O")
    _book_txs(conn, entity.id, "700", ["10.00"], "I")  # below min_count

    proposals = seed_rules_from_history(conn, 2024, apply=True)
    by_dir = {p["direction"]: p for p in proposals}
    assert by_dir["outgoing"]["action"] == "create"
    assert by_dir["incoming"]["action"] == "skip_low_count"

    rules = list_rules(conn)
    assert len(rules) == 1
    assert rules[0].default_account_code == "615"
    assert rules[0].account_code_outgoing == "615"
    assert rules[0].account_code_incoming is None


# --- Exclusions ---


def test_intermediary_entity_skipped(conn):
    inter = create_entity(conn, "Payment Provider")
    conn.execute("UPDATE entities SET is_intermediary = 1 WHERE id = ?", (inter.id,))
    conn.commit()
    _book_txs(conn, inter.id, "6190", ["-50.00", "-60.00"], "P")

    assert seed_rules_from_history(conn, 2024) == []


def test_own_entity_skipped(conn):
    own = create_entity(conn, "Own Co", entity_type="other")
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('own_entity_id', ?)",
        (str(own.id),),
    )
    conn.commit()
    _book_txs(conn, own.id, "580", ["-500.00", "-600.00"], "W")

    assert seed_rules_from_history(conn, 2024) == []


def test_transfer_accounts_carry_no_signal(conn):
    """55x/58x bookings are excluded from dominance and purity."""
    entity = create_entity(conn, "Sweeper")
    _book_txs(conn, entity.id, "580", ["-500.00"] * 5, "X")
    _book_txs(conn, entity.id, "6190", ["-50.00", "-60.00"], "Y")

    proposals = seed_rules_from_history(conn, 2024)
    assert len(proposals) == 1
    p = proposals[0]
    assert p["account_code"] == "6190"
    assert p["tx_count"] == 2
    assert p["purity"] == 1.0  # 580 txs not counted against purity
    assert p["action"] == "create"


def test_transfer_only_entity_has_no_proposals(conn):
    entity = create_entity(conn, "Transfer Only")
    _book_txs(conn, entity.id, "580", ["-500.00", "-600.00"], "Z")

    assert seed_rules_from_history(conn, 2024) == []


# --- Category proposals ---


def test_category_proposal_pools_member_bookings(conn):
    shop_a = create_entity(conn, "Shop A", category="office-supplies")
    shop_b = create_entity(conn, "Shop B", category="office-supplies")
    _book_txs(conn, shop_a.id, "6110", ["-25.00", "-35.00"], "A")
    _book_txs(conn, shop_b.id, "6110", ["-15.00", "-45.00"], "B")

    proposals = seed_rules_from_history(conn, 2024, categories=True)
    cat_rows = [p for p in proposals if p["category"] is not None]
    assert len(cat_rows) == 1
    p = cat_rows[0]
    assert p["entity_id"] is None
    assert p["category"] == "office-supplies"
    assert p["direction"] == "all"
    assert p["account_code"] == "6110"
    assert p["tx_count"] == 4
    assert p["purity"] == 1.0
    assert p["action"] == "create"


def test_category_proposal_apply_creates_category_rule(conn):
    shop_a = create_entity(conn, "Shop A", category="office-supplies")
    shop_b = create_entity(conn, "Shop B", category="office-supplies")
    _book_txs(conn, shop_a.id, "6110", ["-25.00", "-35.00"], "A")
    _book_txs(conn, shop_b.id, "6110", ["-15.00", "-45.00"], "B")

    proposals = seed_rules_from_history(conn, 2024, apply=True, categories=True)
    cat_rows = [p for p in proposals if p["category"] is not None]
    assert cat_rows[0]["action"] == "create"
    assert "rule_id" in cat_rows[0]

    cat_rules = [r for r in list_rules(conn) if r.category]
    assert len(cat_rules) == 1
    assert cat_rules[0].category == "office-supplies"
    assert cat_rules[0].default_account_code == "6110"


def test_category_impure_pool_skipped(conn):
    shop_a = create_entity(conn, "Shop A", category="office-supplies")
    shop_b = create_entity(conn, "Shop B", category="office-supplies")
    _book_txs(conn, shop_a.id, "6110", ["-25.00", "-35.00"], "A")
    _book_txs(conn, shop_b.id, "6190", ["-15.00", "-45.00"], "B")

    proposals = seed_rules_from_history(conn, 2024, categories=True)
    cat_rows = [p for p in proposals if p["category"] is not None]
    assert cat_rows[0]["action"] == "skip_impure"
    assert cat_rows[0]["purity"] == 0.5


def test_category_existing_rule_skipped(conn):
    shop_a = create_entity(conn, "Shop A", category="office-supplies")
    _book_txs(conn, shop_a.id, "6110", ["-25.00", "-35.00"], "A")
    add_rule(conn, category="office-supplies", account_code="6190")

    proposals = seed_rules_from_history(conn, 2024, apply=True, categories=True)
    cat_rows = [p for p in proposals if p["category"] is not None]
    assert cat_rows[0]["action"] == "skip_existing"
    cat_rules = [r for r in list_rules(conn) if r.category]
    assert len(cat_rules) == 1
    assert cat_rules[0].default_account_code == "6190"  # untouched


def test_no_category_rows_without_flag(conn):
    shop_a = create_entity(conn, "Shop A", category="office-supplies")
    _book_txs(conn, shop_a.id, "6110", ["-25.00", "-35.00"], "A")

    proposals = seed_rules_from_history(conn, 2024)
    assert all(p["category"] is None for p in proposals)


# --- CLI ---


@pytest.fixture
def cli_db(tmp_path, monkeypatch):
    """File-backed SQLite DB reachable through the CLI's get_connection."""
    db_file = tmp_path / "cli.db"

    def _connect(*_args, **_kwargs):
        c = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c

    seed = _connect()
    init_db(seed)
    _seed_accounts(seed)
    telenet = create_entity(seed, "Telenet")
    _book_txs(seed, telenet.id, "6190", ["-50.00", "-60.00", "-70.00"], "T")
    seed.close()

    monkeypatch.setattr("komptine.cli.get_connection", _connect)
    return _connect


def test_cli_seed_dry_run_creates_nothing(cli_db):
    result = CliRunner().invoke(main, ["rules", "seed-from-history", "--year", "2024"])
    assert result.exit_code == 0, result.output
    assert "Telenet" in result.output
    assert "6190" in result.output
    assert "Dry-run: no rules created" in result.output

    check = cli_db()
    count = check.execute("SELECT COUNT(*) AS n FROM counterparty_rules").fetchone()["n"]
    check.close()
    assert count == 0


def test_cli_seed_apply_creates_rules(cli_db):
    result = CliRunner().invoke(main, ["rules", "seed-from-history", "--year", "2024", "--apply"])
    assert result.exit_code == 0, result.output
    assert "Created 1 rule(s)." in result.output

    check = cli_db()
    row = check.execute(
        "SELECT default_account_code, description FROM counterparty_rules"
    ).fetchone()
    check.close()
    assert row["default_account_code"] == "6190"
    assert "Seeded from 2024" in row["description"]


def test_cli_seed_respects_thresholds(cli_db):
    result = CliRunner().invoke(
        main,
        ["rules", "seed-from-history", "--year", "2024", "--min-count", "5"],
    )
    assert result.exit_code == 0, result.output
    assert "skip_low_count" in result.output


def test_cli_audit_runs(cli_db):
    result = CliRunner().invoke(main, ["rules", "audit", "--year", "2024"])
    assert result.exit_code == 0, result.output
    assert "Discrepancies" in result.output
    assert "Split entities" in result.output
    assert "Unattributed" in result.output
