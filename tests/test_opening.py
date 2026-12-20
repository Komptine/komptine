"""Tests for opening balance import."""

from __future__ import annotations

import csv
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

import pytest

from komptine.accounts import add_account
from komptine.exceptions import ValidationError
from komptine.journal import get_journal_entry
from komptine.opening import load_opening_balances


@pytest.fixture
def seeded_db(db_conn):
    """DB with accounts and periods ready for opening balances."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "400", "Clients", "asset")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "499", "Compte d'attente", "asset")
    return db_conn


def _write_opening_csv(rows: list[dict]) -> Path:
    """Write opening balance rows to a temp CSV."""
    with NamedTemporaryFile(mode="w", suffix=".csv", delete=False, newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["account_code", "debit", "credit"])
        writer.writeheader()
        writer.writerows(rows)
    return Path(f.name)


def test_load_balanced_opening(seeded_db):
    """Balanced opening creates a single OUV entry."""
    csv_path = _write_opening_csv(
        [
            {"account_code": "550", "debit": "10000.00", "credit": "0"},
            {"account_code": "400", "debit": "5000.00", "credit": "0"},
            {"account_code": "100", "debit": "0", "credit": "12000.00"},
            {"account_code": "440", "debit": "0", "credit": "3000.00"},
        ]
    )
    entry_id = load_opening_balances(seeded_db, csv_path, "2025-01-01")
    entry = get_journal_entry(seeded_db, entry_id)

    assert entry.journal_code == "OUV"
    assert entry.entry_date == "2025-01-01"
    assert len(entry.lines) == 4

    total_d = sum(line.debit for line in entry.lines)
    total_c = sum(line.credit for line in entry.lines)
    assert total_d == total_c == Decimal("15000.00")


def test_load_imbalanced_opening_posts_to_499(seeded_db, capsys):
    """Imbalanced opening posts difference to 499."""
    csv_path = _write_opening_csv(
        [
            {"account_code": "550", "debit": "10000.00", "credit": "0"},
            {"account_code": "100", "debit": "0", "credit": "9500.00"},
        ]
    )
    entry_id = load_opening_balances(seeded_db, csv_path, "2025-01-01")
    entry = get_journal_entry(seeded_db, entry_id)

    # Should have 3 lines: 550, 100, and 499 adjustment
    assert len(entry.lines) == 3

    # Find the 499 line
    adjustment_line = [line for line in entry.lines if line.account_code == "499"]
    assert len(adjustment_line) == 1
    assert adjustment_line[0].credit == Decimal("500.00")

    # Verify warning was printed
    captured = capsys.readouterr()
    assert "WARNING" in captured.err
    assert "499" in captured.err


def test_load_imbalanced_opening_credit_excess(seeded_db, capsys):
    """When credits exceed debits, 499 gets a debit."""
    csv_path = _write_opening_csv(
        [
            {"account_code": "550", "debit": "5000.00", "credit": "0"},
            {"account_code": "100", "debit": "0", "credit": "6000.00"},
        ]
    )
    entry_id = load_opening_balances(seeded_db, csv_path, "2025-01-01")
    entry = get_journal_entry(seeded_db, entry_id)

    adjustment_line = [line for line in entry.lines if line.account_code == "499"]
    assert len(adjustment_line) == 1
    assert adjustment_line[0].debit == Decimal("1000.00")


def test_load_empty_csv_raises(seeded_db):
    """Empty CSV raises ValidationError."""
    csv_path = _write_opening_csv([])
    with pytest.raises(ValidationError, match="No opening balances"):
        load_opening_balances(seeded_db, csv_path, "2025-01-01")


def test_load_skips_zero_rows(seeded_db):
    """Rows with both debit and credit = 0 are skipped."""
    csv_path = _write_opening_csv(
        [
            {"account_code": "550", "debit": "1000.00", "credit": "0"},
            {"account_code": "400", "debit": "0", "credit": "0"},  # Skip
            {"account_code": "100", "debit": "0", "credit": "1000.00"},
        ]
    )
    entry_id = load_opening_balances(seeded_db, csv_path, "2025-01-01")
    entry = get_journal_entry(seeded_db, entry_id)
    assert len(entry.lines) == 2  # 400 was skipped
