"""Tests for implied VAT — linking undocumented bank transactions to documented ones."""

import sqlite3
from decimal import Decimal

import pytest

from komptine.exceptions import KomptineError, ValidationError
from komptine.implied_vat import (
    clear_implied_vat,
    get_eligible_sources,
    get_implied_vat,
    set_implied_vat,
)


def _setup_db():
    """Create an in-memory database with the required schema for testing."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")

    conn.executescript("""
        CREATE TABLE accounts (
            code TEXT PRIMARY KEY,
            label TEXT NOT NULL DEFAULT '',
            account_type TEXT NOT NULL DEFAULT 'expense',
            is_active INTEGER NOT NULL DEFAULT 1,
            doc_required INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE entities (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            entity_type TEXT NOT NULL DEFAULT 'supplier',
            category TEXT,
            notes TEXT
        );

        CREATE TABLE company_info (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE year_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            year INTEGER NOT NULL,
            closed_at TEXT,
            closed_by TEXT,
            balance_sheet_json TEXT,
            pnl_json TEXT,
            trial_balance_json TEXT,
            vat_snapshots_json TEXT,
            metadata_json TEXT,
            superseded_at TEXT,
            superseded_by TEXT
        );

        -- With year_snapshots, what says a year is locked.
        CREATE TABLE annual_filings (year INTEGER PRIMARY KEY, bnb_filed_at TEXT);
        CREATE TABLE closed_year_correction_active (token TEXT);

        CREATE TABLE bank_transactions (
            id INTEGER PRIMARY KEY,
            bank_account TEXT NOT NULL DEFAULT 'BE00TEST',
            currency TEXT NOT NULL DEFAULT 'EUR',
            tx_date TEXT NOT NULL,
            amount TEXT NOT NULL,
            counterparty_name TEXT,
            counterparty_account TEXT,
            structured_comm TEXT,
            free_comm TEXT,
            bank_ref TEXT,
            entity_id INTEGER REFERENCES entities(id),
            account_code TEXT DEFAULT '5500',
            account_locked INTEGER DEFAULT 0,
            raw_data TEXT
        );

        CREATE TABLE documents (
            id TEXT PRIMARY KEY,
            composite_hash TEXT NOT NULL DEFAULT '',
            document_type TEXT NOT NULL DEFAULT 'purchase_invoice',
            supplier_or_customer TEXT NOT NULL DEFAULT '',
            document_number TEXT NOT NULL DEFAULT '',
            document_date TEXT NOT NULL DEFAULT '2025-01-01',
            due_date TEXT,
            amount_excl_vat TEXT NOT NULL DEFAULT '0.00',
            vat_amount TEXT NOT NULL DEFAULT '0.00',
            amount_incl_vat TEXT NOT NULL DEFAULT '0.00',
            currency TEXT NOT NULL DEFAULT 'EUR',
            description TEXT,
            source_file TEXT NOT NULL DEFAULT '',
            structured_comm TEXT,
            supplier_country_code TEXT,
            supplier_vat TEXT,
            import_batch TEXT,
            file_key TEXT NOT NULL DEFAULT '',
            payment_reference TEXT,
            document_date_extracted TEXT,
            notes TEXT,
            is_void INTEGER DEFAULT 0,
            not_invoice_or_assimilated INTEGER DEFAULT 0,
            duplicate_of TEXT,
            entity_id INTEGER REFERENCES entities(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE document_vat_lines (
            id INTEGER PRIMARY KEY,
            document_id TEXT NOT NULL REFERENCES documents(id),
            vat_rate TEXT NOT NULL,
            base_amount TEXT NOT NULL,
            vat_amount TEXT NOT NULL,
            vat_grid_code TEXT
        );

        CREATE TABLE journal_entries (
            id INTEGER PRIMARY KEY,
            entry_date TEXT NOT NULL,
            journal_code TEXT NOT NULL DEFAULT 'ACH',
            description TEXT NOT NULL DEFAULT '',
            bank_transaction_id INTEGER UNIQUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE journal_entry_lines (
            id INTEGER PRIMARY KEY,
            entry_id INTEGER NOT NULL REFERENCES journal_entries(id),
            account_code TEXT NOT NULL,
            debit TEXT NOT NULL DEFAULT '0.00',
            credit TEXT NOT NULL DEFAULT '0.00',
            description TEXT,
            original_currency TEXT,
            original_amount TEXT
        );

        CREATE TABLE allocations (
            id INTEGER PRIMARY KEY,
            bank_transaction_id INTEGER NOT NULL REFERENCES bank_transactions(id),
            document_id TEXT NOT NULL REFERENCES documents(id),
            allocated_amount TEXT NOT NULL,
            journal_entry_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(bank_transaction_id, document_id)
        );

        CREATE TABLE bank_transaction_implied_vat (
            bank_transaction_id INTEGER PRIMARY KEY REFERENCES bank_transactions(id),
            source_bank_transaction_id INTEGER NOT NULL REFERENCES bank_transactions(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX idx_implied_vat_source
            ON bank_transaction_implied_vat(source_bank_transaction_id);

        CREATE TABLE bank_transaction_offsets (
            id INTEGER PRIMARY KEY,
            bank_transaction_id INTEGER NOT NULL REFERENCES bank_transactions(id),
            offset_transaction_id INTEGER NOT NULL REFERENCES bank_transactions(id),
            amount TEXT NOT NULL,
            note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(bank_transaction_id, offset_transaction_id)
        );

        CREATE TABLE entry_document_links (
            id INTEGER PRIMARY KEY,
            entry_id INTEGER NOT NULL REFERENCES journal_entries(id),
            document_id TEXT NOT NULL REFERENCES documents(id),
            allocated_amount TEXT NOT NULL,
            vat_date TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(entry_id, document_id)
        );

        CREATE TABLE wage_redistributions (
            id INTEGER PRIMARY KEY,
            year INTEGER NOT NULL UNIQUE,
            entry_id INTEGER NOT NULL
        );

        CREATE TABLE wage_redistribution_vat (
            id INTEGER PRIMARY KEY,
            redistribution_id INTEGER NOT NULL REFERENCES wage_redistributions(id),
            vat_grid_code TEXT NOT NULL,
            base_amount TEXT NOT NULL,
            vat_amount TEXT NOT NULL
        );

        INSERT INTO accounts (code, label, account_type) VALUES
            ('5500', 'Bank KBC', 'asset'),
            ('6120', 'Energy', 'expense'),
            ('6140', 'Carburant', 'expense'),
            ('411', 'TVA à récupérer', 'asset'),
            ('451', 'TVA à payer', 'liability');

        INSERT INTO entities (id, name) VALUES (1, 'Energie Exemple');
    """)
    return conn


def _create_documented_scenario(conn):
    """Create a source bank tx with allocation to a document with VAT lines.

    Returns (source_tx_id, document_id).
    Source tx: -121.00 EUR on 2025-01-15, entity 1.
    Document: 100.00 excl + 21.00 VAT = 121.00 incl, grid 82.
    """
    conn.execute(
        "INSERT INTO bank_transactions (id, tx_date, amount, entity_id, counterparty_name) "
        "VALUES (1, '2025-01-15', '-121.00', 1, 'Energie Exemple')"
    )
    conn.execute(
        "INSERT INTO documents (id, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, entity_id) "
        "VALUES ('doc1', 'purchase_invoice', 'Energie Exemple', 'INV-001', '2025-01-10', "
        "'100.00', '21.00', '121.00', 1)"
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('doc1', '0.21', '100.00', '21.00', '82')"
    )
    conn.execute(
        "INSERT INTO journal_entries (id, entry_date, journal_code, description, "
        "bank_transaction_id) "
        "VALUES (1, '2025-01-15', 'ACH', 'Energie Exemple energy', 1)"
    )
    conn.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (1, '6120', '121.00', '0.00')"
    )
    conn.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (1, '5500', '0.00', '121.00')"
    )
    conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (1, 'doc1', '121.00', 1)"
    )
    return 1, "doc1"


def _create_target_tx(conn, tx_id=2, tx_date="2025-02-15", amount="-121.00", account_code="6120"):
    """Create an undocumented bank tx for the same entity and amount."""
    conn.execute(
        "INSERT INTO bank_transactions (id, tx_date, amount, entity_id, counterparty_name) "
        "VALUES (?, ?, ?, 1, 'Energie Exemple')",
        (tx_id, tx_date, amount),
    )
    conn.execute(
        "INSERT INTO journal_entries (id, entry_date, journal_code, description, "
        "bank_transaction_id) "
        "VALUES (?, ?, 'ACH', 'Energie Exemple energy', ?)",
        (tx_id, tx_date, tx_id),
    )
    conn.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, ?, '121.00', '0.00')",
        (tx_id, account_code),
    )
    conn.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, '5500', '0.00', '121.00')",
        (tx_id,),
    )
    return tx_id


class TestSetImpliedVat:
    """Tests for set_implied_vat validation."""

    def test_happy_path(self):
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)

        set_implied_vat(conn, 2, 1)

        result = get_implied_vat(conn, 2)
        assert result == 1

    def test_different_entity_rejected(self):
        conn = _setup_db()
        _create_documented_scenario(conn)
        conn.execute("INSERT INTO entities (id, name) VALUES (2, 'Other')")
        conn.execute(
            "INSERT INTO bank_transactions (id, tx_date, amount, entity_id) "
            "VALUES (2, '2025-02-15', '-121.00', 2)"
        )

        with pytest.raises(ValidationError, match="Entity mismatch"):
            set_implied_vat(conn, 2, 1)

    def test_amount_mismatch_rejected(self):
        conn = _setup_db()
        _create_documented_scenario(conn)
        conn.execute(
            "INSERT INTO bank_transactions (id, tx_date, amount, entity_id) "
            "VALUES (2, '2025-02-15', '-130.00', 1)"
        )

        with pytest.raises(ValidationError, match="Amount mismatch"):
            set_implied_vat(conn, 2, 1)

    def test_source_no_allocation_rejected(self):
        conn = _setup_db()
        conn.execute(
            "INSERT INTO bank_transactions (id, tx_date, amount, entity_id) "
            "VALUES (1, '2025-01-15', '-121.00', 1)"
        )
        conn.execute(
            "INSERT INTO bank_transactions (id, tx_date, amount, entity_id) "
            "VALUES (2, '2025-02-15', '-121.00', 1)"
        )

        with pytest.raises(ValidationError, match="no allocated document"):
            set_implied_vat(conn, 2, 1)

    def test_target_has_allocation_rejected(self):
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)
        # Allocate a doc to the target
        conn.execute(
            "INSERT INTO documents (id, document_type, supplier_or_customer, "
            "amount_incl_vat, entity_id) "
            "VALUES ('doc2', 'purchase_invoice', 'Energie Exemple', '121.00', 1)"
        )
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
            "VALUES (2, 'doc2', '121.00')"
        )

        with pytest.raises(ValidationError, match="already has an allocated document"):
            set_implied_vat(conn, 2, 1)

    def test_self_link_rejected(self):
        conn = _setup_db()
        _create_documented_scenario(conn)

        with pytest.raises(ValidationError, match="itself"):
            set_implied_vat(conn, 1, 1)

    def test_sign_mismatch_rejected(self):
        """A refund (+) cannot inherit VAT from a payment (−) of equal size."""
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn, amount="121.00")

        with pytest.raises(ValidationError, match="Sign mismatch"):
            set_implied_vat(conn, 2, 1)

    @pytest.mark.parametrize("offset_columns", [(2, 3), (3, 2)])
    def test_offset_target_rejected(self, offset_columns):
        """A tx cancelled by an offset cannot also carry implied VAT.

        The target must be found on either side of the normalized (lo, hi)
        offset pair, hence both column orientations.
        """
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)
        _create_target_tx(conn, tx_id=3, amount="121.00")
        conn.execute(
            "INSERT INTO bank_transaction_offsets "
            "(bank_transaction_id, offset_transaction_id, amount) VALUES (?, ?, '121.00')",
            offset_columns,
        )

        with pytest.raises(ValidationError, match="has offsets"):
            set_implied_vat(conn, 2, 1)

    def test_target_no_entity_rejected(self):
        conn = _setup_db()
        _create_documented_scenario(conn)
        conn.execute(
            "INSERT INTO bank_transactions (id, tx_date, amount, entity_id) "
            "VALUES (2, '2025-02-15', '-121.00', NULL)"
        )

        with pytest.raises(ValidationError, match="no entity"):
            set_implied_vat(conn, 2, 1)

    def test_replace_existing_link(self):
        """Setting implied VAT again with a different source replaces the old link."""
        conn = _setup_db()
        _create_documented_scenario(conn)
        # Create a second documented source tx
        conn.execute(
            "INSERT INTO bank_transactions (id, tx_date, amount, entity_id) "
            "VALUES (3, '2025-03-15', '-121.00', 1)"
        )
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
            "VALUES (3, 'doc1', '121.00')"
        )
        _create_target_tx(conn)

        set_implied_vat(conn, 2, 1)
        assert get_implied_vat(conn, 2) == 1

        set_implied_vat(conn, 2, 3)
        assert get_implied_vat(conn, 2) == 3


class TestClearImpliedVat:
    """Tests for clear_implied_vat."""

    def test_clear_existing(self):
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)
        set_implied_vat(conn, 2, 1)

        clear_implied_vat(conn, 2)
        assert get_implied_vat(conn, 2) is None

    def test_clear_nonexistent_raises(self):
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)

        with pytest.raises(KomptineError, match="No implied VAT link"):
            clear_implied_vat(conn, 2)


class TestGetEligibleSources:
    """Tests for get_eligible_sources."""

    def test_finds_matching_source(self):
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)

        eligible = get_eligible_sources(conn, 2)
        assert len(eligible) == 1
        assert eligible[0]["id"] == 1

    def test_excludes_wrong_amount(self):
        conn = _setup_db()
        _create_documented_scenario(conn)
        # Target with different amount
        conn.execute(
            "INSERT INTO bank_transactions (id, tx_date, amount, entity_id) "
            "VALUES (2, '2025-02-15', '-150.00', 1)"
        )

        eligible = get_eligible_sources(conn, 2)
        assert len(eligible) == 0

    def test_excludes_opposite_sign_source(self):
        """A +121 refund gets no −121 sources offered (sign-aware matching)."""
        conn = _setup_db()
        _create_documented_scenario(conn)
        conn.execute(
            "INSERT INTO bank_transactions (id, tx_date, amount, entity_id) "
            "VALUES (2, '2025-02-15', '121.00', 1)"
        )

        eligible = get_eligible_sources(conn, 2)
        assert len(eligible) == 0

    def test_offset_target_gets_no_sources(self):
        """A target with offsets is ineligible, so no sources are offered."""
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)
        _create_target_tx(conn, tx_id=3, amount="121.00")
        conn.execute(
            "INSERT INTO bank_transaction_offsets "
            "(bank_transaction_id, offset_transaction_id, amount) VALUES (2, 3, '121.00')"
        )

        eligible = get_eligible_sources(conn, 2)
        assert eligible == []

    def test_excludes_unallocated_source(self):
        conn = _setup_db()
        # Source without allocation
        conn.execute(
            "INSERT INTO bank_transactions (id, tx_date, amount, entity_id) "
            "VALUES (1, '2025-01-15', '-121.00', 1)"
        )
        conn.execute(
            "INSERT INTO bank_transactions (id, tx_date, amount, entity_id) "
            "VALUES (2, '2025-02-15', '-121.00', 1)"
        )

        eligible = get_eligible_sources(conn, 2)
        assert len(eligible) == 0


class TestExpandEntryVatImplied:
    """Tests for expand_entry_vat with implied VAT links."""

    def test_expands_implied_entry(self):
        """An implied entry should get VAT expansion from the source's document."""
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)
        set_implied_vat(conn, 2, 1)

        from komptine.journal import expand_entry_vat, get_journal_entry

        entry = get_journal_entry(conn, 2)
        expanded = expand_entry_vat(conn, entry)

        # Should have 3 lines: expense base, VAT 411, and bank credit
        assert len(expanded.lines) == 3

        debit_lines = [ln for ln in expanded.lines if ln.debit > Decimal("0")]
        credit_lines = [ln for ln in expanded.lines if ln.credit > Decimal("0")]

        # Debit: expense base (100) + VAT 411 (21)
        assert len(debit_lines) == 2
        expense_line = next(ln for ln in debit_lines if ln.account_code == "6120")
        vat_line = next(ln for ln in debit_lines if ln.account_code == "411")
        assert expense_line.debit == Decimal("100.00")
        assert vat_line.debit == Decimal("21.00")

        # Credit: bank (121)
        assert len(credit_lines) == 1
        assert credit_lines[0].account_code == "5500"
        assert credit_lines[0].credit == Decimal("121.00")

    def test_no_expansion_without_implied(self):
        """Without implied VAT link, entry stays as-is (2 lines gross)."""
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)
        # Do NOT set implied_vat

        from komptine.journal import expand_entry_vat, get_journal_entry

        entry = get_journal_entry(conn, 2)
        expanded = expand_entry_vat(conn, entry)

        # No expansion — still 2 lines
        assert len(expanded.lines) == 2

    def test_void_source_document_no_expansion(self):
        """If source document is voided, implied entry gets no VAT expansion."""
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)
        set_implied_vat(conn, 2, 1)

        # Void the source document
        conn.execute("UPDATE documents SET is_void = 1 WHERE id = 'doc1'")

        from komptine.journal import expand_entry_vat, get_journal_entry

        entry = get_journal_entry(conn, 2)
        expanded = expand_entry_vat(conn, entry)

        # No expansion because document is voided
        assert len(expanded.lines) == 2


class TestComputeVatReturnImplied:
    """Tests for compute_vat_return including implied VAT entries."""

    def test_implied_entry_contributes_to_vat_return(self):
        """An implied entry in Q1 contributes its source's VAT to the Q1 return."""
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)
        set_implied_vat(conn, 2, 1)

        from komptine.vat import compute_vat_return

        result = compute_vat_return(conn, 2025, 1)

        # Grid 82 should include both the source doc (100) and implied (100) = 200
        assert result.grids["82"] == Decimal("200.00")
        # Grid 59 should include both VAT amounts: 21 + 21 = 42
        assert result.grids["59"] == Decimal("42.00")

    def test_legacy_implied_link_on_offset_tx_still_injects_vat(self):
        """A pre-guard implied link on a fully-offset tx still double-counts VAT.

        set_implied_vat refuses offset targets, but a link that predates
        the guard (inserted here via raw SQL) stays live in the engine: the
        read-time VAT expansion has no offset awareness, so the source
        document's VAT and base are injected for a cancelled payment. This
        pins the behaviour that _check_implied_vat_on_offset_txs flags —
        cleanup means deleting the link, not trusting the return.
        """
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)
        # Refund fully cancelling the target, then a legacy implied link on it
        conn.execute(
            "INSERT INTO bank_transactions (id, tx_date, amount, entity_id) "
            "VALUES (3, '2025-02-20', '121.00', 1)"
        )
        conn.execute(
            "INSERT INTO bank_transaction_offsets "
            "(bank_transaction_id, offset_transaction_id, amount) VALUES (2, 3, '121.00')"
        )
        conn.execute(
            "INSERT INTO bank_transaction_implied_vat "
            "(bank_transaction_id, source_bank_transaction_id) VALUES (2, 1)"
        )

        from komptine.vat import compute_vat_return

        result = compute_vat_return(conn, 2025, 1)

        # Source alloc (100/21) + implied on the cancelled tx (100/21) — the
        # true economic figures would be 100.00 / 21.00.
        assert result.grids["82"] == Decimal("200.00")
        assert result.grids["59"] == Decimal("42.00")

    def test_implied_entry_different_period(self):
        """Implied entry in Q2 contributes to Q2, not Q1."""
        conn = _setup_db()
        _create_documented_scenario(conn)
        # Target tx in Q2
        conn.execute(
            "INSERT INTO bank_transactions (id, tx_date, amount, entity_id) "
            "VALUES (2, '2025-04-15', '-121.00', 1)"
        )
        conn.execute(
            "INSERT INTO journal_entries (id, entry_date, journal_code, description, "
            "bank_transaction_id) "
            "VALUES (2, '2025-04-15', 'ACH', 'Energie Exemple energy', 2)"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (2, '6120', '121.00', '0.00')"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (2, '5500', '0.00', '121.00')"
        )
        set_implied_vat(conn, 2, 1)

        from komptine.vat import compute_vat_return

        # Q1: only the source (100 base, 21 vat)
        q1 = compute_vat_return(conn, 2025, 1)
        assert q1.grids["82"] == Decimal("100.00")
        assert q1.grids["59"] == Decimal("21.00")

        # Q2: only the implied entry (100 base, 21 vat)
        q2 = compute_vat_return(conn, 2025, 2)
        assert q2.grids["82"] == Decimal("100.00")
        assert q2.grids["59"] == Decimal("21.00")

    def test_no_double_counting_source(self):
        """Source tx with allocation still contributes only once (not doubled by UNION)."""
        conn = _setup_db()
        _create_documented_scenario(conn)

        from komptine.vat import compute_vat_return

        # Without any implied entries, just the source
        result = compute_vat_return(conn, 2025, 1)
        assert result.grids["82"] == Decimal("100.00")
        assert result.grids["59"] == Decimal("21.00")

    def test_cleared_implied_not_counted(self):
        """After clearing the implied link, the entry no longer contributes VAT."""
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)
        set_implied_vat(conn, 2, 1)
        clear_implied_vat(conn, 2)

        from komptine.vat import compute_vat_return

        result = compute_vat_return(conn, 2025, 1)
        # Only the source contributes
        assert result.grids["82"] == Decimal("100.00")
        assert result.grids["59"] == Decimal("21.00")

    def test_target_account_caps_the_inherited_vat(self):
        """The cap follows the TARGET's own account, not the source's.

        The inherited document belongs to another transaction, so the target
        entry's counterpart line is the only account that can qualify it — a
        fuel payment (6140, 35% forfait) deducts 35% of what it inherits.
        """
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn, account_code="6140")
        set_implied_vat(conn, 2, 1)

        from komptine.journal import vat_expansion_adjustments
        from komptine.vat import compute_vat_return

        result = compute_vat_return(conn, 2025, 1)
        _adj, d411, _c411, *_ = vat_expansion_adjustments(conn)

        # Source on 6120 deducts 21.00, the fuel target 35% of 21.00.
        assert result.grids["59"] == Decimal("28.35")
        assert result.grids["59"] == d411

    def test_own_allocation_and_inherited_vat_are_both_capped(self):
        """A target holding both its own invoice and a legacy implied link.

        ``set_implied_vat`` refuses this shape today, but the ledgers carry
        legacy links and the return counts both branches — each must still be
        capped by the account the payment was booked to.
        """
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn, account_code="6140")
        conn.execute(
            "INSERT INTO documents (id, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, entity_id) "
            "VALUES ('doc2', 'purchase_invoice', 'Energie Exemple', 'INV-002', '2025-02-10', "
            "'100.00', '21.00', '121.00', 1)"
        )
        conn.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES ('doc2', '0.21', '100.00', '21.00', '82')"
        )
        conn.execute(
            "INSERT INTO allocations "
            "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
            "VALUES (2, 'doc2', '121.00', 2)"
        )
        conn.execute(
            "INSERT INTO bank_transaction_implied_vat "
            "(bank_transaction_id, source_bank_transaction_id) VALUES (2, 1)"
        )

        from komptine.vat import compute_vat_return

        result = compute_vat_return(conn, 2025, 1)
        # 21.00 (source, 6120) + 35% of 21.00 twice on the fuel payment.
        assert result.grids["59"] == Decimal("35.70")


class TestVatExpansionAdjustmentsImplied:
    """Tests for vat_expansion_adjustments with implied VAT."""

    def test_implied_entry_produces_adjustments(self):
        """Implied entry contributes to VAT expansion adjustments."""
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)
        set_implied_vat(conn, 2, 1)

        from komptine.journal import vat_expansion_adjustments

        adj, d411, c411, pnl_d411, pnl_c411 = vat_expansion_adjustments(conn)

        # Two entries each contributing 21.00 VAT on expense account 6120 (debit side)
        # → total d411 = 42.00 (input VAT deducted from expense)
        assert d411 == Decimal("42.00")
        assert "6120" in adj
        assert adj["6120"][0] == Decimal("42.00")  # debit reduction

    def test_only_source_without_implied(self):
        """Without implied link, only source produces adjustments."""
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn)
        # No implied link set

        from komptine.journal import vat_expansion_adjustments

        adj, d411, c411, *_ = vat_expansion_adjustments(conn)

        # Only source: 21.00
        assert d411 == Decimal("21.00")


class TestMultipleImpliedEntries:
    """Test multiple implied entries pointing to the same source."""

    def test_three_months_one_source(self):
        """Three implied entries all referencing one source document."""
        conn = _setup_db()
        _create_documented_scenario(conn)

        # Feb and March implied entries
        for tx_id, date in [(2, "2025-02-15"), (3, "2025-03-15")]:
            _create_target_tx(conn, tx_id=tx_id, tx_date=date)
            set_implied_vat(conn, tx_id, 1)

        from komptine.vat import compute_vat_return

        result = compute_vat_return(conn, 2025, 1)
        # Source (100) + 2 implied (100 + 100) = 300
        assert result.grids["82"] == Decimal("300.00")
        assert result.grids["59"] == Decimal("63.00")

    def test_expansion_each_implied_entry(self):
        """Each implied entry independently expands correctly."""
        conn = _setup_db()
        _create_documented_scenario(conn)
        _create_target_tx(conn, tx_id=2, tx_date="2025-02-15")
        _create_target_tx(conn, tx_id=3, tx_date="2025-03-15")
        set_implied_vat(conn, 2, 1)
        set_implied_vat(conn, 3, 1)

        from komptine.journal import expand_entries_vat, get_journal_entry

        entries = [get_journal_entry(conn, entry_id) for entry_id in (2, 3)]
        for expanded in expand_entries_vat(conn, entries):
            assert len(expanded.lines) == 3
            vat_line = next(ln for ln in expanded.lines if ln.account_code == "411")
            assert vat_line.debit == Decimal("21.00")
