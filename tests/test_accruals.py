"""Tests for accruals / deferrals (comptes de régularisation, 490-493)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.exceptions import KomptineError
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.year_close import (
    accrual_drift_audit,
    create_accrual,
    delete_accrual,
    list_accruals,
    preview_accrual,
)


@pytest.fixture
def accrual_db(db_conn):
    """DB with accounts, fiscal periods, bank TXs, and journal entries for accrual tests."""
    add_account(db_conn, "490", "Charges à reporter", "asset")
    add_account(db_conn, "491", "Produits acquis", "asset")
    add_account(db_conn, "492", "Charges à imputer", "liability")
    add_account(db_conn, "493", "Produits à reporter", "liability")
    add_account(db_conn, "5500", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "700", "Ventes", "income")

    # Expense bank TX: -1000 EUR
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, currency, tx_date, booking_date, amount, "
        "counterparty_name, account_code, import_batch) "
        "VALUES (1, 'BE00TEST', 'EUR', '2025-06-15', '2025-06-15', "
        "'-1000.00', 'Supplier A', '5500', 'test')"
    )
    create_journal_entry(
        db_conn,
        "2025-06-15",
        "ACH",
        "Maintenance contract",
        [
            JournalEntryLine("6110", Decimal("1000"), Decimal("0")),
            JournalEntryLine("5500", Decimal("0"), Decimal("1000")),
        ],
        bank_transaction_id=1,
    )

    # Income bank TX: +2000 EUR
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, currency, tx_date, booking_date, amount, "
        "counterparty_name, account_code, import_batch) "
        "VALUES (2, 'BE00TEST', 'EUR', '2025-09-01', '2025-09-01', "
        "'2000.00', 'Client B', '5500', 'test')"
    )
    create_journal_entry(
        db_conn,
        "2025-09-01",
        "VEN",
        "Annual license",
        [
            JournalEntryLine("5500", Decimal("2000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("2000")),
        ],
        bank_transaction_id=2,
    )

    db_conn.commit()
    return db_conn


class TestAccrualAccountSelection:
    """Verify that the correct 49x account is picked based on sign + direction."""

    def test_expense_forward_uses_490(self, accrual_db):
        result = create_accrual(
            accrual_db, 1, "forward", Decimal("50"), username="tester", reason="cover period"
        )
        assert result["accrual_account"] == "490"

    def test_expense_backward_uses_492(self, accrual_db):
        result = create_accrual(
            accrual_db, 1, "backward", Decimal("50"), username="tester", reason="cover period"
        )
        assert result["accrual_account"] == "492"

    def test_income_forward_uses_493(self, accrual_db):
        result = create_accrual(
            accrual_db, 2, "forward", Decimal("50"), username="tester", reason="cover period"
        )
        assert result["accrual_account"] == "493"

    def test_income_backward_uses_491(self, accrual_db):
        result = create_accrual(
            accrual_db, 2, "backward", Decimal("50"), username="tester", reason="cover period"
        )
        assert result["accrual_account"] == "491"


class TestCreateAccrual:
    def test_basic_expense_forward(self, accrual_db):
        result = create_accrual(
            accrual_db, 1, "forward", Decimal("40"), username="tester", reason="cover period"
        )

        assert result["pnl_account"] == "6110"
        assert result["amount"] == "400.00"
        assert result["percentage"] == "40"
        assert result["entry_id_source"] is not None
        assert result["entry_id_target"] is not None

        # Source entry (Dec 31 2025): debit 490, credit 6110
        source = accrual_db.execute(
            "SELECT entry_date, description FROM journal_entries WHERE id = ?",
            (result["entry_id_source"],),
        ).fetchone()
        assert source["entry_date"] == "2025-12-31"

        source_lines = accrual_db.execute(
            "SELECT account_code, debit, credit FROM journal_entry_lines "
            "WHERE entry_id = ? ORDER BY account_code",
            (result["entry_id_source"],),
        ).fetchall()
        assert len(source_lines) == 2
        by_acct = {r["account_code"]: r for r in source_lines}
        assert Decimal(by_acct["490"]["debit"]) == Decimal("400")
        assert Decimal(by_acct["490"]["credit"]) == Decimal("0")
        assert Decimal(by_acct["6110"]["debit"]) == Decimal("0")
        assert Decimal(by_acct["6110"]["credit"]) == Decimal("400")

        # Target entry (Jan 1 2026): debit 6110, credit 490
        target = accrual_db.execute(
            "SELECT entry_date FROM journal_entries WHERE id = ?",
            (result["entry_id_target"],),
        ).fetchone()
        assert target["entry_date"] == "2026-01-01"

        target_lines = accrual_db.execute(
            "SELECT account_code, debit, credit FROM journal_entry_lines "
            "WHERE entry_id = ? ORDER BY account_code",
            (result["entry_id_target"],),
        ).fetchall()
        by_acct_t = {r["account_code"]: r for r in target_lines}
        assert Decimal(by_acct_t["6110"]["debit"]) == Decimal("400")
        assert Decimal(by_acct_t["490"]["credit"]) == Decimal("400")

    def test_income_backward(self, accrual_db):
        result = create_accrual(
            accrual_db, 2, "backward", Decimal("25"), username="tester", reason="cover period"
        )

        assert result["accrual_account"] == "491"
        assert result["pnl_account"] == "700"
        assert result["amount"] == "500.00"

        # Source entry (Jan 1 2025): debit 700, credit 491 (removes income from 2025)
        source = accrual_db.execute(
            "SELECT entry_date FROM journal_entries WHERE id = ?",
            (result["entry_id_source"],),
        ).fetchone()
        assert source["entry_date"] == "2025-01-01"

        source_lines = accrual_db.execute(
            "SELECT account_code, debit, credit FROM journal_entry_lines "
            "WHERE entry_id = ? ORDER BY account_code",
            (result["entry_id_source"],),
        ).fetchall()
        by_acct = {r["account_code"]: r for r in source_lines}
        assert Decimal(by_acct["700"]["debit"]) == Decimal("500")
        assert Decimal(by_acct["491"]["credit"]) == Decimal("500")

        # Target entry (Dec 31 2024): debit 491, credit 700 (recognizes income in 2024)
        target = accrual_db.execute(
            "SELECT entry_date FROM journal_entries WHERE id = ?",
            (result["entry_id_target"],),
        ).fetchone()
        assert target["entry_date"] == "2024-12-31"

    def test_percentage_rounding(self, accrual_db):
        result = create_accrual(
            accrual_db, 1, "forward", Decimal("33.33"), username="tester", reason="cover period"
        )
        assert result["amount"] == "333.30"

    def test_100_percent(self, accrual_db):
        result = create_accrual(
            accrual_db, 1, "forward", Decimal("100"), username="tester", reason="cover period"
        )
        assert result["amount"] == "1000.00"

    def test_explicit_pnl_account(self, accrual_db):
        result = create_accrual(
            accrual_db,
            1,
            "forward",
            Decimal("50"),
            pnl_account="6110",
            username="tester",
            reason="cover period",
        )
        assert result["pnl_account"] == "6110"


class TestCreateAccrualValidation:
    def test_invalid_direction(self, accrual_db):
        with pytest.raises(KomptineError, match="Invalid direction"):
            create_accrual(
                accrual_db, 1, "sideways", Decimal("50"), username="tester", reason="cover period"
            )

    def test_percentage_zero(self, accrual_db):
        with pytest.raises(KomptineError, match="Percentage must be"):
            create_accrual(
                accrual_db, 1, "forward", Decimal("0"), username="tester", reason="cover period"
            )

    def test_percentage_over_100(self, accrual_db):
        with pytest.raises(KomptineError, match="Percentage must be"):
            create_accrual(
                accrual_db, 1, "forward", Decimal("101"), username="tester", reason="cover period"
            )

    def test_missing_bank_tx(self, accrual_db):
        with pytest.raises(KomptineError, match="not found"):
            create_accrual(
                accrual_db, 999, "forward", Decimal("50"), username="tester", reason="cover period"
            )

    def test_unbooked_bank_tx(self, accrual_db):
        accrual_db.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, currency, tx_date, booking_date, amount, "
            "counterparty_name, account_code, import_batch) "
            "VALUES (3, 'BE00TEST', 'EUR', '2025-03-01', '2025-03-01', "
            "'-500.00', 'Unbooked', '5500', 'test')"
        )
        accrual_db.commit()
        with pytest.raises(KomptineError, match="no journal entry"):
            create_accrual(
                accrual_db, 3, "forward", Decimal("50"), username="tester", reason="cover period"
            )

    def test_missing_49x_account(self, accrual_db):
        accrual_db.execute("DELETE FROM accounts WHERE code = '490'")
        accrual_db.commit()
        with pytest.raises(KomptineError, match="does not exist"):
            create_accrual(
                accrual_db, 1, "forward", Decimal("50"), username="tester", reason="cover period"
            )

    def test_invalid_pnl_account(self, accrual_db):
        with pytest.raises(KomptineError, match="not found or inactive"):
            create_accrual(
                accrual_db,
                1,
                "forward",
                Decimal("50"),
                pnl_account="9999",
                username="tester",
                reason="cover period",
            )


class TestListAccruals:
    def test_empty(self, accrual_db):
        assert list_accruals(accrual_db, 2025) == []

    def test_lists_by_source_year(self, accrual_db):
        create_accrual(
            accrual_db, 1, "forward", Decimal("50"), username="tester", reason="cover period"
        )
        results = list_accruals(accrual_db, 2025)
        assert len(results) == 1
        assert results[0]["bank_transaction_id"] == 1

    def test_lists_by_target_year(self, accrual_db):
        create_accrual(
            accrual_db, 1, "forward", Decimal("50"), username="tester", reason="cover period"
        )
        results = list_accruals(accrual_db, 2026)
        assert len(results) == 1

    def test_not_in_unrelated_year(self, accrual_db):
        create_accrual(
            accrual_db, 1, "forward", Decimal("50"), username="tester", reason="cover period"
        )
        assert list_accruals(accrual_db, 2024) == []


class TestDeleteAccrual:
    def test_delete(self, accrual_db):
        result = create_accrual(
            accrual_db, 1, "forward", Decimal("50"), username="tester", reason="cover period"
        )
        accrual_id = result["id"]
        source_id = result["entry_id_source"]
        target_id = result["entry_id_target"]

        delete_accrual(accrual_db, accrual_id, username="tester", reason="test")

        assert (
            accrual_db.execute("SELECT id FROM accruals WHERE id = ?", (accrual_id,)).fetchone()
            is None
        )

        assert (
            accrual_db.execute(
                "SELECT id FROM journal_entries WHERE id = ?", (source_id,)
            ).fetchone()
            is None
        )

        assert (
            accrual_db.execute(
                "SELECT id FROM journal_entries WHERE id = ?", (target_id,)
            ).fetchone()
            is None
        )

    def test_delete_nonexistent(self, accrual_db):
        with pytest.raises(KomptineError, match="not found"):
            delete_accrual(accrual_db, 999, username="tester", reason="test")

    def test_delete_leaves_original_entry(self, accrual_db):
        """Deleting an accrual should not affect the original bank TX journal entry."""
        original_entry = accrual_db.execute(
            "SELECT id FROM journal_entries WHERE bank_transaction_id = 1"
        ).fetchone()

        result = create_accrual(
            accrual_db, 1, "forward", Decimal("50"), username="tester", reason="cover period"
        )
        delete_accrual(accrual_db, result["id"], username="tester", reason="test")

        still_exists = accrual_db.execute(
            "SELECT id FROM journal_entries WHERE id = ?",
            (original_entry["id"],),
        ).fetchone()
        assert still_exists is not None


class TestAccrualNetOfVat:
    """Accruals must defer the VAT-expanded NET P&L amount, not the gross bank amount.

    The stored bank entry is 2-line gross; the P&L line carries the net base
    only after VAT expansion splits recoverable VAT to 411/451. Deferring the
    gross would strand the VAT amount as a residual P&L balance (e.g. a 48,400
    gross / 40,000 net invoice would leave −8,400 in the bank-TX year while
    overstating the target year by the same 8,400).
    """

    @pytest.fixture
    def vat_accrual_db(self, db_conn):
        add_account(db_conn, "490", "Charges à reporter", "asset")
        add_account(db_conn, "492", "Charges à imputer", "liability")
        add_account(db_conn, "411", "TVA à récupérer", "asset")
        add_account(db_conn, "5500", "Banque", "asset")
        add_account(db_conn, "615", "Sous-traitance", "expense")

        # Documented expense: 40,000 net + 8,400 VAT (21%) = 48,400 gross paid.
        db_conn.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, "
            "amount_incl_vat, source_file) "
            "VALUES ('doc1', 'ch1', 'purchase_invoice', 'Alpha', '2025.01', "
            "'2025-01-09', '40000.00', '8400.00', '48400.00', 'f.pdf')"
        )
        db_conn.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES ('doc1', '0.21', '40000.00', '8400.00', '82')"
        )
        db_conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, currency, tx_date, booking_date, amount, "
            "counterparty_name, account_code, import_batch) "
            "VALUES (10, 'BE00TEST', 'EUR', '2025-01-10', '2025-01-10', "
            "'-48400.00', 'Alpha', '5500', 'test')"
        )
        entry_id = create_journal_entry(
            db_conn,
            "2025-01-10",
            "ACH",
            "Bank: Alpha",
            [
                JournalEntryLine("615", Decimal("48400"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("48400")),
            ],
            bank_transaction_id=10,
        )
        db_conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, "
            "allocated_amount, journal_entry_id) VALUES (10, 'doc1', '48400.00', ?)",
            (entry_id,),
        )
        db_conn.commit()
        return db_conn

    def test_backward_accrual_defers_net_not_gross(self, vat_accrual_db):
        result = create_accrual(
            vat_accrual_db, 10, "backward", Decimal("100"), username="tester", reason="cover period"
        )

        # 100% of the NET base (40,000), not the gross bank amount (48,400).
        assert result["pnl_account"] == "615"
        assert result["amount"] == "40000.00"

        # Both 615 legs move exactly the net amount; no VAT residual is created.
        for entry_key in ("entry_id_source", "entry_id_target"):
            line = vat_accrual_db.execute(
                "SELECT debit, credit FROM journal_entry_lines "
                "WHERE entry_id = ? AND account_code = '615'",
                (result[entry_key],),
            ).fetchone()
            assert Decimal(line["debit"]) + Decimal(line["credit"]) == Decimal("40000")

    def test_preview_reports_net_base(self, vat_accrual_db):
        preview = preview_accrual(vat_accrual_db, 10, "backward", Decimal("100"))
        assert preview["net_base"] == "40000.00"
        assert preview["deferred_amount"] == "40000.00"
        # tx_amount stays the gross bank figure for reference.
        assert preview["tx_amount"] == "-48400.00"

    def test_undocumented_tx_still_defers_gross(self, vat_accrual_db):
        """No recoverable VAT → net == gross (unchanged behavior)."""
        vat_accrual_db.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, currency, tx_date, booking_date, amount, "
            "counterparty_name, account_code, import_batch) "
            "VALUES (11, 'BE00TEST', 'EUR', '2025-03-01', '2025-03-01', "
            "'-1000.00', 'Other', '5500', 'test')"
        )
        create_journal_entry(
            vat_accrual_db,
            "2025-03-01",
            "ACH",
            "Bank: Other",
            [
                JournalEntryLine("615", Decimal("1000"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("1000")),
            ],
            bank_transaction_id=11,
        )
        vat_accrual_db.commit()
        result = create_accrual(
            vat_accrual_db, 11, "forward", Decimal("100"), username="tester", reason="cover period"
        )
        assert result["amount"] == "1000.00"


class TestAccrualDriftAudit:
    """accrual_drift_audit flags accruals whose frozen amount no longer matches
    the underlying bank transaction's current VAT-expanded net base."""

    def test_no_drift_when_consistent(self, accrual_db):
        create_accrual(
            accrual_db, 1, "forward", Decimal("50"), username="tester", reason="cover period"
        )
        assert accrual_drift_audit(accrual_db, 2025) == []
        assert accrual_drift_audit(accrual_db, 2026) == []

    def test_drift_after_document_matched(self, accrual_db):
        """Accrue an undocumented tx, then attach a VAT document → drift surfaces."""
        add_account(accrual_db, "411", "TVA à récupérer", "asset")
        # Bank tx 1 (-1000, account 6110) is accrued while undocumented.
        result = create_accrual(
            accrual_db, 1, "forward", Decimal("100"), username="tester", reason="cover period"
        )
        assert result["amount"] == "1000.00"
        assert accrual_drift_audit(accrual_db, 2025) == []

        # Now a 826.45 + 173.55 (21%) invoice is matched to it after the fact.
        entry_id = accrual_db.execute(
            "SELECT id FROM journal_entries WHERE bank_transaction_id = 1"
        ).fetchone()["id"]
        accrual_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, "
            "amount_incl_vat, source_file) "
            "VALUES ('d2', 'c2', 'purchase_invoice', 'Supplier A', 'INV-9', "
            "'2025-06-15', '826.45', '173.55', '1000.00', 'f.pdf')"
        )
        accrual_db.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES ('d2', '0.21', '826.45', '173.55', '82')"
        )
        accrual_db.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, "
            "allocated_amount, journal_entry_id) VALUES (1, 'd2', '1000.00', ?)",
            (entry_id,),
        )
        accrual_db.commit()

        drift = accrual_drift_audit(accrual_db, 2025)
        assert len(drift) == 1
        d = drift[0]
        assert d["id"] == result["id"]
        assert d["stored_amount"] == "1000.00"
        assert d["expected_amount"] == "826.45"
        assert d["delta"] == "173.55"
        assert d["error"] is None

    def test_drift_cleared_by_recreate(self, accrual_db):
        add_account(accrual_db, "411", "TVA à récupérer", "asset")
        result = create_accrual(
            accrual_db, 1, "forward", Decimal("100"), username="tester", reason="cover period"
        )
        entry_id = accrual_db.execute(
            "SELECT id FROM journal_entries WHERE bank_transaction_id = 1"
        ).fetchone()["id"]
        accrual_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, "
            "amount_incl_vat, source_file) "
            "VALUES ('d2', 'c2', 'purchase_invoice', 'Supplier A', 'INV-9', "
            "'2025-06-15', '826.45', '173.55', '1000.00', 'f.pdf')"
        )
        accrual_db.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES ('d2', '0.21', '826.45', '173.55', '82')"
        )
        accrual_db.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, "
            "allocated_amount, journal_entry_id) VALUES (1, 'd2', '1000.00', ?)",
            (entry_id,),
        )
        accrual_db.commit()
        assert len(accrual_drift_audit(accrual_db, 2025)) == 1

        delete_accrual(accrual_db, result["id"], username="tester", reason="test")
        recreated = create_accrual(
            accrual_db, 1, "forward", Decimal("100"), username="tester", reason="cover period"
        )
        assert recreated["amount"] == "826.45"
        assert accrual_drift_audit(accrual_db, 2025) == []


class TestAccrualDriftInAudit:
    """The drift audit is registered in run_audit, so it reaches the Sanity tab.

    Before this, accrual_drift_audit() was only reachable from the year-end
    dashboard page for the year being viewed — a drifted accrual could sit
    unnoticed indefinitely.
    """

    def _drift_check(self, conn, year):
        from komptine.audit import run_audit

        return [c for c in run_audit(conn, year=year).checks if c.name == "Accrual drift"][0]

    def test_audit_passes_when_no_drift(self, accrual_db):
        create_accrual(
            accrual_db, 1, "forward", Decimal("50"), username="tester", reason="cover period"
        )
        assert self._drift_check(accrual_db, 2025).passed

    def test_audit_flags_drifted_accrual(self, accrual_db):
        add_account(accrual_db, "411", "TVA à récupérer", "asset")
        result = create_accrual(
            accrual_db, 1, "forward", Decimal("100"), username="tester", reason="cover period"
        )
        entry_id = accrual_db.execute(
            "SELECT id FROM journal_entries WHERE bank_transaction_id = 1"
        ).fetchone()["id"]
        accrual_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, "
            "amount_incl_vat, source_file) "
            "VALUES ('d2', 'c2', 'purchase_invoice', 'Supplier A', 'INV-9', "
            "'2025-06-15', '826.45', '173.55', '1000.00', 'f.pdf')"
        )
        accrual_db.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES ('d2', '0.21', '826.45', '173.55', '82')"
        )
        accrual_db.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, "
            "allocated_amount, journal_entry_id) VALUES (1, 'd2', '1000.00', ?)",
            (entry_id,),
        )
        accrual_db.commit()

        check = self._drift_check(accrual_db, 2025)
        assert not check.passed
        assert check.severity == "warning"
        assert f"#{result['id']}" in check.details
        assert "826.45" in check.details

    def test_audit_flags_accrual_whose_account_was_rebooked(self, accrual_db):
        """The usual failure mode: the tx is rebooked, so the frozen account has no base."""
        add_account(accrual_db, "6120", "Eau", "expense")
        result = create_accrual(
            accrual_db, 1, "forward", Decimal("100"), username="tester", reason="cover period"
        )
        accrual_db.execute(
            "UPDATE journal_entry_lines SET account_code = '6120' "
            "WHERE account_code = '6110' AND entry_id = "
            "(SELECT id FROM journal_entries WHERE bank_transaction_id = 1)"
        )
        accrual_db.commit()

        check = self._drift_check(accrual_db, 2025)
        assert not check.passed
        assert f"#{result['id']}" in check.details

    def test_audit_skips_drift_without_year_scope(self, accrual_db):
        create_accrual(
            accrual_db, 1, "forward", Decimal("50"), username="tester", reason="cover period"
        )
        from komptine.audit import run_audit

        check = [c for c in run_audit(accrual_db).checks if c.name == "Accrual drift"][0]
        assert check.passed
        assert "no year scope" in check.details


class TestAccrualPnlAccountResync:
    """Re-accounting an accrual's entry keeps accruals.pnl_account in step.

    accrual_drift_audit resolves the current net base *through* pnl_account, so a
    stale value would surface later as phantom drift instead of erroring at the
    moment of the edit: lines moved to another P&L account must not leave the
    column behind.
    """

    def _rebook(self, conn, entry_id, old, new):
        from komptine.journal import get_journal_entry, update_journal_entry

        entry = get_journal_entry(conn, entry_id)
        lines = [
            JournalEntryLine(
                new if ln.account_code == old else ln.account_code, ln.debit, ln.credit
            )
            for ln in entry.lines
        ]
        update_journal_entry(
            conn, entry_id, entry.entry_date, entry.journal_code, entry.description, lines
        )
        conn.commit()

    def test_rebooking_the_bank_entry_resyncs_pnl_account(self, accrual_db):
        add_account(accrual_db, "6145", "Location de voitures court terme", "expense")
        create_accrual(
            accrual_db,
            bank_transaction_id=1,
            direction="forward",
            percentage=Decimal("100"),
            username="tester",
            reason="cover period",
        )
        accrual_db.commit()
        assert list_accruals(accrual_db, 2025)[0]["pnl_account"] == "6110"

        bank_entry = accrual_db.execute(
            "SELECT id FROM journal_entries WHERE bank_transaction_id = 1"
        ).fetchone()["id"]
        self._rebook(accrual_db, bank_entry, "6110", "6145")

        assert list_accruals(accrual_db, 2025)[0]["pnl_account"] == "6145"
        # The audit resolves through pnl_account — a stale value would drift.
        assert accrual_drift_audit(accrual_db, 2025) == []
        assert accrual_drift_audit(accrual_db, 2026) == []

    def test_rebooking_an_od_leg_resyncs_pnl_account(self, accrual_db):
        add_account(accrual_db, "6145", "Location de voitures court terme", "expense")
        create_accrual(
            accrual_db,
            bank_transaction_id=1,
            direction="forward",
            percentage=Decimal("100"),
            username="tester",
            reason="cover period",
        )
        accrual_db.commit()
        acc = list_accruals(accrual_db, 2025)[0]

        self._rebook(accrual_db, acc["entry_id_source"], "6110", "6145")
        assert list_accruals(accrual_db, 2025)[0]["pnl_account"] == "6145"

    def test_ambiguous_edit_leaves_pnl_account_alone(self, accrual_db):
        """Two candidate P&L lines: don't guess — leave it for the audit."""
        add_account(accrual_db, "6145", "Location de voitures court terme", "expense")
        create_accrual(
            accrual_db,
            bank_transaction_id=1,
            direction="forward",
            percentage=Decimal("100"),
            username="tester",
            reason="cover period",
        )
        accrual_db.commit()
        acc = list_accruals(accrual_db, 2025)[0]

        from komptine.journal import update_journal_entry

        update_journal_entry(
            accrual_db,
            acc["entry_id_source"],
            "2025-12-31",
            "OD",
            "split across two expense accounts",
            [
                JournalEntryLine("6110", Decimal("400"), Decimal("0")),
                JournalEntryLine("6145", Decimal("600"), Decimal("0")),
                JournalEntryLine("490", Decimal("0"), Decimal("1000")),
            ],
        )
        accrual_db.commit()
        assert list_accruals(accrual_db, 2025)[0]["pnl_account"] == "6110"


class TestAccrualDriftBlocksClose:
    """A drifted accrual is a close-blocking error, not an overridable warning.

    Snapshotting a year whose accrual defers an amount that no longer matches
    the cost it defers freezes a wrong cut-off into the annual accounts.
    """

    def test_readiness_reports_drift_as_error(self, accrual_db):
        from komptine.year_close import readiness_check

        add_account(accrual_db, "6120", "Eau", "expense")
        create_accrual(
            accrual_db, 1, "forward", Decimal("100"), username="tester", reason="cover period"
        )
        accrual_db.execute(
            "UPDATE journal_entry_lines SET account_code = '6120' "
            "WHERE account_code = '6110' AND entry_id = "
            "(SELECT id FROM journal_entries WHERE bank_transaction_id = 1)"
        )
        accrual_db.commit()

        readiness = readiness_check(accrual_db, 2025)
        assert not readiness["ready"]
        assert any(e["name"] == "Accrual drift" for e in readiness["errors"])
        assert not any(w["name"] == "Accrual drift" for w in readiness["warnings"])

    def test_consistent_accrual_is_not_a_readiness_error(self, accrual_db):
        from komptine.year_close import readiness_check

        create_accrual(
            accrual_db, 1, "forward", Decimal("50"), username="tester", reason="cover period"
        )
        readiness = readiness_check(accrual_db, 2025)
        assert not any(e["name"] == "Accrual drift" for e in readiness["errors"])
