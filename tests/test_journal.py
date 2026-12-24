"""Tests for journal entry engine."""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.exceptions import (
    AccountInactiveError,
    AccountNotFoundError,
    EntryNotFoundError,
    UnbalancedEntryError,
    ValidationError,
    YearClosedError,
)
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    delete_journal_entry,
    detect_journal_code,
    get_journal_entry,
    list_journal_entries,
    update_journal_entry,
)

# --- Fixtures ---


@pytest.fixture
def seeded_db(db_conn):
    """DB with accounts and fiscal periods ready for journal entries."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "400", "Clients", "asset")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "411", "TVA à récupérer", "asset")
    add_account(db_conn, "451", "TVA à payer", "liability")
    add_account(db_conn, "499", "Compte d'attente", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "700", "Ventes", "income")
    return db_conn


# --- Create entry ---


def test_create_balanced_entry(seeded_db):
    entry_id = create_journal_entry(
        seeded_db,
        date="2025-01-15",
        journal_code="ACH",
        description="Purchase supplies",
        lines=[
            JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("100.00")),
        ],
    )
    assert entry_id is not None
    entry = get_journal_entry(seeded_db, entry_id)
    assert entry is not None
    assert entry.journal_code == "ACH"
    assert len(entry.lines) == 2


def test_create_entry_with_vat(seeded_db):
    """Purchase with 21% VAT: expense 100 + VAT 21 = supplier 121."""
    entry_id = create_journal_entry(
        seeded_db,
        date="2025-02-01",
        journal_code="ACH",
        description="Maintenance with VAT",
        lines=[
            JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
            JournalEntryLine("411", Decimal("21.00"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("121.00")),
        ],
    )
    entry = get_journal_entry(seeded_db, entry_id)
    total_d = sum(line.debit for line in entry.lines)
    total_c = sum(line.credit for line in entry.lines)
    assert total_d == total_c == Decimal("121.00")


def test_create_entry_unbalanced_raises(seeded_db):
    with pytest.raises(UnbalancedEntryError):
        create_journal_entry(
            seeded_db,
            date="2025-01-15",
            journal_code="ACH",
            description="Bad entry",
            lines=[
                JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("99.00")),
            ],
        )


def test_create_entry_debit_credit_both_nonzero_raises(seeded_db):
    with pytest.raises(ValidationError, match="mutually exclusive"):
        create_journal_entry(
            seeded_db,
            date="2025-01-15",
            journal_code="ACH",
            description="Bad line",
            lines=[
                JournalEntryLine("6110", Decimal("100.00"), Decimal("50.00")),
                JournalEntryLine("440", Decimal("0"), Decimal("50.00")),
            ],
        )


def test_create_entry_negative_amount_raises(seeded_db):
    with pytest.raises(ValidationError, match="non-negative"):
        create_journal_entry(
            seeded_db,
            date="2025-01-15",
            journal_code="ACH",
            description="Negative",
            lines=[
                JournalEntryLine("6110", Decimal("-100.00"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("-100.00")),
            ],
        )


def test_create_entry_account_not_found_raises(seeded_db):
    with pytest.raises(AccountNotFoundError):
        create_journal_entry(
            seeded_db,
            date="2025-01-15",
            journal_code="ACH",
            description="Bad account",
            lines=[
                JournalEntryLine("9999", Decimal("100.00"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("100.00")),
            ],
        )


def test_create_entry_inactive_account_raises(seeded_db):
    seeded_db.execute("UPDATE accounts SET is_active = 0 WHERE code = ?", ("6110",))
    with pytest.raises(AccountInactiveError):
        create_journal_entry(
            seeded_db,
            date="2025-01-15",
            journal_code="ACH",
            description="Inactive",
            lines=[
                JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("100.00")),
            ],
        )


def test_create_entry_invalid_journal_code_raises(seeded_db):
    with pytest.raises(ValidationError, match="Invalid journal_code"):
        create_journal_entry(
            seeded_db,
            date="2025-01-15",
            journal_code="INVALID",
            description="Bad code",
            lines=[
                JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("100.00")),
            ],
        )


def test_create_entry_closed_year_raises(seeded_db):
    seeded_db.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (2025, '2026-01-01T00:00:00', '{}', '{}', '[]', '[]', '{}')"
    )
    seeded_db.commit()
    with pytest.raises(YearClosedError):
        create_journal_entry(
            seeded_db,
            date="2025-01-15",
            journal_code="ACH",
            description="Closed year",
            lines=[
                JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("100.00")),
            ],
        )


def test_create_entry_empty_lines_raises(seeded_db):
    with pytest.raises(ValidationError, match="at least one line"):
        create_journal_entry(
            seeded_db,
            date="2025-01-15",
            journal_code="ACH",
            description="Empty",
            lines=[],
        )


# --- Delete (with audit log) ---


def test_delete_entry(seeded_db):
    entry_id = create_journal_entry(
        seeded_db,
        date="2025-01-15",
        journal_code="ACH",
        description="To be deleted",
        lines=[
            JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("100.00")),
        ],
    )

    delete_journal_entry(seeded_db, entry_id, "Mistake")

    # Original is gone
    assert get_journal_entry(seeded_db, entry_id) is None
    # Lines are gone
    lines_remaining = seeded_db.execute(
        "SELECT COUNT(*) FROM journal_entry_lines WHERE entry_id = ?", (entry_id,)
    ).fetchone()[0]
    assert lines_remaining == 0

    # Audit log snapshot is present
    log_row = seeded_db.execute(
        "SELECT original_entry_id, journal_code, description, reason, lines_json "
        "FROM entry_deletions WHERE original_entry_id = ?",
        (entry_id,),
    ).fetchone()
    assert log_row is not None
    assert log_row["journal_code"] == "ACH"
    assert log_row["description"] == "To be deleted"
    assert log_row["reason"] == "Mistake"
    import json as _json

    snap = _json.loads(log_row["lines_json"])
    assert len(snap) == 2
    assert snap[0]["account_code"] == "6110"
    assert snap[0]["debit"] == "100.00"


def test_delete_nonexistent_entry_raises(seeded_db):
    with pytest.raises(EntryNotFoundError):
        delete_journal_entry(seeded_db, 9999, "Not found")


def test_delete_clears_allocation_link(seeded_db):
    # Minimal allocation setup: insert a doc and a bank_tx, book via entry
    seeded_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES ('doc1','ch1','purchase_invoice','Acme','P1','2025-01-10',"
        "'100','0','100','f.pdf')"
    )
    seeded_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) "
        "VALUES ('BE','2025-01-10','2025-01-10','-100','Acme','ref1','b')"
    )
    tx_id = seeded_db.execute("SELECT last_insert_rowid()").fetchone()[0]
    entry_id = create_journal_entry(
        seeded_db,
        date="2025-01-15",
        journal_code="ACH",
        description="X",
        lines=[
            JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("100.00")),
        ],
    )
    seeded_db.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, "
        "allocated_amount, journal_entry_id) VALUES (?, ?, ?, ?)",
        (tx_id, "doc1", "100", entry_id),
    )
    seeded_db.commit()

    delete_journal_entry(seeded_db, entry_id, "undo")
    # Allocation itself remains; its journal_entry_id is cleared
    alloc = seeded_db.execute(
        "SELECT journal_entry_id FROM allocations WHERE document_id = 'doc1'"
    ).fetchone()
    assert alloc is not None
    assert alloc["journal_entry_id"] is None


# --- Update ---


def test_update_entry_changes_lines_and_metadata(seeded_db):
    """Update replaces lines and header fields, preserves entry ID."""
    entry_id = create_journal_entry(
        seeded_db,
        date="2025-01-15",
        journal_code="ACH",
        description="Original",
        lines=[
            JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("100.00")),
        ],
    )

    update_journal_entry(
        seeded_db,
        entry_id,
        date="2025-02-20",
        journal_code="OD",
        description="Updated",
        lines=[
            JournalEntryLine("700", Decimal("0"), Decimal("200.00")),
            JournalEntryLine("400", Decimal("200.00"), Decimal("0")),
        ],
    )

    entry = get_journal_entry(seeded_db, entry_id)
    assert entry.entry_date == "2025-02-20"
    assert entry.journal_code == "OD"
    assert entry.description == "Updated"
    assert len(entry.lines) == 2
    assert entry.lines[0].account_code == "700"
    assert entry.lines[0].credit == Decimal("200.00")
    assert entry.lines[1].account_code == "400"
    assert entry.lines[1].debit == Decimal("200.00")


def test_update_nonexistent_entry_raises(seeded_db):
    with pytest.raises(EntryNotFoundError):
        update_journal_entry(
            seeded_db,
            entry_id=99999,
            date="2025-01-15",
            journal_code="OD",
            description="Nope",
            lines=[
                JournalEntryLine("6110", Decimal("50.00"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("50.00")),
            ],
        )


def test_update_entry_validates_balance(seeded_db):
    """Update rejects unbalanced lines."""
    entry_id = create_journal_entry(
        seeded_db,
        date="2025-01-15",
        journal_code="OD",
        description="Balanced",
        lines=[
            JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("100.00")),
        ],
    )

    with pytest.raises(UnbalancedEntryError):
        update_journal_entry(
            seeded_db,
            entry_id,
            date="2025-01-15",
            journal_code="OD",
            description="Unbalanced",
            lines=[
                JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("50.00")),
            ],
        )


# --- List ---


def test_list_journal_entries(seeded_db):
    create_journal_entry(
        seeded_db,
        date="2025-01-10",
        journal_code="ACH",
        description="Entry 1",
        lines=[
            JournalEntryLine("6110", Decimal("50.00"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("50.00")),
        ],
    )
    create_journal_entry(
        seeded_db,
        date="2025-02-10",
        journal_code="VEN",
        description="Entry 2",
        lines=[
            JournalEntryLine("400", Decimal("121.00"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("100.00")),
            JournalEntryLine("451", Decimal("0"), Decimal("21.00")),
        ],
    )

    all_entries = list_journal_entries(seeded_db)
    assert len(all_entries) == 2

    ach_entries = list_journal_entries(seeded_db, journal_code="ACH")
    assert len(ach_entries) == 1
    assert ach_entries[0].journal_code == "ACH"

    feb_entries = list_journal_entries(seeded_db, from_date="2025-02-01")
    assert len(feb_entries) == 1


def test_list_journal_entries_bank_tx_id_filter(seeded_db):
    seeded_db.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, "
        "amount, currency, import_batch, account_code) "
        "VALUES (252, 'BE00', '2025-01-10', '2025-01-10', '100.00', 'EUR', 'test', '550')"
    )
    seeded_db.commit()
    create_journal_entry(
        seeded_db,
        date="2025-01-10",
        journal_code="FIN",
        description="Linked to bank tx",
        lines=[
            JournalEntryLine("550", Decimal("100.00"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("100.00")),
        ],
        bank_transaction_id=252,
    )
    create_journal_entry(
        seeded_db,
        date="2025-01-11",
        journal_code="ACH",
        description="Unrelated",
        lines=[
            JournalEntryLine("6110", Decimal("50.00"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("50.00")),
        ],
    )

    filtered = list_journal_entries(seeded_db, bank_tx_id=252)
    assert len(filtered) == 1
    assert filtered[0].description == "Linked to bank tx"

    all_entries = list_journal_entries(seeded_db)
    assert len(all_entries) == 2


def test_list_journal_entries_after_delete(seeded_db):
    """Deleted entries disappear from the list entirely."""
    entry_id = create_journal_entry(
        seeded_db,
        date="2025-01-10",
        journal_code="ACH",
        description="Will be deleted",
        lines=[
            JournalEntryLine("6110", Decimal("50.00"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("50.00")),
        ],
    )
    create_journal_entry(
        seeded_db,
        date="2025-01-11",
        journal_code="ACH",
        description="Survives",
        lines=[
            JournalEntryLine("6110", Decimal("30.00"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("30.00")),
        ],
    )
    delete_journal_entry(seeded_db, entry_id, "remove")

    entries = list_journal_entries(seeded_db)
    assert len(entries) == 1
    assert entries[0].description == "Survives"


# --- Detect journal code ---


D = Decimal


@pytest.mark.parametrize(
    "lines,expected,description",
    [
        # Rent payment: expense 6110 + bank 550 → ACH
        (
            [JournalEntryLine("6110", D("500"), D("0")), JournalEntryLine("550", D("0"), D("500"))],
            "ACH",
            "rent payment (expense)",
        ),
        # Office supplies: expense 6120 + bank 550 → ACH
        (
            [JournalEntryLine("6120", D("80"), D("0")), JournalEntryLine("550", D("0"), D("80"))],
            "ACH",
            "office supplies (expense)",
        ),
        # Buy a laptop: fixed asset 2410 + bank 550 → ACH
        (
            [
                JournalEntryLine("2410", D("1200"), D("0")),
                JournalEntryLine("550", D("0"), D("1200")),
            ],
            "ACH",
            "laptop purchase (fixed asset)",
        ),
        # Supplier refund on expense: bank 550 + credit 6110 → ACH
        # (correction stays in same journal)
        (
            [JournalEntryLine("550", D("50"), D("0")), JournalEntryLine("6110", D("0"), D("50"))],
            "ACH",
            "supplier refund (money in, still ACH)",
        ),
        # Sales revenue: bank 550 + income 7000 → VEN
        (
            [
                JournalEntryLine("550", D("1000"), D("0")),
                JournalEntryLine("7000", D("0"), D("1000")),
            ],
            "VEN",
            "sales revenue",
        ),
        # Customer credit note: debit 7000 + credit 550 → VEN (correction stays in same journal)
        (
            [JournalEntryLine("7000", D("200"), D("0")), JournalEntryLine("550", D("0"), D("200"))],
            "VEN",
            "customer credit note (money out, still VEN)",
        ),
        # Bank interest received: income 7510 + bank 550 → FIN
        (
            [JournalEntryLine("550", D("10"), D("0")), JournalEntryLine("7510", D("0"), D("10"))],
            "FIN",
            "bank interest received",
        ),
        # Bank fees: expense 6560 + bank 550 → FIN
        (
            [JournalEntryLine("6560", D("5"), D("0")), JournalEntryLine("550", D("0"), D("5"))],
            "FIN",
            "bank fees",
        ),
        # Interest paid: expense 6500 + bank 550 → FIN
        (
            [JournalEntryLine("6500", D("120"), D("0")), JournalEntryLine("550", D("0"), D("120"))],
            "FIN",
            "interest paid",
        ),
        # Depreciation: expense 6302 + accumulated 2909 → OD
        (
            [
                JournalEntryLine("6302", D("300"), D("0")),
                JournalEntryLine("2909", D("0"), D("300")),
            ],
            "OD",
            "depreciation → OD",
        ),
        # Provision: 6340 + 163 → OD
        (
            [JournalEntryLine("6340", D("100"), D("0")), JournalEntryLine("163", D("0"), D("100"))],
            "OD",
            "provision → OD",
        ),
        # FX adjustment: only balance sheet accounts → OD
        (
            [JournalEntryLine("550", D("10"), D("0")), JournalEntryLine("499", D("0"), D("10"))],
            "OD",
            "FX adjustment (only bank/balance sheet)",
        ),
    ],
)
def test_detect_journal_code(lines, expected, description):
    assert detect_journal_code(lines) == expected, description


# --- B/S single-currency enforcement ---


def test_bs_currency_lock_allows_same_currency(seeded_db):
    """Posting USD to a B/S account twice is fine."""
    create_journal_entry(
        seeded_db,
        date="2025-01-15",
        journal_code="OD",
        description="First USD posting",
        lines=[
            JournalEntryLine(
                "400",
                Decimal("100"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("110"),
            ),
            JournalEntryLine(
                "700",
                Decimal("0"),
                Decimal("100"),
                original_currency="USD",
                original_amount=Decimal("110"),
            ),
        ],
    )
    create_journal_entry(
        seeded_db,
        date="2025-02-15",
        journal_code="OD",
        description="Second USD posting",
        lines=[
            JournalEntryLine(
                "400",
                Decimal("50"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("55"),
            ),
            JournalEntryLine(
                "700",
                Decimal("0"),
                Decimal("50"),
                original_currency="USD",
                original_amount=Decimal("55"),
            ),
        ],
    )


def test_bs_currency_lock_rejects_mismatch(seeded_db):
    """Once a B/S account has USD entries, EUR entries are rejected."""
    create_journal_entry(
        seeded_db,
        date="2025-01-15",
        journal_code="OD",
        description="USD posting",
        lines=[
            JournalEntryLine(
                "400",
                Decimal("100"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("110"),
            ),
            JournalEntryLine(
                "700",
                Decimal("0"),
                Decimal("100"),
                original_currency="USD",
                original_amount=Decimal("110"),
            ),
        ],
    )
    with pytest.raises(ValidationError, match="locked to currency USD"):
        create_journal_entry(
            seeded_db,
            date="2025-02-15",
            journal_code="OD",
            description="EUR posting on USD account",
            lines=[
                JournalEntryLine("400", Decimal("50"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("50")),
            ],
        )


def test_bs_currency_lock_rejects_different_foreign(seeded_db):
    """Once a B/S account has USD entries, GBP entries are rejected."""
    create_journal_entry(
        seeded_db,
        date="2025-01-15",
        journal_code="OD",
        description="USD posting",
        lines=[
            JournalEntryLine(
                "400",
                Decimal("100"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("110"),
            ),
            JournalEntryLine(
                "700",
                Decimal("0"),
                Decimal("100"),
                original_currency="USD",
                original_amount=Decimal("110"),
            ),
        ],
    )
    with pytest.raises(ValidationError, match="locked to currency USD.*cannot post in GBP"):
        create_journal_entry(
            seeded_db,
            date="2025-02-15",
            journal_code="OD",
            description="GBP posting on USD account",
            lines=[
                JournalEntryLine(
                    "400",
                    Decimal("50"),
                    Decimal("0"),
                    original_currency="GBP",
                    original_amount=Decimal("45"),
                ),
                JournalEntryLine(
                    "700",
                    Decimal("0"),
                    Decimal("50"),
                    original_currency="GBP",
                    original_amount=Decimal("45"),
                ),
            ],
        )


def test_bs_currency_lock_eur_account_rejects_foreign(seeded_db):
    """Once a B/S account has EUR entries, foreign entries are rejected."""
    create_journal_entry(
        seeded_db,
        date="2025-01-15",
        journal_code="ACH",
        description="EUR posting",
        lines=[
            JournalEntryLine("6110", Decimal("100"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("100")),
        ],
    )
    with pytest.raises(ValidationError, match="locked to currency EUR.*cannot post in USD"):
        create_journal_entry(
            seeded_db,
            date="2025-02-15",
            journal_code="OD",
            description="USD posting on EUR account",
            lines=[
                JournalEntryLine(
                    "440",
                    Decimal("50"),
                    Decimal("0"),
                    original_currency="USD",
                    original_amount=Decimal("55"),
                ),
                JournalEntryLine(
                    "700",
                    Decimal("0"),
                    Decimal("50"),
                    original_currency="USD",
                    original_amount=Decimal("55"),
                ),
            ],
        )


def test_bs_currency_lock_does_not_affect_pnl(seeded_db):
    """P&L accounts (class 6-7) are not subject to currency lock."""
    create_journal_entry(
        seeded_db,
        date="2025-01-15",
        journal_code="ACH",
        description="EUR expense",
        lines=[
            JournalEntryLine("6110", Decimal("100"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("100")),
        ],
    )
    create_journal_entry(
        seeded_db,
        date="2025-02-15",
        journal_code="OD",
        description="USD expense on same P&L account is fine",
        lines=[
            JournalEntryLine(
                "6110",
                Decimal("50"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("55"),
            ),
            JournalEntryLine(
                "499",
                Decimal("0"),
                Decimal("50"),
                original_currency="USD",
                original_amount=Decimal("55"),
            ),
        ],
    )


# --- an entry in one foreign currency balances in it -----------


def _usd_accounts(conn):
    from komptine.accounts import add_account

    add_account(conn, "5501", "Banque USD", "asset")
    add_account(conn, "4001", "Clients USD", "asset")


def test_an_entry_in_one_foreign_currency_must_balance(seeded_db):
    """Debit 100 USD / credit 50 USD passed as « multi-currency »: it holds one currency."""
    _usd_accounts(seeded_db)
    lines = [
        JournalEntryLine("5501", Decimal("100"), Decimal("0"), original_currency="USD"),
        JournalEntryLine("4001", Decimal("0"), Decimal("50"), original_currency="USD"),
    ]
    with pytest.raises(UnbalancedEntryError):
        create_journal_entry(seeded_db, "2025-03-01", "OD", "Exemple", lines)


def test_an_entry_in_one_foreign_currency_that_balances_passes(seeded_db):
    _usd_accounts(seeded_db)
    lines = [
        JournalEntryLine("5501", Decimal("100"), Decimal("0"), original_currency="USD"),
        JournalEntryLine("4001", Decimal("0"), Decimal("100"), original_currency="USD"),
    ]
    assert create_journal_entry(seeded_db, "2025-03-01", "OD", "Exemple", lines) > 0


def test_an_entry_mixing_currencies_is_not_checked_for_balance(seeded_db):
    """Each line is in its own currency: the amounts cannot be compared."""
    _usd_accounts(seeded_db)
    lines = [
        JournalEntryLine("5501", Decimal("100"), Decimal("0"), original_currency="USD"),
        JournalEntryLine("550", Decimal("0"), Decimal("92.00")),
    ]
    assert create_journal_entry(seeded_db, "2025-03-01", "OD", "Exemple", lines) > 0


# --- euro lines balance, tagged EUR or not ---------------------


def test_mixed_untagged_and_eur_lines_must_balance(seeded_db):
    """An untagged line next to one tagged EUR read as multi-currency: 100 / 1 passed."""
    lines = [
        JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
        JournalEntryLine("550", Decimal("0"), Decimal("1.00"), original_currency="EUR"),
    ]
    with pytest.raises(UnbalancedEntryError):
        create_journal_entry(seeded_db, "2025-03-01", "OD", "Exemple", lines)


def test_mixed_untagged_and_eur_lines_that_balance_pass(seeded_db):
    lines = [
        JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
        JournalEntryLine("550", Decimal("0"), Decimal("100.00"), original_currency="EUR"),
    ]
    assert create_journal_entry(seeded_db, "2025-03-01", "OD", "Exemple", lines)


def test_a_fraction_of_a_cent_on_an_eur_line_is_refused(seeded_db):
    lines = [
        JournalEntryLine("6110", Decimal("100.005"), Decimal("0"), original_currency="EUR"),
        JournalEntryLine("550", Decimal("0"), Decimal("100.005")),
    ]
    with pytest.raises(ValidationError, match="whole number of cents"):
        create_journal_entry(seeded_db, "2025-03-01", "OD", "Exemple", lines)
