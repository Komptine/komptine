"""Tests for audit checks."""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest

from komptine import audit
from komptine.accounts import add_account
from komptine.audit import run_audit
from komptine.fx import set_rate
from komptine.journal import JournalEntryLine, create_journal_entry, update_journal_entry
from komptine.matching import book_bank_transaction


@pytest.fixture
def clean_db(db_conn):
    """DB with clean, valid data."""
    # An SRL: 10.000 of equity would trip art. 7:229's €61.500 floor for an NV.
    db_conn.execute("INSERT INTO company_info (key, value) VALUES ('legal_form', 'app')")
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")

    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("10000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("10000")),
        ],
    )
    db_conn.commit()
    return db_conn


def test_audit_clean_db_passes(clean_db):
    result = run_audit(clean_db)
    assert result.passed
    assert len(result.errors) == 0
    assert len(result.warnings) == 0


def test_audit_clean_db_with_year_passes(clean_db):
    """Passing a year still works on a clean DB."""
    result = run_audit(clean_db, year=2025)
    assert result.passed


def test_audit_year_scopes_checks(clean_db):
    """Annual checks for a different year should not see 2025 data."""
    result = run_audit(clean_db, year=2024)
    assert result.passed


def test_audit_cross_currency_entry_not_flagged(clean_db):
    """Cross-currency entry (BTC debit, USD credit) should not be flagged as unbalanced."""
    from komptine.audit import _check_balanced_entries

    add_account(clean_db, "5101", "Crypto holdings", "asset")
    create_journal_entry(
        clean_db,
        "2025-06-01",
        "FIN",
        "Crypto-asset bought in USD",
        [
            JournalEntryLine(
                "5101",
                Decimal("0.5"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("0.5"),
            ),
            JournalEntryLine(
                "5101",
                Decimal("0"),
                Decimal("20000.00"),
                original_currency="USD",
                original_amount=Decimal("20000.00"),
            ),
        ],
    )
    clean_db.commit()

    check = _check_balanced_entries(clean_db, year=2025)
    assert check.passed, f"Cross-currency entry wrongly flagged: {check.details}"


def test_audit_eur_vs_foreign_currency_not_flagged(clean_db):
    """A EUR line (NULL original_currency) offset by a USD line is cross-currency.

    E.g. an EUR payment reclassed onto a USD account at an FX rate (4890 EUR
    debit -> 4892 USD credit): the native amounts are not comparable, so the entry
    must not be flagged even though only one line carries a non-NULL currency.
    """
    from komptine.audit import _check_balanced_entries

    add_account(clean_db, "4890", "Compte courant associé", "liability")
    add_account(clean_db, "4892", "Intérêts courus USD", "liability")
    create_journal_entry(
        clean_db,
        "2025-06-01",
        "FIN",
        "Cross-currency reclass EUR 1000 -> USD 1100 @ 1.10",
        [
            JournalEntryLine(
                "4890",
                Decimal("1000"),
                Decimal("0"),
                original_currency="EUR",
                original_amount=Decimal("1000"),
            ),
            JournalEntryLine(
                "4892",
                Decimal("0"),
                Decimal("1100"),
                original_currency="USD",
                original_amount=Decimal("1100"),
            ),
        ],
    )
    # The EUR side may also be stored with NULL original_currency (EUR default).
    clean_db.execute(
        "UPDATE journal_entry_lines SET original_currency = NULL WHERE account_code = '4890'"
    )
    clean_db.commit()

    check = _check_balanced_entries(clean_db, year=2025)
    assert check.passed, f"EUR-vs-foreign entry wrongly flagged: {check.details}"


def test_audit_same_currency_imbalance_still_detected(clean_db):
    """An entry where all lines share one currency but D != C is still caught."""
    from komptine.audit import _check_balanced_entries

    add_account(clean_db, "5500", "Bank USD", "asset")
    add_account(clean_db, "4163", "Receivable USD", "asset")
    # Dedicated entry so the imbalance is genuinely single-currency (USD only),
    # not contaminated by the fixture's EUR opening entry.
    cur = clean_db.execute(
        "INSERT INTO journal_entries (entry_date, journal_code, description) "
        "VALUES ('2025-02-01', 'FIN', 'USD imbalance')"
    )
    eid = cur.lastrowid
    clean_db.execute(
        "INSERT INTO journal_entry_lines "
        "(entry_id, account_code, debit, credit, original_currency, original_amount) "
        "VALUES (?, '5500', '1000', '0', 'USD', '1000')",
        (eid,),
    )
    clean_db.execute(
        "INSERT INTO journal_entry_lines "
        "(entry_id, account_code, debit, credit, original_currency, original_amount) "
        "VALUES (?, '4163', '0', '500', 'USD', '500')",
        (eid,),
    )
    clean_db.commit()

    check = _check_balanced_entries(clean_db, year=2025)
    assert not check.passed, "Same-currency imbalance should be detected"


def test_audit_detects_orphaned_lines(clean_db):
    """Manually insert an orphaned journal entry line (FK off to simulate corruption)."""
    clean_db.execute("PRAGMA foreign_keys=OFF")
    clean_db.execute(
        "INSERT INTO journal_entry_lines "
        "(entry_id, account_code, debit, credit) "
        "VALUES (9999, '550', '100', '0')"
    )
    clean_db.commit()
    clean_db.execute("PRAGMA foreign_keys=ON")

    result = run_audit(clean_db)
    orphan_check = [c for c in result.checks if c.name == "Orphaned lines"]
    assert len(orphan_check) == 1
    assert not orphan_check[0].passed
    assert orphan_check[0].scope == "global"


def test_audit_detects_invalid_account_ref(clean_db):
    """Manually insert a line with non-existent account (FK off to simulate corruption)."""
    clean_db.execute("PRAGMA foreign_keys=OFF")
    clean_db.execute(
        "INSERT INTO journal_entry_lines "
        "(entry_id, account_code, debit, credit) "
        "VALUES (1, '9999', '100', '0')"
    )
    clean_db.commit()
    clean_db.execute("PRAGMA foreign_keys=ON")

    result = run_audit(clean_db)
    acct_check = [c for c in result.checks if c.name == "Valid account references"]
    assert len(acct_check) == 1
    assert not acct_check[0].passed
    assert acct_check[0].scope == "global"


def test_audit_warns_when_asset_posting_not_in_register(clean_db):
    """Posting to account 221 without a fixed_assets row triggers the warning."""
    add_account(clean_db, "221", "Constructions", "asset")
    add_account(clean_db, "440", "Fournisseurs", "liability")
    create_journal_entry(
        clean_db,
        "2025-02-15",
        "ACH",
        "Travaux",
        [
            JournalEntryLine("221", Decimal("5000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("5000")),
        ],
    )
    clean_db.commit()

    result = run_audit(clean_db, year=2025)
    cov = next(c for c in result.checks if c.name == "Fixed-asset register coverage")
    assert not cov.passed
    assert "221" in cov.details
    assert cov.severity == "warning"


def test_audit_asset_check_scoped_by_year(clean_db):
    """Checking a different year should not see 2025 asset posting."""
    add_account(clean_db, "221", "Constructions", "asset")
    add_account(clean_db, "440", "Fournisseurs", "liability")
    create_journal_entry(
        clean_db,
        "2025-02-15",
        "ACH",
        "Travaux",
        [
            JournalEntryLine("221", Decimal("5000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("5000")),
        ],
    )
    clean_db.commit()

    result = run_audit(clean_db, year=2024)
    cov = next(c for c in result.checks if c.name == "Fixed-asset register coverage")
    assert cov.passed


def test_audit_passes_when_register_matches_postings(clean_db):
    """Once the asset is registered, the warning clears."""
    add_account(clean_db, "221", "Constructions", "asset")
    add_account(clean_db, "6300", "Dotation amort.", "expense")
    add_account(clean_db, "2209", "Amort. constructions", "asset")
    add_account(clean_db, "440", "Fournisseurs", "liability")
    create_journal_entry(
        clean_db,
        "2025-02-15",
        "ACH",
        "Travaux",
        [
            JournalEntryLine("221", Decimal("5000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("5000")),
        ],
    )
    clean_db.execute(
        "INSERT INTO fixed_assets "
        "(label, asset_account, depreciation_account, accumulated_account, "
        " acquisition_date, acquisition_cost, useful_life_years, method, residual_value) "
        "VALUES ('Travaux 2025', '221', '6300', '2209', '2025-02-15', '5000', 33, 'linear', '0')"
    )
    clean_db.commit()

    result = run_audit(clean_db)
    cov = next(c for c in result.checks if c.name == "Fixed-asset register coverage")
    assert cov.passed


# --- Fixed-asset depreciation booked ---


def _fa_dep_accounts(conn):
    add_account(conn, "240", "Mobilier et matériel", "asset")
    add_account(conn, "2409", "Amort. mobilier et matériel", "asset")
    add_account(conn, "6302", "Dotations amort. corporelles", "expense")
    add_account(conn, "440", "Fournisseurs", "liability")


def _fa_dep_insert_asset(conn, acquisition_date="2025-01-01"):
    """Register a 1200 EUR / 3-year straight-line asset.

    Acquired Jan 1 → pro rata fraction 1, so the expected annual dotation is
    exactly 400.00 EUR from the acquisition year on.
    """
    conn.execute(
        "INSERT INTO fixed_assets "
        "(label, asset_account, depreciation_account, accumulated_account, "
        " acquisition_date, acquisition_cost, useful_life_years, method, residual_value) "
        "VALUES ('Laptop', '240', '6302', '2409', ?, '1200', 3, 'linear', '0')",
        (acquisition_date,),
    )


def _fa_dep_book_dotation(conn, amount, entry_date="2025-12-31"):
    create_journal_entry(
        conn,
        entry_date,
        "OD",
        "Dotations aux amortissements",
        [
            JournalEntryLine("6302", Decimal(amount), Decimal("0")),
            JournalEntryLine("2409", Decimal("0"), Decimal(amount)),
        ],
    )


def test_fa_depreciation_no_dotation_booked_passes(clean_db):
    """Nothing booked is NORMAL: report-time injection covers the register in full.

    The check does not call this an error: a routine year-end 63x OD is not required —
    booking one only displaces injection and changes no reported figure.
    """
    _fa_dep_accounts(clean_db)
    _fa_dep_insert_asset(clean_db)
    clean_db.commit()

    result = run_audit(clean_db, year=2025)
    check = next(c for c in result.checks if c.name == "Fixed-asset depreciation booked")
    assert check.passed
    assert "400.00" in check.details
    assert "injected in full" in check.details


def test_fa_depreciation_booked_matches_register_passes(clean_db):
    """Booked dotation equal to the register's expectation → pass."""
    from komptine.audit import _check_fixed_asset_depreciation_booked

    _fa_dep_accounts(clean_db)
    _fa_dep_insert_asset(clean_db)
    _fa_dep_book_dotation(clean_db, "400")
    clean_db.commit()

    check = _check_fixed_asset_depreciation_booked(clean_db, year=2025)
    assert check.passed
    assert "400.00" in check.details


def test_fa_depreciation_partial_booking_passes(clean_db):
    """Booked BELOW the register is fine — injection tops up the difference.

    This is what a disposal catch-up looks like.
    """
    from komptine.audit import _check_fixed_asset_depreciation_booked

    _fa_dep_accounts(clean_db)
    _fa_dep_insert_asset(clean_db)
    _fa_dep_book_dotation(clean_db, "350")
    clean_db.commit()

    check = _check_fixed_asset_depreciation_booked(clean_db, year=2025)
    assert check.passed
    assert "400.00" in check.details
    assert "350.00" in check.details


def test_fa_depreciation_over_booking_is_warning(clean_db):
    """Booked ABOVE the register → the shortfall floors at zero, excess hits the P&L."""
    from komptine.audit import _check_fixed_asset_depreciation_booked

    _fa_dep_accounts(clean_db)
    _fa_dep_insert_asset(clean_db)
    _fa_dep_book_dotation(clean_db, "500")
    clean_db.commit()

    check = _check_fixed_asset_depreciation_booked(clean_db, year=2025)
    assert not check.passed
    assert check.severity == "warning"
    assert "500.00" in check.details
    assert "400.00" in check.details


def test_fa_depreciation_off_register_account_is_error(clean_db):
    """A dotation on a 630x account the register does not name is DOUBLE-COUNTED.

    The injection tops up the register's own account (6302) in full and never
    sees the 6301 entry, so the charge reaches the P&L twice. A check that unions
    all 630x accounts on the booked side would pass this silently.
    """
    from komptine.audit import _check_fixed_asset_depreciation_booked

    _fa_dep_accounts(clean_db)
    add_account(clean_db, "6301", "Dotations amort. incorporelles", "expense")
    _fa_dep_insert_asset(clean_db)
    create_journal_entry(
        clean_db,
        "2025-12-31",
        "OD",
        "Dotation sur le mauvais compte",
        [
            JournalEntryLine("6301", Decimal("400"), Decimal("0")),
            JournalEntryLine("2409", Decimal("0"), Decimal("400")),
        ],
    )
    clean_db.commit()

    check = _check_fixed_asset_depreciation_booked(clean_db, year=2025)
    assert not check.passed
    assert check.severity == "error"
    assert "6301" in check.details
    assert "twice" in check.details


def test_fa_depreciation_empty_register_with_fa_balance_warns(clean_db):
    """Empty register but fixed-asset accounts carry a balance → warning."""
    from komptine.audit import _check_fixed_asset_depreciation_booked

    _fa_dep_accounts(clean_db)
    create_journal_entry(
        clean_db,
        "2025-03-01",
        "ACH",
        "Mobilier",
        [
            JournalEntryLine("240", Decimal("5000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("5000")),
        ],
    )
    clean_db.commit()

    check = _check_fixed_asset_depreciation_booked(clean_db, year=2025)
    assert not check.passed
    assert check.severity == "warning"
    assert "register is empty" in check.details
    assert "5000.00" in check.details


def test_fa_depreciation_empty_register_reads_the_gross_not_net_of_2409(clean_db):
    """An opening D 240 / C 2409 carries 5000 of fixed assets gross: the 2409
    contra must not cancel it out of the empty-register warning."""
    from komptine.audit import _check_fixed_asset_depreciation_booked

    _fa_dep_accounts(clean_db)
    create_journal_entry(
        clean_db,
        "2025-01-01",
        "OUV",
        "Opening — furniture fully depreciated",
        [
            JournalEntryLine("240", Decimal("5000"), Decimal("0")),
            JournalEntryLine("2409", Decimal("0"), Decimal("5000")),
        ],
    )
    clean_db.commit()

    check = _check_fixed_asset_depreciation_booked(clean_db, year=2025)
    assert not check.passed
    assert "5000.00" in check.details


def test_seeded_chart_labels_names_superseded_labels(clean_db):
    from komptine.audit import _check_seeded_chart_labels

    add_account(clean_db, "691", "Dotation à la réserve légale", "expense")
    add_account(clean_db, "130", "Réserve légale", "equity")
    create_journal_entry(
        clean_db,
        "2025-12-31",
        "OD",
        "Réserve légale",
        [
            JournalEntryLine("691", Decimal("500"), Decimal("0")),
            JournalEntryLine("130", Decimal("0"), Decimal("500")),
        ],
    )
    clean_db.commit()

    check = _check_seeded_chart_labels(clean_db)
    assert not check.passed
    assert check.severity == "warning"
    assert check.scope == "global"
    assert "691 «Dotation à la réserve légale» (in the chart: «Dotation à l'apport»)" in (
        check.details
    )
    assert "posted in 2025" in check.details
    assert check.years == ["2025"]


def test_seeded_chart_labels_errors_on_depreciation_in_class_28(clean_db):
    """Depreciation booked on the old 2812 «Amort. mobilier…» is filed in rubric 28
    as a negative financial fixed asset."""
    from komptine.audit import _check_seeded_chart_labels

    _fa_dep_accounts(clean_db)
    add_account(clean_db, "2812", "Amort. mobilier et matériel roulant (-)", "asset")
    create_journal_entry(
        clean_db,
        "2024-12-31",
        "OD",
        "Dotation",
        [
            JournalEntryLine("6302", Decimal("300"), Decimal("0")),
            JournalEntryLine("2812", Decimal("0"), Decimal("300")),
        ],
    )
    clean_db.commit()

    check = _check_seeded_chart_labels(clean_db)
    assert not check.passed
    assert check.severity == "error"
    assert "2812 is labelled as depreciation and carries a balance at the end of 2024" in (
        check.details
    )
    assert check.years == ["2024"]


def test_seeded_chart_labels_pass_on_the_current_chart(db_conn):
    from pathlib import Path

    from komptine.accounts import seed_accounts
    from komptine.audit import _check_seeded_chart_labels

    seed_accounts(db_conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
    assert _check_seeded_chart_labels(db_conn).passed


def test_fa_depreciation_empty_register_no_balances_passes(clean_db):
    """Nothing registered and no fixed-asset balances → nothing to depreciate."""
    from komptine.audit import _check_fixed_asset_depreciation_booked

    check = _check_fixed_asset_depreciation_booked(clean_db, year=2025)
    assert check.passed


def test_fa_depreciation_fully_depreciated_register_passes(clean_db):
    """expected == 0 with assets present (e.g. carry-over/fully depreciated) → pass.

    Mirrors the carry-over pattern: prior_accumulated_through_year equal to the
    audited year defers the engine's first charge to the next year, and any 63x
    entry booked in that year (imported from the prior system) must not warn.
    """
    from komptine.audit import _check_fixed_asset_depreciation_booked

    _fa_dep_accounts(clean_db)
    clean_db.execute(
        "INSERT INTO fixed_assets "
        "(label, asset_account, depreciation_account, accumulated_account, "
        " acquisition_date, acquisition_cost, useful_life_years, method, residual_value, "
        " prior_accumulated_depreciation, prior_accumulated_through_year) "
        "VALUES ('Carry-over', '240', '6302', '2409', '2024-03-01', '1200', 3, 'linear', "
        " '0', '400', 2025)"
    )
    _fa_dep_book_dotation(clean_db, "400")  # prior system's charge, re-created in-journal
    clean_db.commit()

    check = _check_fixed_asset_depreciation_booked(clean_db, year=2025)
    assert check.passed


def test_fa_depreciation_not_evaluated_without_year(clean_db):
    """year=None → neutral pass (the expectation is inherently annual)."""
    from komptine.audit import _check_fixed_asset_depreciation_booked

    _fa_dep_accounts(clean_db)
    _fa_dep_insert_asset(clean_db)
    clean_db.commit()

    check = _check_fixed_asset_depreciation_booked(clean_db, year=None)
    assert check.passed


# --- Bank↔document amount consistency ---


@pytest.fixture
def vat_db(db_conn):
    """DB with accounts, periods, bank transaction, and document for consistency tests."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "411", "TVA à récupérer", "asset")
    add_account(db_conn, "451", "TVA à payer", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "659", "Charges financières diverses", "expense")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "700", "Ventes", "income")

    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    db_conn.commit()
    return db_conn


def _ensure_test_entity(conn):
    """Ensure a 'Test Corp' entity exists and return its id."""
    row = conn.execute("SELECT id FROM entities WHERE name = 'Test Corp'").fetchone()
    if row:
        return row["id"]
    conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Test Corp', 'supplier')")
    return conn.execute("SELECT last_insert_rowid()").fetchone()[0]


def _insert_bank_tx(conn, tx_id, amount, tx_date="2025-01-15"):
    """Insert a bank transaction with a given ID and amount."""
    entity_id = _ensure_test_entity(conn)
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            tx_id,
            "BE123",
            tx_date,
            tx_date,
            str(amount),
            "Test Corp",
            f"REF{tx_id}",
            "batch1",
            "550",
            entity_id,
        ),
    )


def _insert_document(conn, doc_id, excl_vat, vat, incl_vat, doc_date="2025-01-10"):
    """Insert a document with given amounts."""
    entity_id = _ensure_test_entity(conn)
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            doc_id,
            f"hash_{doc_id}",
            "purchase_invoice",
            "Test Corp",
            f"INV-{doc_id}",
            doc_date,
            str(excl_vat),
            str(vat),
            str(incl_vat),
            "test.pdf",
            entity_id,
        ),
    )


def _insert_allocation(conn, tx_id, doc_id, amount, entry_id=None):
    """Insert an allocation linking a bank TX to a document."""
    conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, ?, ?, ?)",
        (tx_id, doc_id, str(amount), entry_id),
    )


def _get_amount_check(result):
    """Extract the amount consistency check from audit results."""
    checks = [c for c in result.checks if c.name == "Bank↔document amount consistency"]
    assert len(checks) == 1
    return checks[0]


def test_amount_consistency_no_allocations(vat_db):
    """No allocations → check passes trivially."""
    result = run_audit(vat_db)
    check = _get_amount_check(result)
    assert check.passed
    assert "No fully-matched" in check.details


def test_amount_consistency_correct_split(vat_db):
    """Bank TX booked with matching document gross passes the check."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    vat_db.commit()

    book_bank_transaction(vat_db, 1, "6110", document_id="doc1")
    vat_db.commit()

    result = run_audit(vat_db)
    check = _get_amount_check(result)
    assert check.passed
    assert "1 fully-matched pairs verified" in check.details


def test_amount_consistency_correct_no_vat(vat_db):
    """Document with zero VAT booked as 2-line entry passes the check."""
    _insert_bank_tx(vat_db, 1, "-100.00")
    _insert_document(vat_db, "doc1", "100.00", "0.00", "100.00")
    vat_db.commit()

    book_bank_transaction(vat_db, 1, "6110", document_id="doc1")
    vat_db.commit()

    result = run_audit(vat_db)
    check = _get_amount_check(result)
    assert check.passed


def test_amount_consistency_matching_amounts_pass(vat_db):
    """Entry booked without document, then document with matching gross linked → passes."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    vat_db.commit()

    entry_id = book_bank_transaction(vat_db, 1, "6110")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"), entry_id)
    vat_db.commit()

    result = run_audit(vat_db)
    check = _get_amount_check(result)
    assert check.passed


def test_amount_consistency_multiple_correct_entries(vat_db):
    """Multiple correctly-booked entries all pass."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_bank_tx(vat_db, 2, "-106.00", tx_date="2025-02-01")
    _insert_document(vat_db, "doc2", "100.00", "6.00", "106.00")
    vat_db.commit()

    book_bank_transaction(vat_db, 1, "6110", document_id="doc1")
    book_bank_transaction(vat_db, 2, "6110", document_id="doc2")
    vat_db.commit()

    result = run_audit(vat_db)
    check = _get_amount_check(result)
    assert check.passed
    assert "2 fully-matched pairs verified" in check.details


def test_amount_consistency_ignores_not_invoice_documents(vat_db):
    """A statement of account settled in tranches is not held to bank == gross.

    An SPF *avis de paiement* in miniature: an excluded
    document (``not_invoice_or_assimilated``) states a running balance that a
    single payment is not meant to equal, so the pair is none of this check's
    business — exactly as ``_check_partially_allocated_documents`` already
    treats it.
    """
    _insert_bank_tx(vat_db, 1, "-200.00")
    _insert_document(vat_db, "doc1", "500.00", "0.00", "500.00")
    vat_db.execute("UPDATE documents SET not_invoice_or_assimilated = 1 WHERE id = 'doc1'")
    vat_db.commit()

    entry_id = book_bank_transaction(vat_db, 1, "6110")
    _insert_allocation(vat_db, 1, "doc1", Decimal("200.00"), entry_id)
    vat_db.commit()

    check = _get_amount_check(run_audit(vat_db))
    assert check.passed
    # And the same pair IS flagged while the document is a normal invoice.
    vat_db.execute("UPDATE documents SET not_invoice_or_assimilated = 0 WHERE id = 'doc1'")
    vat_db.commit()
    assert not _get_amount_check(run_audit(vat_db)).passed


def test_amount_consistency_detects_amount_mismatch(vat_db):
    """Bank TX amount doesn't match document total → flagged."""
    _insert_bank_tx(vat_db, 1, "-200.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    vat_db.commit()

    entry_id = book_bank_transaction(vat_db, 1, "6110")
    _insert_allocation(vat_db, 1, "doc1", Decimal("200.00"), entry_id)
    vat_db.commit()

    result = run_audit(vat_db)
    check = _get_amount_check(result)
    assert not check.passed
    assert "bank≠doc gross" in check.details


def test_amount_consistency_writeoff_vat_line_passes(vat_db):
    """Cent gap absorbed on the document side via a WRITEOFF VAT line.

    The document's amount_incl_vat is adjusted to the amount actually paid,
    with a WRITEOFF line (0% rate) carrying the difference — so the 1:1
    consistency check sees bank == doc gross.
    """
    _insert_bank_tx(vat_db, 1, "-121.07")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.07")
    vat_db.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('doc1', '0.00', '0.07', '0.00', 'WRITEOFF')"
    )
    vat_db.commit()

    book_bank_transaction(vat_db, 1, "6110", document_id="doc1")
    vat_db.commit()

    result = run_audit(vat_db)
    check = _get_amount_check(result)
    assert check.passed


def test_amount_consistency_tolerance(vat_db):
    """A mismatch beyond 0.01 without write-off is flagged."""
    _insert_bank_tx(vat_db, 1, "-121.02")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    vat_db.commit()

    entry_id = book_bank_transaction(vat_db, 1, "6110")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.02"), entry_id)
    vat_db.commit()

    result = run_audit(vat_db)
    check = _get_amount_check(result)
    assert not check.passed


def test_amount_consistency_scoped_by_year(vat_db):
    """Check scoped to a different year should not flag 2025 mismatches."""
    _insert_bank_tx(vat_db, 1, "-200.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    vat_db.commit()

    entry_id = book_bank_transaction(vat_db, 1, "6110")
    _insert_allocation(vat_db, 1, "doc1", Decimal("200.00"), entry_id)
    vat_db.commit()

    result = run_audit(vat_db, year=2024)
    check = _get_amount_check(result)
    assert check.passed


# --- Allocations to voided documents ---


def test_audit_detects_allocation_to_voided_doc(vat_db):
    """Allocation pointing to a voided document triggers error."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.execute("UPDATE documents SET is_void = 1 WHERE id = 'doc1'")
    vat_db.commit()

    result = run_audit(vat_db)
    check = next(c for c in result.checks if c.name == "Allocations to voided documents")
    assert not check.passed
    assert "1 allocations" in check.details


def test_audit_passes_no_voided_allocations(vat_db):
    """No voided-doc allocations → check passes."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.commit()

    result = run_audit(vat_db)
    check = next(c for c in result.checks if c.name == "Allocations to voided documents")
    assert check.passed


# --- Multiple documents per bank entry ---


def _get_multi_doc_check(result):
    return next(c for c in result.checks if c.name == "Multiple documents per bank entry")


def test_audit_balanced_multi_doc_passes(vat_db):
    """Balanced split (allocs sum to |bank amount|) passes as informational."""
    _insert_bank_tx(vat_db, 1, "-200.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_document(vat_db, "doc2", "65.29", "13.71", "79.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    _insert_allocation(vat_db, 1, "doc2", Decimal("79.00"))
    vat_db.commit()

    check = _get_multi_doc_check(run_audit(vat_db))
    assert check.passed
    assert "all balanced splits" in check.details


def test_audit_unbalanced_multi_doc_fails(vat_db):
    """Unbalanced split (allocs don't sum to |bank amount|) is an error."""
    _insert_bank_tx(vat_db, 1, "-200.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_document(vat_db, "doc2", "65.29", "13.71", "79.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    _insert_allocation(vat_db, 1, "doc2", Decimal("50.00"))
    vat_db.commit()

    check = _get_multi_doc_check(run_audit(vat_db))
    assert not check.passed
    assert "mismatched totals" in check.details


def test_audit_passes_single_doc_bank_entry(vat_db):
    """One document per bank entry passes."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.commit()

    check = _get_multi_doc_check(run_audit(vat_db))
    assert check.passed


# --- Document over-allocation ---


def _get_over_alloc_check(result):
    return next(c for c in result.checks if c.name == "Document over-allocation")


def test_audit_detects_document_over_allocation(vat_db):
    """Document allocated more than its total triggers error."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    _insert_bank_tx(vat_db, 2, "-121.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    vat_db.execute("DROP INDEX IF EXISTS idx_allocations_doc_unique")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    _insert_allocation(vat_db, 2, "doc1", Decimal("121.00"))
    vat_db.commit()

    check = _get_over_alloc_check(run_audit(vat_db))
    assert not check.passed
    assert "1 documents over-allocated" in check.details


def test_audit_passes_doc_split_across_two_txs_exact(vat_db):
    """Document split across two bank transactions within total passes."""
    _insert_bank_tx(vat_db, 1, "-60.00")
    _insert_bank_tx(vat_db, 2, "-61.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    vat_db.execute("DROP INDEX IF EXISTS idx_allocations_doc_unique")
    _insert_allocation(vat_db, 1, "doc1", Decimal("60.00"))
    _insert_allocation(vat_db, 2, "doc1", Decimal("61.00"))
    vat_db.commit()

    check = _get_over_alloc_check(run_audit(vat_db))
    assert check.passed


def test_fx_over_allocation_uses_payment_date_rate(vat_db):
    """A USD invoice paid at its own day's rate is not flagged (10% band)."""
    set_rate(vat_db, "USD", "EUR", "2025-01-15", Decimal("0.92"))
    set_rate(vat_db, "USD", "EUR", "2025-12-31", Decimal("0.80"))
    _insert_bank_tx(vat_db, 1, "-920.00", tx_date="2025-01-20")
    _insert_fx_document(vat_db, "doc1", "USD", "1000.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("920.00"))
    vat_db.commit()

    assert _get_over_alloc_check(run_audit(vat_db)).passed


def test_fx_same_currency_allocation_not_translated(vat_db):
    """A USD invoice paid from a USD account is compared as it stands."""
    set_rate(vat_db, "USD", "EUR", "2025-01-15", Decimal("0.80"))
    vat_db.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('US1', 'USD', '550')"
    )
    _insert_bank_tx(vat_db, 1, "-1000.00", tx_date="2025-01-20")
    vat_db.execute("UPDATE bank_transactions SET bank_account = 'US1', currency = 'USD' WHERE id=1")
    _insert_fx_document(vat_db, "doc1", "USD", "1000.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("1000.00"))
    vat_db.commit()

    # Translating the USD allocation as if it were EUR would read 1250 USD.
    assert _get_over_alloc_check(run_audit(vat_db)).passed


def test_fx_over_allocation_flagged_beyond_band(vat_db):
    """Paying 25% more than the invoice in EUR terms is flagged."""
    set_rate(vat_db, "USD", "EUR", "2025-01-15", Decimal("0.92"))
    _insert_bank_tx(vat_db, 1, "-1150.00", tx_date="2025-01-20")
    _insert_fx_document(vat_db, "doc1", "USD", "1000.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("1150.00"))
    vat_db.commit()

    check = _get_over_alloc_check(run_audit(vat_db))
    assert not check.passed
    assert "1250.00 USD at payment-date rates" in check.details


def test_fx_over_allocation_caught_below_face_value(vat_db):
    """A weak-currency invoice can be over-paid while the EUR sum stays under."""
    set_rate(vat_db, "USD", "EUR", "2025-01-15", Decimal("0.50"))
    _insert_bank_tx(vat_db, 1, "-900.00", tx_date="2025-01-20")
    _insert_fx_document(vat_db, "doc1", "USD", "1000.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("900.00"))
    vat_db.commit()

    # 900 EUR = 1800 USD against a 1000 USD invoice — the old face-value
    # pre-filter (900 < 1000) let this through.
    assert not _get_over_alloc_check(run_audit(vat_db)).passed


def test_fx_over_allocation_no_rate_uses_loose_band(vat_db):
    """Without a published rate the payment is compared at face value, 50% band."""
    _insert_bank_tx(vat_db, 1, "-1400.00", tx_date="2025-01-20")
    _insert_fx_document(vat_db, "doc1", "USD", "1000.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("1400.00"))
    vat_db.commit()

    assert _get_over_alloc_check(run_audit(vat_db)).passed

    _insert_bank_tx(vat_db, 2, "-200.00", tx_date="2025-01-21")
    vat_db.execute("DROP INDEX IF EXISTS idx_allocations_doc_unique")
    _insert_allocation(vat_db, 2, "doc1", Decimal("200.00"))
    vat_db.commit()

    check = _get_over_alloc_check(run_audit(vat_db))
    assert not check.passed
    assert "at payment-date rates" not in check.details


def test_fx_instalments_valued_at_their_own_dates(vat_db):
    """Two instalments across a moving rate are each valued at their own day."""
    set_rate(vat_db, "USD", "EUR", "2025-01-15", Decimal("1.00"))
    set_rate(vat_db, "USD", "EUR", "2025-06-01", Decimal("0.50"))
    _insert_bank_tx(vat_db, 1, "-500.00", tx_date="2025-01-20")
    _insert_bank_tx(vat_db, 2, "-250.00", tx_date="2025-06-10")
    _insert_fx_document(vat_db, "doc1", "USD", "1000.00")
    vat_db.execute("DROP INDEX IF EXISTS idx_allocations_doc_unique")
    _insert_allocation(vat_db, 1, "doc1", Decimal("500.00"))
    _insert_allocation(vat_db, 2, "doc1", Decimal("250.00"))
    vat_db.commit()

    # 500 USD + 500 USD = the invoice exactly; a single year-end rate would
    # have valued the pair at 1500 USD and flagged it.
    assert _get_over_alloc_check(run_audit(vat_db)).passed


def test_audit_passes_doc_single_allocation(vat_db):
    """One document allocated to one bank transaction passes."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.commit()

    check = _get_over_alloc_check(run_audit(vat_db))
    assert check.passed


# --- Documents with VAT but no document_vat_lines ---


def _get_missing_vat_lines_check(result):
    return next(c for c in result.checks if c.name == "Documents with VAT but no VAT lines")


def test_audit_detects_doc_with_vat_but_no_vat_lines(vat_db):
    """Document with non-zero vat_amount but no document_vat_lines triggers warning."""
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    vat_db.commit()

    check = _get_missing_vat_lines_check(run_audit(vat_db))
    assert not check.passed
    assert check.severity == "warning"
    assert "1 documents" in check.details
    assert "doc1" in check.details


def test_audit_passes_doc_with_vat_and_vat_lines(vat_db):
    """Document with vat_amount AND document_vat_lines passes."""
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    vat_db.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('doc1', '21', '100.00', '21.00', '82')"
    )
    vat_db.commit()

    check = _get_missing_vat_lines_check(run_audit(vat_db))
    assert check.passed


def test_audit_passes_doc_with_zero_vat_no_lines(vat_db):
    """Document with zero VAT and no vat_lines is fine — not flagged."""
    _insert_document(vat_db, "doc1", "100.00", "0.00", "100.00")
    vat_db.commit()

    check = _get_missing_vat_lines_check(run_audit(vat_db))
    assert check.passed


def test_audit_ignores_voided_docs_missing_vat_lines(vat_db):
    """Voided documents are excluded from the check."""
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    vat_db.execute("UPDATE documents SET is_void = 1 WHERE id = 'doc1'")
    vat_db.commit()

    check = _get_missing_vat_lines_check(run_audit(vat_db))
    assert check.passed


# --- Partial allocation: bank transactions ---


def _get_bank_alloc_check(result):
    return next(c for c in result.checks if c.name == "Bank transaction allocation coverage")


def test_bank_partial_allocation_detected(vat_db):
    """Bank TX with allocation < |amount| triggers warning."""
    _insert_bank_tx(vat_db, 1, "-200.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.commit()

    check = _get_bank_alloc_check(run_audit(vat_db))
    assert not check.passed
    assert check.severity == "warning"
    assert "1 partially allocated" in check.details


def test_bank_fully_allocated_passes(vat_db):
    """Bank TX with allocation == |amount| passes."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.commit()

    check = _get_bank_alloc_check(run_audit(vat_db))
    assert check.passed


def test_bank_over_allocated_is_error(vat_db):
    """Bank TX with allocation > |amount| triggers error."""
    _insert_bank_tx(vat_db, 1, "-100.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.commit()

    check = _get_bank_alloc_check(run_audit(vat_db))
    assert not check.passed
    assert check.severity == "error"
    assert "1 over-allocated" in check.details


def test_bank_partial_scoped_by_year(vat_db):
    """Partial allocation in 2025 is invisible when checking 2024."""
    _insert_bank_tx(vat_db, 1, "-200.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.commit()

    check = _get_bank_alloc_check(run_audit(vat_db, year=2024))
    assert check.passed


# --- Partial allocation: documents ---


def _get_doc_alloc_check(result):
    return next(c for c in result.checks if c.name == "Document allocation coverage")


def test_doc_partial_allocation_detected(vat_db):
    """Document with allocation < |amount_incl_vat| triggers warning."""
    _insert_bank_tx(vat_db, 1, "-60.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("60.00"))
    vat_db.commit()

    check = _get_doc_alloc_check(run_audit(vat_db))
    assert not check.passed
    assert check.severity == "warning"
    assert "1 partially allocated" in check.details


def test_doc_fully_allocated_passes(vat_db):
    """Document with allocation == |amount_incl_vat| passes."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.commit()

    check = _get_doc_alloc_check(run_audit(vat_db))
    assert check.passed


def test_doc_over_allocated_is_error(vat_db):
    """Document with allocation > |amount_incl_vat| triggers error."""
    _insert_bank_tx(vat_db, 1, "-200.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("200.00"))
    vat_db.commit()

    check = _get_doc_alloc_check(run_audit(vat_db))
    assert not check.passed
    assert check.severity == "error"
    assert "1 over-allocated" in check.details


def test_doc_partial_scoped_by_year(vat_db):
    """Partial allocation on a 2025 doc is invisible when checking 2024."""
    _insert_bank_tx(vat_db, 1, "-60.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("60.00"))
    vat_db.commit()

    check = _get_doc_alloc_check(run_audit(vat_db, year=2024))
    assert check.passed


# --- Partial allocation: foreign-currency documents (document-date rate + tolerance) ---


def _insert_fx_rate(conn, from_ccy, rate_date, rate):
    conn.execute(
        "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate) "
        "VALUES (?, 'EUR', ?, ?)",
        (from_ccy, rate_date, str(rate)),
    )


def _insert_fx_document(conn, doc_id, currency, incl_native, doc_date="2025-01-10"):
    """A foreign-currency purchase invoice (0% VAT, amount in native currency)."""
    _insert_document(conn, doc_id, incl_native, "0.00", incl_native, doc_date=doc_date)
    conn.execute("UPDATE documents SET currency = ? WHERE id = ?", (currency, doc_id))


def test_doc_fx_under_allocation_flagged_with_rate(vat_db):
    """FX doc allocated well below its document-date EUR value is flagged as partial."""
    # PLN 1000 @ 0.25 = EUR 250; allocated EUR 100 (60% short, > 20% tolerance).
    _insert_fx_rate(vat_db, "PLN", "2025-01-02", "0.25")
    _insert_bank_tx(vat_db, 1, "-100.00")
    _insert_fx_document(vat_db, "docpln", "PLN", "1000.00")
    _insert_allocation(vat_db, 1, "docpln", Decimal("100.00"))
    vat_db.commit()

    check = _get_doc_alloc_check(run_audit(vat_db))
    assert not check.passed
    assert check.severity == "warning"
    assert "1 partially allocated" in check.details
    assert "PLN≈EUR 250.00" in check.details


def test_doc_fx_within_tolerance_passes(vat_db):
    """FX doc allocated within 20% of its document-date EUR value passes."""
    # PLN 1000 @ 0.25 = EUR 250; allocated EUR 215 (14% short, within tolerance).
    _insert_fx_rate(vat_db, "PLN", "2025-01-02", "0.25")
    _insert_bank_tx(vat_db, 1, "-215.00")
    _insert_fx_document(vat_db, "docpln", "PLN", "1000.00")
    _insert_allocation(vat_db, 1, "docpln", Decimal("215.00"))
    vat_db.commit()

    check = _get_doc_alloc_check(run_audit(vat_db))
    assert check.passed


def test_doc_fx_uses_document_date_rate_not_year_end(vat_db):
    """A currency that drifts over the year is judged on the document's own date.

    A hotel folio in miniature: the same allocation reads
    short by more than the tolerance at the December rate and inside it at the
    rate effective when the invoice was issued.  The invoice was settled when it
    was issued, so December's rate would attribute to the payer a shortfall that
    is nothing but eleven months of drift.
    """
    # PLN 1000: 0.25 on the document's date (EUR 250, allocated 215 = 14% short,
    # inside tolerance) but 0.30 at year-end (EUR 300, 28% short, outside it).
    _insert_fx_rate(vat_db, "PLN", "2025-01-02", "0.25")
    _insert_fx_rate(vat_db, "PLN", "2025-12-31", "0.30")
    _insert_bank_tx(vat_db, 1, "-215.00")
    _insert_fx_document(vat_db, "docpln", "PLN", "1000.00")
    _insert_allocation(vat_db, 1, "docpln", Decimal("215.00"))
    vat_db.commit()

    check = _get_doc_alloc_check(run_audit(vat_db))
    assert check.passed


def test_doc_fx_no_rate_skipped(vat_db):
    """FX doc with no rate on or before its date is skipped, not falsely flagged."""
    # No PLN rate seeded: a native comparison (1000 vs 100) would look 'short',
    # but without a rate the check skips rather than false-flags.
    _insert_bank_tx(vat_db, 1, "-100.00")
    _insert_fx_document(vat_db, "docpln", "PLN", "1000.00")
    _insert_allocation(vat_db, 1, "docpln", Decimal("100.00"))
    vat_db.commit()

    check = _get_doc_alloc_check(run_audit(vat_db))
    assert check.passed


def test_doc_fx_rate_published_only_after_the_document_is_skipped(vat_db):
    """A rate dated after the document does not retro-convert it."""
    # The only PLN rate is the year-end one — nothing on or before 2025-01-10.
    _insert_fx_rate(vat_db, "PLN", "2025-12-31", "0.25")
    _insert_bank_tx(vat_db, 1, "-100.00")
    _insert_fx_document(vat_db, "docpln", "PLN", "1000.00")
    _insert_allocation(vat_db, 1, "docpln", Decimal("100.00"))
    vat_db.commit()

    check = _get_doc_alloc_check(run_audit(vat_db))
    assert check.passed


# --- Scope field ---


def test_annual_checks_have_annual_scope(clean_db):
    """All non-global checks should have scope='annual'."""
    result = run_audit(clean_db, year=2025)
    annual = [c for c in result.checks if c.scope == "annual"]
    global_ = [c for c in result.checks if c.scope == "global"]
    assert len(annual) > 0
    assert len(global_) > 0
    global_names = {c.name for c in global_}
    assert global_names == {
        "Orphaned lines",
        "Orphaned allocations",
        "Attributed but unbooked transactions",
        "Valid account references",
        "Seeded chart labels",
        "Mangled invoice numbers",
        "Balance sheet equation",
        "Net assets alarm bell (art. 7:228 / 7:229 / 5:153 CSA)",
        "Debt maturity reassessed (rubrics 17 / 42 / 42-48)",
        "Document dates plausible",
        "Derived component symmetry",
        "Sub-cent journal amounts",
        "VAT before the books: form to settle",
        "Entity backfill needed",
        "Entity VAT grid consistency",
        "B/S single-currency",
        "FX bank position coverage",
        "Allocation sign mismatches",
        "Implied VAT on offset transactions",
        "Offset account symmetry",
        "Offset over-explanation",
        "Excluded documents still funding a payment",
        "Invoices booked unpaid and their payments",
    }


# --- Internal transfers scoped by year ---


def test_internal_transfers_scoped_by_year(clean_db):
    """580 imbalance in one year should not fail when checking another year."""
    add_account(clean_db, "580", "Virements internes", "asset")
    create_journal_entry(
        clean_db,
        "2025-06-01",
        "FIN",
        "Transfer out",
        [
            JournalEntryLine("580", Decimal("1000"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("1000")),
        ],
    )
    clean_db.commit()

    result_2025 = run_audit(clean_db, year=2025)
    check_2025 = next(c for c in result_2025.checks if c.name == "Internal transfers balance (580)")
    assert not check_2025.passed

    result_2024 = run_audit(clean_db, year=2024)
    check_2024 = next(c for c in result_2024.checks if c.name == "Internal transfers balance (580)")
    assert check_2024.passed


# --- Entity backfill needed ---


def _get_backfill_check(result):
    return next(c for c in result.checks if c.name == "Entity backfill needed")


def _seed_entity_with_iban(conn, name, iban):
    """Create an entity, alias, and entity_ibans entry."""
    conn.execute("INSERT INTO entities (name, entity_type) VALUES (?, 'supplier')", (name,))
    entity_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (?, ?, 'manual')",
        (entity_id, name),
    )
    conn.execute(
        "INSERT INTO entity_ibans (entity_id, iban) VALUES (?, ?)",
        (entity_id, iban),
    )
    return entity_id


def test_backfill_check_passes_when_nothing_linkable(clean_db):
    """No unlinked records → check passes."""
    check = _get_backfill_check(run_audit(clean_db))
    assert check.passed
    assert check.scope == "global"


def test_backfill_check_detects_linkable_by_iban(clean_db):
    """Bank tx with NULL entity_id but matching IBAN in entity_ibans → warning."""
    _seed_entity_with_iban(clean_db, "Acme", "BE12345")
    clean_db.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE99', 'EUR', '550')"
    )
    clean_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "counterparty_account, bank_ref, import_batch, account_code) "
        "VALUES ('BE99', '2025-01-01', '2025-01-01', '-100', 'Someone', "
        "'BE12345', 'REF1', 'b1', '550')"
    )
    clean_db.commit()

    check = _get_backfill_check(run_audit(clean_db))
    assert not check.passed
    assert "1 bank txs by IBAN" in check.details


def test_backfill_check_detects_linkable_by_alias(clean_db):
    """Bank tx with NULL entity_id but counterparty_name matching an alias → warning."""
    clean_db.execute("INSERT INTO entities (name, entity_type) VALUES ('Acme Corp', 'supplier')")
    entity_id = clean_db.execute("SELECT last_insert_rowid()").fetchone()[0]
    clean_db.execute(
        "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (?, 'Acme Corp', 'manual')",
        (entity_id,),
    )
    clean_db.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE99', 'EUR', '550')"
    )
    clean_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES ('BE99', '2025-01-01', '2025-01-01', '-100', 'Acme Corp', "
        "'REF1', 'b1', '550')"
    )
    clean_db.commit()

    check = _get_backfill_check(run_audit(clean_db))
    assert not check.passed
    assert "bank txs by alias" in check.details


def test_backfill_check_detects_linkable_doc_by_alias(clean_db):
    """Document with NULL entity_id but supplier matching alias → warning."""
    clean_db.execute("INSERT INTO entities (name, entity_type) VALUES ('Acme Corp', 'supplier')")
    entity_id = clean_db.execute("SELECT last_insert_rowid()").fetchone()[0]
    clean_db.execute(
        "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (?, 'Acme Corp', 'manual')",
        (entity_id,),
    )
    clean_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES ('d1', 'h1', 'purchase_invoice', 'Acme Corp', 'INV-1', "
        "'2025-01-10', '100', '21', '121', 'test.pdf')"
    )
    clean_db.commit()

    check = _get_backfill_check(run_audit(clean_db))
    assert not check.passed
    assert "1 docs by alias" in check.details


def test_backfill_check_passes_when_already_linked(clean_db):
    """Records that already have entity_id set are not flagged."""
    entity_id = _seed_entity_with_iban(clean_db, "Acme", "BE12345")
    clean_db.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE99', 'EUR', '550')"
    )
    clean_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "counterparty_account, bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE99', '2025-01-01', '2025-01-01', '-100', 'Acme', "
        "'BE12345', 'REF1', 'b1', '550', ?)",
        (entity_id,),
    )
    clean_db.commit()

    check = _get_backfill_check(run_audit(clean_db))
    assert check.passed


# --- wage breakdown check ---


def _book_62(conn, date: str, amount: str, description: str = "Bank: Social secretariat") -> None:
    """Move *amount* through the lump-sum payroll account."""
    create_journal_entry(
        conn,
        date,
        "FIN",
        description,
        [
            JournalEntryLine("62", Decimal(amount), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal(amount)),
        ],
    )
    conn.commit()


def _wage_check(conn, year=None, today=None):
    from komptine.audit import _check_wage_redistribution

    return _check_wage_redistribution(conn, year, today=today)


def test_audit_wage_redistribution_no_62_activity(clean_db):
    """No 62x activity → check passes."""
    result = run_audit(clean_db, year=2025)
    check = [c for c in result.checks if c.name == "Wage redistribution"][0]
    assert check.passed


def test_audit_wage_redistribution_required(clean_db):
    """62 lump-sum activity in a closed year, without redistribution → fails.

    No 620 booking anywhere in this fixture: the failure must be reachable from
    the lump account alone.  The gate this replaces needed a
    synthetic direct-620 entry here to keep the test failing.
    """
    add_account(clean_db, "62", "Rémunérations", "expense")
    _book_62(clean_db, "2025-03-01", "5000", "Payroll")

    result = run_audit(clean_db, year=2025)
    check = [c for c in result.checks if c.name == "Wage redistribution"][0]
    assert not check.passed
    assert "2025: 5000" in check.details


def test_audit_wage_redistribution_absent_620_does_not_excuse_the_year(clean_db):
    """The redistribution's own output cannot gate it.

    620/621/623 lines are written BY the redistribution, so "no 620 activity"
    is "no redistribution" restated — exactly the state the check must report.
    """
    add_account(clean_db, "62", "Rémunérations", "expense")
    add_account(clean_db, "620", "Rémunérations et avantages sociaux directs", "expense")
    _book_62(clean_db, "2025-03-01", "900")

    lines_620 = clean_db.execute(
        "SELECT COUNT(*) AS n FROM journal_entry_lines WHERE account_code LIKE '620%'"
    ).fetchone()["n"]
    assert lines_620 == 0

    check = _wage_check(clean_db, 2025, today=datetime.date(2026, 7, 27))
    assert not check.passed
    assert "no-payroll" in check.details


def test_audit_wage_redistribution_declared_no_payroll(clean_db):
    """The user's answer — not the ledger — is what excuses a payroll-free year."""
    from komptine.year_close import declare_no_payroll_year

    add_account(clean_db, "62", "Rémunérations", "expense")
    _book_62(clean_db, "2025-03-01", "900")
    declare_no_payroll_year(
        clean_db,
        2025,
        explanation="Payments on 62 that are not wages; no staff",
        validated_by="tester",
    )

    check = _wage_check(clean_db, 2025, today=datetime.date(2026, 7, 27))
    assert check.passed
    assert "declared payroll-free by tester" in check.details
    assert "no staff" in check.details


def test_audit_wage_redistribution_declaration_withdrawn(clean_db):
    """Withdrawing the declaration puts the year back in the finding."""
    from komptine.year_close import clear_no_payroll_declaration, declare_no_payroll_year

    add_account(clean_db, "62", "Rémunérations", "expense")
    _book_62(clean_db, "2025-03-01", "900")
    declare_no_payroll_year(clean_db, 2025, explanation="No staff that year", validated_by="tester")
    clear_no_payroll_declaration(clean_db, 2025)

    check = _wage_check(clean_db, 2025, today=datetime.date(2026, 7, 27))
    assert not check.passed


def test_audit_wage_redistribution_provided(clean_db):
    """62 activity with a redistribution OD entry → check passes."""
    add_account(clean_db, "62", "Rémunérations", "expense")
    _book_62(clean_db, "2025-03-01", "5000", "Payroll")
    entry_id = clean_db.execute("SELECT MAX(id) AS id FROM journal_entries").fetchone()["id"]
    clean_db.execute(
        "INSERT INTO wage_redistributions (year, entry_id) VALUES (2025, ?)", (entry_id,)
    )
    clean_db.commit()

    result = run_audit(clean_db, year=2025)
    check = [c for c in result.checks if c.name == "Wage redistribution"][0]
    assert check.passed
    # The journal entry, not the wage_redistributions row id — it is a link.
    assert f"redistributed (entry {entry_id})" in check.details


def test_audit_wage_redistribution_year_still_running(clean_db):
    """The redistribution is a year-end entry — the current year is not yet late."""
    add_account(clean_db, "62", "Rémunérations", "expense")
    _book_62(clean_db, "2026-03-01", "5000", "Payroll")

    check = _wage_check(clean_db, 2026, today=datetime.date(2026, 7, 27))
    assert check.passed
    assert "still running" in check.details

    # Once the year is over, the same books demand an answer.
    check = _wage_check(clean_db, 2026, today=datetime.date(2027, 1, 15))
    assert not check.passed


def test_audit_wage_redistribution_reports_every_unresolved_year(clean_db):
    """Without a year filter, each year of 62 activity is resolved on its own."""
    from komptine.year_close import declare_no_payroll_year

    add_account(clean_db, "62", "Rémunérations", "expense")
    _book_62(clean_db, "2024-03-01", "900")
    _book_62(clean_db, "2025-03-01", "5000", "Payroll")
    declare_no_payroll_year(clean_db, 2024, explanation="No staff in 2024", validated_by="tester")

    check = _wage_check(clean_db, None, today=datetime.date(2026, 7, 27))
    assert not check.passed
    assert "2025: 5000" in check.details
    assert "2024" not in check.details


# --- Offset-explained transactions excluded from unbooked checks ---


def test_offset_transactions_not_flagged_as_unbooked(clean_db):
    """Bank transactions fully explained by offsets should not be flagged as unbooked."""
    _insert_bank_tx(clean_db, 901, Decimal("500.00"))
    _insert_bank_tx(clean_db, 902, Decimal("-500.00"))
    clean_db.execute(
        "INSERT INTO bank_transaction_offsets "
        "(bank_transaction_id, offset_transaction_id, amount, note) "
        "VALUES (901, 902, '500.00', 'test offset')"
    )
    clean_db.commit()

    result = run_audit(clean_db, year=2025)
    unbooked = next(c for c in result.checks if c.name == "Unbooked bank transactions")
    assert unbooked.passed, f"Offset TXs wrongly flagged: {unbooked.details}"


def test_partially_offset_transactions_flagged_as_unbooked(clean_db):
    """Bank transactions only partially explained by offsets should still be flagged."""
    _insert_bank_tx(clean_db, 901, Decimal("500.00"))
    _insert_bank_tx(clean_db, 902, Decimal("-300.00"))
    clean_db.execute(
        "INSERT INTO bank_transaction_offsets "
        "(bank_transaction_id, offset_transaction_id, amount, note) "
        "VALUES (901, 902, '300.00', 'partial offset')"
    )
    clean_db.commit()

    result = run_audit(clean_db, year=2025)
    unbooked = next(c for c in result.checks if c.name == "Unbooked bank transactions")
    assert not unbooked.passed
    # TX 901 (500) is only partially offset (300); TX 902 (-300) is fully offset
    assert "1 bank" in unbooked.details


def test_implied_vat_on_offset_tx_flagged(clean_db):
    """An implied-VAT target that also has offsets is flagged (either offset side)."""
    _insert_bank_tx(clean_db, 901, Decimal("-500.00"))
    _insert_bank_tx(clean_db, 902, Decimal("500.00"))
    _insert_bank_tx(clean_db, 903, Decimal("-500.00"))
    clean_db.execute(
        "INSERT INTO bank_transaction_offsets "
        "(bank_transaction_id, offset_transaction_id, amount) VALUES (901, 902, '500.00')"
    )
    clean_db.execute(
        "INSERT INTO bank_transaction_implied_vat "
        "(bank_transaction_id, source_bank_transaction_id) VALUES (901, 903)"
    )
    clean_db.commit()

    result = run_audit(clean_db)
    check = next(c for c in result.checks if c.name == "Implied VAT on offset transactions")
    assert not check.passed
    assert "901" in check.details


def test_offset_account_divergence_flagged(clean_db):
    """An offset pair booked to different non-55 accounts is flagged."""
    add_account(clean_db, "611", "Services", "expense")
    add_account(clean_db, "700", "Ventes", "income")
    _insert_bank_tx(clean_db, 901, Decimal("-500.00"))
    _insert_bank_tx(clean_db, 902, Decimal("500.00"))
    book_bank_transaction(clean_db, 901, "611")
    book_bank_transaction(clean_db, 902, "700")
    clean_db.execute(
        "INSERT INTO bank_transaction_offsets "
        "(bank_transaction_id, offset_transaction_id, amount) VALUES (901, 902, '500.00')"
    )
    clean_db.commit()

    result = run_audit(clean_db)
    check = next(c for c in result.checks if c.name == "Offset account symmetry")
    assert not check.passed
    assert "901" in check.details


def test_offset_account_symmetry_passes_same_account(clean_db):
    """Same booked account on both sides (or an unbooked side) passes."""
    add_account(clean_db, "611", "Services", "expense")
    _insert_bank_tx(clean_db, 901, Decimal("-500.00"))
    _insert_bank_tx(clean_db, 902, Decimal("500.00"))
    _insert_bank_tx(clean_db, 903, Decimal("-200.00"))
    _insert_bank_tx(clean_db, 904, Decimal("200.00"))
    book_bank_transaction(clean_db, 901, "611")
    book_bank_transaction(clean_db, 902, "611")
    book_bank_transaction(clean_db, 903, "611")  # 904 left unbooked
    clean_db.execute(
        "INSERT INTO bank_transaction_offsets "
        "(bank_transaction_id, offset_transaction_id, amount) VALUES (901, 902, '500.00')"
    )
    clean_db.execute(
        "INSERT INTO bank_transaction_offsets "
        "(bank_transaction_id, offset_transaction_id, amount) VALUES (903, 904, '200.00')"
    )
    clean_db.commit()

    result = run_audit(clean_db)
    check = next(c for c in result.checks if c.name == "Offset account symmetry")
    assert check.passed


def test_offset_over_explanation_flagged(clean_db):
    """Allocations + offsets exceeding the tx amount (raw-SQL state) is an error."""
    add_account(clean_db, "611", "Services", "expense")
    _insert_bank_tx(clean_db, 901, Decimal("-125.00"))
    _insert_bank_tx(clean_db, 902, Decimal("125.00"))
    _insert_document(clean_db, "docA", "125.00", "0.00", "125.00")
    _insert_allocation(clean_db, 901, "docA", Decimal("125.00"))
    # Raw offset on top of a full allocation — bypasses create_offset's ceiling
    clean_db.execute(
        "INSERT INTO bank_transaction_offsets "
        "(bank_transaction_id, offset_transaction_id, amount) VALUES (901, 902, '125.00')"
    )
    clean_db.commit()

    result = run_audit(clean_db)
    check = next(c for c in result.checks if c.name == "Offset over-explanation")
    assert not check.passed
    assert "901" in check.details


def test_offset_over_explanation_passes_when_within_amount(clean_db):
    """Partial allocation + offset that together equal the amount is fine."""
    _insert_bank_tx(clean_db, 901, Decimal("-125.00"))
    _insert_bank_tx(clean_db, 902, Decimal("25.00"))
    _insert_document(clean_db, "docA", "100.00", "0.00", "100.00")
    _insert_allocation(clean_db, 901, "docA", Decimal("100.00"))
    clean_db.execute(
        "INSERT INTO bank_transaction_offsets "
        "(bank_transaction_id, offset_transaction_id, amount) VALUES (901, 902, '25.00')"
    )
    clean_db.commit()

    result = run_audit(clean_db)
    check = next(c for c in result.checks if c.name == "Offset over-explanation")
    assert check.passed


def test_implied_vat_without_offsets_passes(clean_db):
    """An implied-VAT target with no offsets is fine."""
    _insert_bank_tx(clean_db, 901, Decimal("-500.00"))
    _insert_bank_tx(clean_db, 903, Decimal("-500.00"))
    clean_db.execute(
        "INSERT INTO bank_transaction_implied_vat "
        "(bank_transaction_id, source_bank_transaction_id) VALUES (901, 903)"
    )
    clean_db.commit()

    result = run_audit(clean_db)
    check = next(c for c in result.checks if c.name == "Implied VAT on offset transactions")
    assert check.passed


class TestBalanceSheetEquationYearScope:
    """BS equation check respects max_year when year is provided."""

    def test_future_imbalance_ignored_when_closing_earlier_year(self, db_conn):
        """A BS mismatch in 2026 should not fail the check scoped to 2025."""
        from dataclasses import dataclass, field
        from unittest.mock import patch

        add_account(db_conn, "100", "Capital", "equity")
        add_account(db_conn, "550", "Banque", "asset")

        # Entries in both years so the check sees both
        create_journal_entry(
            db_conn,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("10000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("10000")),
            ],
        )
        create_journal_entry(
            db_conn,
            "2026-01-15",
            "OD",
            "Misc",
            [
                JournalEntryLine("550", Decimal("500"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("500")),
            ],
        )
        db_conn.commit()

        @dataclass
        class FakeBS:
            total_assets: Decimal
            total_liabilities_equity: Decimal
            # the row-reading global checks (net assets, debt maturity) see no rows
            liabilities_equity: list = field(default_factory=list)
            assets: list = field(default_factory=list)

        def mock_bs(conn, as_of):
            yr = as_of[:4]
            if yr == "2026":
                return FakeBS(Decimal("10500"), Decimal("10000"))
            return FakeBS(Decimal("10000"), Decimal("10000"))

        with patch("komptine.reports.balance_sheet", side_effect=mock_bs):
            # Global audit (no year) should fail — 2026 is imbalanced
            result_global = run_audit(db_conn)
            bs_check_global = [
                c for c in result_global.checks if c.name == "Balance sheet equation"
            ][0]
            assert not bs_check_global.passed
            assert "2026" in bs_check_global.details

            # Scoped to 2025 — should pass (2026 never checked)
            result_scoped = run_audit(db_conn, year=2025)
            bs_check_scoped = [
                c for c in result_scoped.checks if c.name == "Balance sheet equation"
            ][0]
            assert bs_check_scoped.passed


# --- Entity VAT grid consistency ---


def _link_docs_for_vat_consistency(conn, entity_id, docs):
    """Allocate each (doc_id, amount) so the VAT-grid check counts it.

    The check only tallies documents that fund a payment (allocations or
    entry_document_links); presence-only rows are ignored.
    """
    for i, (doc_id, amount) in enumerate(docs):
        tx_id = 900_000 + i
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
            "bank_ref, import_batch, account_code, entity_id) "
            "VALUES (?, 'BE123', '2025-01-15', '2025-01-15', ?, 'Supplier', "
            "?, 'batch1', '550', ?)",
            (tx_id, str(amount), f"REF-VC-{i}", entity_id),
        )
        conn.execute(
            "INSERT INTO allocations "
            "(bank_transaction_id, document_id, allocated_amount) "
            "VALUES (?, ?, ?)",
            (tx_id, doc_id, str(amount)),
        )


def test_entity_vat_consistency_passes_when_uniform(clean_db):
    """All documents for an entity use the same grid → check passes."""
    from komptine.audit import _check_entity_vat_consistency

    clean_db.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (1, 'SupplierA', 'supplier')"
    )
    docs = []
    for i, num in enumerate(["INV-001", "INV-002", "INV-003"]):
        doc_id = f"doc{i:032d}"
        clean_db.execute(
            "INSERT INTO documents (id, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, "
            "amount_incl_vat, entity_id, composite_hash, source_file) "
            "VALUES (?, 'purchase_invoice', 'SupplierA', ?, '2025-01-01', "
            "'100', '0', '100', 1, ?, 'test.pdf')",
            (doc_id, num, f"hash{i}"),
        )
        clean_db.execute(
            "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, "
            "vat_amount, vat_grid_code) VALUES (?, '0', '100', '0', '88')",
            (doc_id,),
        )
        docs.append((doc_id, "100"))
    _link_docs_for_vat_consistency(clean_db, 1, docs)
    clean_db.commit()

    result = _check_entity_vat_consistency(clean_db)
    assert result.passed


def test_entity_vat_consistency_flags_outlier(clean_db):
    """One document deviates from the dominant grid → check flags it."""
    from komptine.audit import _check_entity_vat_consistency

    clean_db.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (1, 'Hetzner', 'supplier')"
    )
    # 10 docs in the services family (grid 88), 4 in the goods family (grid 81):
    # a cross-family minority of 4/14 = 28.6% (< 30%, ≥ 4 docs) → flagged.
    docs = []
    for i in range(14):
        doc_id = f"doc{i:032d}"
        grid = "81" if i >= 10 else "88"
        clean_db.execute(
            "INSERT INTO documents (id, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, "
            "amount_incl_vat, entity_id, composite_hash, source_file) "
            "VALUES (?, 'purchase_invoice', 'Hetzner', ?, '2025-01-01', "
            "'12.90', '0', '12.90', 1, ?, 'test.pdf')",
            (doc_id, f"R00{i}", f"hash{i}"),
        )
        clean_db.execute(
            "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, "
            "vat_amount, vat_grid_code) VALUES (?, '0', '12.90', '0', ?)",
            (doc_id, grid),
        )
        docs.append((doc_id, "12.90"))
    _link_docs_for_vat_consistency(clean_db, 1, docs)
    clean_db.commit()

    result = _check_entity_vat_consistency(clean_db)
    assert not result.passed
    assert "Hetzner" in result.details
    assert "81" in result.details


def test_entity_vat_consistency_ignores_even_split(clean_db):
    """An entity with roughly equal 81/82 split is not flagged (legitimate mix)."""
    from komptine.audit import _check_entity_vat_consistency

    clean_db.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (1, 'MixedShop', 'supplier')"
    )
    # 3 docs with grid 81, 3 with grid 82 — 50/50 split, not an outlier
    docs = []
    for i in range(6):
        doc_id = f"doc{i:032d}"
        grid = "81" if i < 3 else "82"
        clean_db.execute(
            "INSERT INTO documents (id, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, "
            "amount_incl_vat, entity_id, composite_hash, source_file) "
            "VALUES (?, 'purchase_invoice', 'MixedShop', ?, '2025-01-01', "
            "'50', '10.50', '60.50', 1, ?, 'test.pdf')",
            (doc_id, f"MS-{i}", f"hash{i}"),
        )
        clean_db.execute(
            "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, "
            "vat_amount, vat_grid_code) VALUES (?, '21', '50', '10.50', ?)",
            (doc_id, grid),
        )
        docs.append((doc_id, "60.50"))
    _link_docs_for_vat_consistency(clean_db, 1, docs)
    clean_db.commit()

    result = _check_entity_vat_consistency(clean_db)
    assert result.passed


def test_entity_vat_consistency_ignores_unallocated_presence_only(clean_db):
    """Unallocated old documents (e.g. scans from before the company existed) must not flag."""
    from komptine.audit import _check_entity_vat_consistency

    clean_db.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (1, 'Beta Shop', 'supplier')"
    )
    # A shape that flags once the documents fund payments: 12 services + 4 goods
    # (4 outliers, 25 %), here all présence-seule (no allocation) — some dated
    # years before the books began.
    for i in range(16):
        doc_id = f"doc{i:032d}"
        grid = "81" if i >= 12 else "82"
        year = "2012" if i < 8 else "2019"
        clean_db.execute(
            "INSERT INTO documents (id, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, "
            "amount_incl_vat, entity_id, composite_hash, source_file) "
            "VALUES (?, 'purchase_invoice', 'Beta Shop', ?, ?, "
            "'15.00', '0', '15.00', 1, ?, 'test.pdf')",
            (doc_id, f"A{i}", f"{year}-08-01", f"hash{i}"),
        )
        clean_db.execute(
            "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, "
            "vat_amount, vat_grid_code) VALUES (?, '0', '15.00', '0', ?)",
            (doc_id, grid),
        )
    clean_db.commit()

    result = _check_entity_vat_consistency(clean_db)
    assert result.passed
    assert "Beta Shop" not in result.details


# --- Allocation sign mismatches ---


def _insert_doc_with_type(conn, doc_id, doc_type, incl_vat):
    """Insert a document with a given document_type and amount."""
    entity_id = _ensure_test_entity(conn)
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            doc_id,
            f"hash_{doc_id}",
            doc_type,
            "Test Corp",
            f"INV-{doc_id}",
            "2025-01-10",
            str(Decimal(incl_vat) / Decimal("1.21")),
            str(Decimal(incl_vat) - Decimal(incl_vat) / Decimal("1.21")),
            str(incl_vat),
            "test.pdf",
            entity_id,
        ),
    )


def _get_sign_mismatch_check(result):
    return next(c for c in result.checks if c.name == "Allocation sign mismatches")


def test_sign_mismatch_purchase_on_positive_tx(vat_db):
    """Purchase invoice allocated to a positive bank TX is flagged."""
    _insert_bank_tx(vat_db, 1, "121.00")
    _insert_doc_with_type(vat_db, "doc1", "purchase_invoice", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.commit()

    check = _get_sign_mismatch_check(run_audit(vat_db))
    assert not check.passed
    assert check.severity == "error"
    assert "1 sign mismatch" in check.details


def test_sign_mismatch_sale_on_negative_tx(vat_db):
    """Sale invoice allocated to a negative bank TX is flagged."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    _insert_doc_with_type(vat_db, "doc1", "sale_invoice", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.commit()

    check = _get_sign_mismatch_check(run_audit(vat_db))
    assert not check.passed
    assert check.severity == "error"
    assert "1 sign mismatch" in check.details


def test_correct_signs_pass(vat_db):
    """Purchase on negative, sale on positive — no mismatches."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    _insert_doc_with_type(vat_db, "doc1", "purchase_invoice", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))

    _insert_bank_tx(vat_db, 2, "50.00")
    _insert_doc_with_type(vat_db, "doc2", "sale_invoice", "50.00")
    _insert_allocation(vat_db, 2, "doc2", Decimal("50.00"))
    vat_db.commit()

    check = _get_sign_mismatch_check(run_audit(vat_db))
    assert check.passed


def test_neutral_types_never_flagged(vat_db):
    """Neutral doc types (tax_govt, receipt, other) pass on any sign."""
    _insert_bank_tx(vat_db, 1, "100.00")
    _insert_doc_with_type(vat_db, "doc1", "tax_govt", "100.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("100.00"))

    _insert_bank_tx(vat_db, 2, "-50.00")
    _insert_doc_with_type(vat_db, "doc2", "receipt", "50.00")
    _insert_allocation(vat_db, 2, "doc2", Decimal("50.00"))
    vat_db.commit()

    check = _get_sign_mismatch_check(run_audit(vat_db))
    assert check.passed


def test_voided_docs_not_flagged(vat_db):
    """Voided documents are excluded from sign mismatch check."""
    _insert_bank_tx(vat_db, 1, "121.00")
    _insert_doc_with_type(vat_db, "doc1", "purchase_invoice", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.execute("UPDATE documents SET is_void = 1 WHERE id = 'doc1'")
    vat_db.commit()

    check = _get_sign_mismatch_check(run_audit(vat_db))
    assert check.passed


def test_sign_mismatch_is_global_scope(vat_db):
    """Sign mismatch check runs across all years (global scope)."""
    from komptine.audit import _check_allocation_sign_mismatches

    _insert_bank_tx(vat_db, 1, "121.00")
    _insert_doc_with_type(vat_db, "doc1", "purchase_invoice", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.commit()

    check = _check_allocation_sign_mismatches(vat_db)
    assert check.scope == "global"
    assert not check.passed


# ---------------------------------------------------------------------------
# B/S single-currency audit check
# ---------------------------------------------------------------------------


def test_bs_currency_mixing_passes_clean(clean_db):
    """Clean DB has no mixed currencies on B/S accounts."""
    from komptine.audit import _check_bs_currency_mixing

    check = _check_bs_currency_mixing(clean_db)
    assert check.passed
    assert check.scope == "global"


def test_bs_currency_mixing_detects_violation(clean_db):
    """Inserting lines with different currencies on one B/S account triggers failure."""
    from komptine.audit import _check_bs_currency_mixing

    add_account(clean_db, "400", "Clients", "asset")
    add_account(clean_db, "700", "Ventes", "income")
    create_journal_entry(
        clean_db,
        "2025-01-15",
        "OD",
        "USD sale",
        [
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
    # Bypass the code-level guard by inserting directly
    clean_db.execute(
        "INSERT INTO journal_entries (entry_date, journal_code, description) "
        "VALUES ('2025-02-15', 'OD', 'EUR on USD account')"
    )
    entry_id = clean_db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
    clean_db.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, '400', '50', '0')",
        (entry_id,),
    )
    clean_db.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, '700', '0', '50')",
        (entry_id,),
    )
    clean_db.commit()

    check = _check_bs_currency_mixing(clean_db)
    assert not check.passed
    assert "400" in check.details
    assert "EUR" in check.details
    assert "USD" in check.details


# --- Allocated documents without entity ---


def _get_alloc_entity_check(result):
    return next(c for c in result.checks if c.name == "Allocated docs without entity")


def test_allocated_doc_without_entity_detected(vat_db):
    """Document allocated to a bank TX but missing entity_id triggers error."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    vat_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES ('doc_noent', 'hash_noent', 'purchase_invoice', 'Unknown Supplier', "
        "'INV-99', '2025-01-10', '100.00', '21.00', '121.00', 'test.pdf')"
    )
    _insert_allocation(vat_db, 1, "doc_noent", Decimal("121.00"))
    vat_db.commit()

    check = _get_alloc_entity_check(run_audit(vat_db))
    assert not check.passed
    assert check.severity == "error"
    assert "1 allocated documents" in check.details
    assert "Unknown Supplier" in check.details


def test_allocated_doc_with_entity_passes(vat_db):
    """Document with entity_id allocated to a bank TX passes."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    _insert_document(vat_db, "doc1", "100.00", "21.00", "121.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.commit()

    check = _get_alloc_entity_check(run_audit(vat_db))
    assert check.passed


def test_allocated_doc_without_entity_excludes_voided(vat_db):
    """Voided documents without entity are not flagged."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    vat_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, is_void) "
        "VALUES ('doc_void', 'hash_void', 'purchase_invoice', 'VoidCo', "
        "'INV-V1', '2025-01-10', '100.00', '21.00', '121.00', 'test.pdf', 1)"
    )
    _insert_allocation(vat_db, 1, "doc_void", Decimal("121.00"))
    vat_db.commit()

    check = _get_alloc_entity_check(run_audit(vat_db))
    assert check.passed


def test_allocated_doc_without_entity_scoped_by_year(vat_db):
    """Check scoped to a different year should not flag 2025 documents."""
    _insert_bank_tx(vat_db, 1, "-121.00")
    vat_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES ('doc_noent', 'hash_noent', 'purchase_invoice', 'Unknown Supplier', "
        "'INV-99', '2025-01-10', '100.00', '21.00', '121.00', 'test.pdf')"
    )
    _insert_allocation(vat_db, 1, "doc_noent", Decimal("121.00"))
    vat_db.commit()

    check = _get_alloc_entity_check(run_audit(vat_db, year=2024))
    assert check.passed


def test_no_allocations_passes(vat_db):
    """No allocations at all → check passes."""
    check = _get_alloc_entity_check(run_audit(vat_db))
    assert check.passed


# --- N/A transactions that still carry VAT effects ---


def _get_na_vat_check(result):
    """Extract the N/A-with-VAT-effects check from audit results."""
    checks = [c for c in result.checks if c.name == "N/A transactions with VAT effects"]
    assert len(checks) == 1
    return checks[0]


def _book_doc_with_vat(conn, tx_id, amount):
    """Book a bank TX to a document carrying a non-zero VAT line."""
    _insert_bank_tx(conn, tx_id, amount)
    doc_id = f"doc{tx_id}"
    _insert_document(conn, doc_id, "100.00", "21.00", "121.00")
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, '21', '100.00', '21.00', '82')",
        (doc_id,),
    )
    conn.commit()
    book_bank_transaction(conn, tx_id, "6110", document_id=doc_id)
    conn.commit()


def test_na_vat_clean_when_doc_required(vat_db):
    """A documented VAT transaction that requires docs is not flagged."""
    _book_doc_with_vat(vat_db, 1, "-121.00")
    check = _get_na_vat_check(run_audit(vat_db))
    assert check.passed


def test_na_vat_flags_per_tx_override(vat_db):
    """doc_not_required override + VAT effects → warning."""
    _book_doc_with_vat(vat_db, 1, "-121.00")
    vat_db.execute("UPDATE bank_transactions SET doc_not_required = 1 WHERE id = 1")
    vat_db.commit()

    check = _get_na_vat_check(run_audit(vat_db))
    assert not check.passed
    assert check.severity == "warning"
    assert "tx 1" in check.details


def test_na_vat_flags_doc_exempt_account(vat_db):
    """Booked account with doc_required = 0 + VAT effects → warning."""
    _book_doc_with_vat(vat_db, 1, "-121.00")
    vat_db.execute("UPDATE accounts SET doc_required = 0 WHERE code = '6110'")
    vat_db.commit()

    check = _get_na_vat_check(run_audit(vat_db))
    assert not check.passed
    assert "tx 1" in check.details


def test_na_vat_not_flagged_without_vat_lines(vat_db):
    """N/A transaction with a document but zero VAT is not flagged."""
    _insert_bank_tx(vat_db, 1, "-100.00")
    _insert_document(vat_db, "doc1", "100.00", "0.00", "100.00")
    vat_db.commit()
    book_bank_transaction(vat_db, 1, "6110", document_id="doc1")
    vat_db.execute("UPDATE bank_transactions SET doc_not_required = 1 WHERE id = 1")
    vat_db.commit()

    check = _get_na_vat_check(run_audit(vat_db))
    assert check.passed


def test_na_vat_ignores_payroll_entity_documents(vat_db):
    """A payroll-entity document is excluded from the VAT expansion, so no flag.

    The social-secretariat pattern: a class-62 payment carries an invoice with VAT lines,
    but that VAT flows through wage_redistribution_vat, never the expansion —
    N/A status and the document coexist without contradiction (a real finding).
    """
    _book_doc_with_vat(vat_db, 1, "-121.00")
    vat_db.execute("UPDATE bank_transactions SET doc_not_required = 1 WHERE id = 1")
    entity_id = _ensure_test_entity(vat_db)
    vat_db.execute(
        "INSERT INTO company_info (key, value) VALUES ('payroll_entity_id', ?)",
        (str(entity_id),),
    )
    vat_db.commit()

    check = _get_na_vat_check(run_audit(vat_db))
    assert check.passed

    # A second N/A transaction whose document belongs to another entity is
    # still flagged — the payroll exclusion must not swallow real findings.
    _book_doc_with_vat(vat_db, 2, "-121.00")
    vat_db.execute("UPDATE bank_transactions SET doc_not_required = 1 WHERE id = 2")
    vat_db.execute("INSERT INTO entities (name, entity_type) VALUES ('Other Corp', 'supplier')")
    other_id = vat_db.execute("SELECT id FROM entities WHERE name = 'Other Corp'").fetchone()["id"]
    vat_db.execute("UPDATE documents SET entity_id = ? WHERE id = 'doc2'", (other_id,))
    vat_db.commit()

    check = _get_na_vat_check(run_audit(vat_db))
    assert not check.passed
    assert "tx 2" in check.details
    assert "tx 1" not in check.details


def test_na_vat_scoped_by_year(vat_db):
    """Check is scoped to the requested year."""
    _book_doc_with_vat(vat_db, 1, "-121.00")
    vat_db.execute("UPDATE bank_transactions SET doc_not_required = 1 WHERE id = 1")
    vat_db.commit()

    assert _get_na_vat_check(run_audit(vat_db, year=2024)).passed
    assert not _get_na_vat_check(run_audit(vat_db, year=2025)).passed


# --- VAT cap inherited without confirmation ---


def _get_vat_cap_check(result):
    return next(c for c in result.checks if c.name == "VAT cap inherited without confirmation")


def _book_expense(conn, account_code, label, entry_date="2025-03-01"):
    """Create an expense account and post one 2-line entry to it."""
    add_account(conn, account_code, label, "expense")
    create_journal_entry(
        conn,
        entry_date,
        "ACH",
        f"Expense on {account_code}",
        [
            JournalEntryLine(account_code, Decimal("1000"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("1000")),
        ],
    )
    conn.commit()


def test_vat_cap_inherited_sub_account_flagged(clean_db):
    """Sub-account of a capped prefix, active in the year, no override → warning."""
    _book_expense(clean_db, "613190", "Honoraires")

    check = _get_vat_cap_check(run_audit(clean_db, year=2025))
    assert not check.passed
    assert check.severity == "warning"
    assert "613190" in check.details
    assert "Honoraires" in check.details
    assert "6131" in check.details
    assert "0% cap" in check.details
    assert "1 line(s)" in check.details
    assert "set-vat-deductibility" in check.details


def test_vat_cap_35pct_rate_reported(clean_db):
    """A sub-account under a 35% prefix reports the inherited 35% rate."""
    _book_expense(clean_db, "614010", "Carburant camionnette")

    check = _get_vat_cap_check(run_audit(clean_db, year=2025))
    assert not check.passed
    assert "614010" in check.details
    assert "35% cap" in check.details
    assert "prefix 6140" in check.details


def test_vat_cap_decision_must_cover_the_activity(clean_db):
    from komptine.accounts import set_vat_deductibility

    _book_expense(clean_db, "613190", "Services", entry_date="2025-03-01")
    for since, covered in [("2025-04-01", False), ("2025-03-01", True)]:
        set_vat_deductibility(
            clean_db,
            "613190",
            Decimal("0"),
            effective_from=since,
            basis="Confirm cap",
            username="agent",
        )
        assert _get_vat_cap_check(run_audit(clean_db, year=2025)).passed is covered


def test_vat_cap_override_row_clears_warning(clean_db):
    """An explicit account_vat_deductibility row silences the warning."""
    _book_expense(clean_db, "613190", "Honoraires")
    clean_db.execute(
        "INSERT INTO account_vat_deductibility (account_code, rate, note) "
        "VALUES ('613190', '1.0', 'fees — fully deductible')"
    )
    clean_db.commit()

    check = _get_vat_cap_check(run_audit(clean_db, year=2025))
    assert check.passed


def test_vat_cap_confirming_override_also_clears_warning(clean_db):
    """A rate-0 row (confirming the cap) is also an explicit decision — passes."""
    _book_expense(clean_db, "613510", "Hotels congrès")
    clean_db.execute(
        "INSERT INTO account_vat_deductibility (account_code, rate, note) "
        "VALUES ('613510', '0', 'hotel cap confirmed')"
    )
    clean_db.commit()

    check = _get_vat_cap_check(run_audit(clean_db, year=2025))
    assert check.passed


def test_vat_cap_exact_prefix_account_not_flagged(clean_db):
    """The exact capped account itself (6130) is the cap, not an inheritance."""
    _book_expense(clean_db, "6130", "Restaurant")

    check = _get_vat_cap_check(run_audit(clean_db, year=2025))
    assert check.passed


def test_vat_cap_inactive_sub_account_not_flagged(clean_db):
    """A capped sub-account with no journal activity in the year is not flagged."""
    _book_expense(clean_db, "613190", "Honoraires")  # activity is in 2025

    check = _get_vat_cap_check(run_audit(clean_db, year=2024))
    assert check.passed


# ---------------------------------------------------------------------------
# Bank booking ↔ statement amount (the invariant that catches a mis-keyed leg)
# ---------------------------------------------------------------------------


def _get_check(result, name):
    return next(c for c in result.checks if c.name == name)


def _fx_audit(conn, year=None):
    """Audit without the B/S equation, which needs a covering position first."""
    return run_audit(conn, year=year, skip_checks={"balance_sheet_equation"})


@pytest.fixture
def fx_db(db_conn):
    """DB with a USD bank account, its GL account and a counterpart expense."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "5500", "Banque USD", "asset")
    add_account(db_conn, "580", "Virements internes", "asset")
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code, label) VALUES (?, ?, ?, ?)",
        ("BE99USD", "USD", "5500", "USD account"),
    )
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, currency, "
        "counterparty_name, bank_ref, import_batch, account_code) "
        "VALUES (1, 'BE99USD', '2025-03-11', '2025-03-11', '-200', 'USD', "
        "'Transfer', 'REF1', 'batch1', '5500')"
    )
    db_conn.commit()
    return db_conn


def _book_conversion(conn, usd_leg: str) -> None:
    """Book the USD→EUR departure with ``usd_leg`` credited to the USD account."""
    create_journal_entry(
        conn,
        "2025-03-11",
        "OD",
        "Currency conversion USD->EUR (departure)",
        [
            JournalEntryLine("580", Decimal("192.76"), Decimal("0")),
            JournalEntryLine("5500", Decimal("0"), Decimal(usd_leg), original_currency="USD"),
        ],
        bank_transaction_id=1,
    )
    conn.commit()


def test_bank_entry_amount_flags_eur_amount_on_usd_account(fx_db):
    """The EUR translation keyed onto a USD-tagged leg is caught."""
    _book_conversion(fx_db, "192.76")

    check = _get_check(_fx_audit(fx_db), "Bank booking matches statement")
    assert not check.passed
    assert check.severity == "error"
    assert "statement -200.00 USD" in check.details
    assert "booked -192.76" in check.details


def test_bank_entry_amount_passes_on_foreign_face_amount(fx_db):
    """Booked in the transaction's own currency, the same entry passes."""
    _book_conversion(fx_db, "200")

    check = _get_check(_fx_audit(fx_db), "Bank booking matches statement")
    assert check.passed


def test_bank_entry_amount_scoped_by_year(fx_db):
    """A defect outside the audited year is not reported."""
    _book_conversion(fx_db, "192.76")

    assert not _get_check(_fx_audit(fx_db, 2025), "Bank booking matches statement").passed
    assert _get_check(_fx_audit(fx_db, 2024), "Bank booking matches statement").passed


@pytest.mark.parametrize("edited", [False, True], ids=["entered", "edited"])
@pytest.mark.parametrize("credited", ["580", "5501"], ids=["no-bank", "another-bank"])
def test_bank_entry_amount_flags_a_booking_without_its_bank_line(fx_db, credited, edited):
    """Without a line on 5500 the movement counts as booked and the account does not move."""
    add_account(fx_db, "5501", "Banque EUR", "asset")
    lines = [
        JournalEntryLine("100", Decimal("200"), Decimal("0")),
        JournalEntryLine(credited, Decimal("0"), Decimal("200")),
    ]
    if edited:
        _book_conversion(fx_db, "200")
        entry_id = fx_db.execute("SELECT id FROM journal_entries").fetchone()["id"]
        update_journal_entry(fx_db, entry_id, "2025-03-11", "OD", "Edited", lines)
    else:
        create_journal_entry(fx_db, "2025-03-11", "OD", "Entered", lines, bank_transaction_id=1)
    fx_db.commit()

    check = _get_check(_fx_audit(fx_db, 2025), "Bank booking matches statement")
    assert not check.passed
    assert "5500: statement -200.00 USD vs booked 0.00" in check.details
    assert _get_check(_fx_audit(fx_db, 2024), "Bank booking matches statement").passed


@pytest.mark.parametrize("amount", ["-0.01", "0.01"])
def test_bank_entry_amount_flags_a_missing_bank_line_of_one_cent(fx_db, amount):
    """The rounding tolerance is for a line that is there: a one-cent movement booked
    without its bank line was within it, and passed."""
    fx_db.execute("UPDATE bank_transactions SET amount = ? WHERE id = 1", (amount,))
    create_journal_entry(
        fx_db,
        "2025-03-11",
        "OD",
        "Entered",
        [
            JournalEntryLine("100", Decimal("0.01"), Decimal("0")),
            JournalEntryLine("580", Decimal("0"), Decimal("0.01")),
        ],
        bank_transaction_id=1,
    )
    fx_db.commit()

    check = _get_check(_fx_audit(fx_db, 2025), "Bank booking matches statement")
    assert not check.passed
    assert f"5500: statement {Decimal(amount):.2f} USD vs booked 0.00" in check.details


@pytest.mark.parametrize("zero", ["0", "0.0", "0.00", "-0.00"])
def test_bank_entry_amount_needs_no_line_for_a_movement_of_nothing(fx_db, zero):
    """A movement of 0.00 moves no account, however the statement wrote it: a booking
    without the bank line books it."""
    fx_db.execute("UPDATE bank_transactions SET amount = ? WHERE id = 1", (zero,))
    create_journal_entry(
        fx_db,
        "2025-03-11",
        "OD",
        "Entered",
        [
            JournalEntryLine("100", Decimal("1.00"), Decimal("0")),
            JournalEntryLine("580", Decimal("0"), Decimal("1.00")),
        ],
        bank_transaction_id=1,
    )
    fx_db.commit()

    assert _get_check(_fx_audit(fx_db, 2025), "Bank booking matches statement").passed


# ---------------------------------------------------------------------------
# FX bank account ↔ position coverage
# ---------------------------------------------------------------------------


def test_fx_bank_position_coverage_flags_phantom_position(fx_db):
    """A position holding currency the bank does not hold is a phantom asset."""
    from komptine.positions import create_position

    create_position(
        fx_db,
        "5500",
        "USD",
        "2025-03-11",
        Decimal("165.98"),
        Decimal("0.93755860"),
        "mark_to_market",
    )
    fx_db.commit()

    check = _get_check(_fx_audit(fx_db), "FX bank position coverage")
    assert not check.passed
    assert "5500 (USD)" in check.details
    assert "bank -200.00 vs positions 165.98" in check.details


def test_fx_bank_position_coverage_matches_statement(fx_db):
    """Positions equal to the statement balance pass."""
    from komptine.positions import create_position

    fx_db.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, currency, "
        "counterparty_name, bank_ref, import_batch, account_code) "
        "VALUES (2, 'BE99USD', '2025-03-10', '2025-03-10', '400', 'USD', "
        "'Inflow', 'REF2', 'batch1', '5500')"
    )
    create_position(
        fx_db,
        "5500",
        "USD",
        "2025-03-10",
        Decimal("200"),
        Decimal("0.93755860"),
        "mark_to_market",
    )
    fx_db.commit()

    check = _get_check(_fx_audit(fx_db), "FX bank position coverage")
    assert check.passed


def test_fx_bank_position_coverage_ignores_eur_accounts(fx_db):
    """EUR accounts carry no FX exposure and need no position."""
    fx_db.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code, label) "
        "VALUES ('BE99EUR', 'EUR', '580', 'EUR account')"
    )
    fx_db.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, currency, "
        "counterparty_name, bank_ref, import_batch, account_code) "
        "VALUES (3, 'BE99EUR', '2025-03-10', '2025-03-10', '5000', 'EUR', "
        "'Inflow', 'REF3', 'batch1', '580')"
    )
    fx_db.execute("DELETE FROM bank_accounts WHERE iban = 'BE99USD'")
    fx_db.commit()

    assert _get_check(_fx_audit(fx_db), "FX bank position coverage").passed


# ---------------------------------------------------------------------------
# Fixed-asset register basis: gross GL debit vs a VAT-exclusive register row
# ---------------------------------------------------------------------------


@pytest.fixture
def fa_vat_db(db_conn):
    """A gross bank entry that capitalises a 21%-VAT invoice."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "221", "Constructions", "asset")
    add_account(db_conn, "6302", "Dot. amort.", "expense")
    add_account(db_conn, "2219", "Amort. actes s/ constructions", "asset")
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    _insert_bank_tx(db_conn, 1, "-1210.00", tx_date="2025-03-10")
    _insert_document(db_conn, "doc_fa", "1000.00", "210.00", "1210.00", doc_date="2025-03-10")
    db_conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('doc_fa', '0.21', '1000.00', '210.00', '83')"
    )
    db_conn.commit()

    book_bank_transaction(db_conn, 1, "221", document_id="doc_fa")
    db_conn.commit()
    return db_conn


def test_fa_coverage_accepts_vat_exclusive_register_row(fa_vat_db):
    """A row carved out of a partly-capitalised invoice holds the net cost."""
    from komptine.fixed_assets import add_asset

    add_asset(
        fa_vat_db,
        "Bâtiment (part capitalisée)",
        "221",
        "6302",
        "2219",
        "2025-03-10",
        Decimal("1000.00"),  # VAT-exclusive: no bank link, so no read-time netting
        30,
    )
    fa_vat_db.commit()

    check = _get_check(_fx_audit(fa_vat_db, 2025), "Fixed-asset register coverage")
    assert check.passed


def test_fa_coverage_accepts_gross_register_row(fa_vat_db):
    """The bank-linked convention — gross cost, netted at read time — still passes."""
    from komptine.fixed_assets import add_asset

    add_asset(
        fa_vat_db,
        "Bâtiment",
        "221",
        "6302",
        "2219",
        "2025-03-10",
        Decimal("1210.00"),
        30,
        bank_transaction_id=1,
    )
    fa_vat_db.commit()

    check = _get_check(_fx_audit(fa_vat_db, 2025), "Fixed-asset register coverage")
    assert check.passed


def test_fa_coverage_still_flags_an_unregistered_asset(fa_vat_db):
    """Neither basis is met when the asset was never registered at all."""
    check = _get_check(_fx_audit(fa_vat_db, 2025), "Fixed-asset register coverage")
    assert not check.passed
    assert "221" in check.details


def test_fa_coverage_flags_a_register_row_below_the_net_basis(fa_vat_db):
    """Below VAT-exclusive cost is not a basis question — it is a gap."""
    from komptine.fixed_assets import add_asset

    add_asset(
        fa_vat_db, "Bâtiment (partiel)", "221", "6302", "2219", "2025-03-10", Decimal("400.00"), 30
    )
    fa_vat_db.commit()

    check = _get_check(_fx_audit(fa_vat_db, 2025), "Fixed-asset register coverage")
    assert not check.passed


# ---------------------------------------------------------------------------
# Doc-exempt transactions: N/A outranks Partial (dashboard ladder parity)
# ---------------------------------------------------------------------------


@pytest.fixture
def exempt_tx_db(db_conn):
    """A class-62 staff-cost payment part-covered by one social-secretariat invoice."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "62", "Rémunérations", "expense")
    add_account(db_conn, "6110", "Entretien", "expense")
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    _insert_bank_tx(db_conn, 1, "-5412.36")
    _insert_document(db_conn, "doc_sec", "1837.40", "0", "1837.40")
    db_conn.commit()
    book_bank_transaction(db_conn, 1, "62")
    _insert_allocation(db_conn, 1, "doc_sec", Decimal("1837.40"))
    db_conn.commit()
    return db_conn


def test_partial_allocation_skipped_on_doc_exempt_tx(exempt_tx_db):
    """A 62 payment is documented by the wage redistribution, not per payment."""
    check = _get_check(run_audit(exempt_tx_db), "Bank transaction allocation coverage")
    assert check.passed


def test_partial_allocation_still_flagged_on_ordinary_account(exempt_tx_db):
    """The same shape on a non-exempt account is still a gap."""
    exempt_tx_db.execute(
        "UPDATE journal_entry_lines SET account_code = '6110' WHERE account_code = '62'"
    )
    exempt_tx_db.commit()

    check = _get_check(run_audit(exempt_tx_db), "Bank transaction allocation coverage")
    assert not check.passed
    assert "partially allocated" in check.details


def test_over_allocation_still_an_error_on_doc_exempt_tx(exempt_tx_db):
    """Over-allocation is a data fault on any account, exempt or not."""
    _insert_document(exempt_tx_db, "doc_sec2", "9000.00", "0", "9000.00")
    _insert_allocation(exempt_tx_db, 1, "doc_sec2", Decimal("9000.00"))  # 1837.40 + 9000 > 5412.36
    exempt_tx_db.commit()

    check = _get_check(run_audit(exempt_tx_db), "Bank transaction allocation coverage")
    assert not check.passed
    assert check.severity == "error"
    assert "over-allocated" in check.details


# --- the accountant deducted VAT on an invoice komptine does not hold -----------


def _journal_archive(db_conn):
    db_conn.execute(
        "CREATE TABLE IF NOT EXISTS accountant_journal_bookings ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, year INTEGER, quarter INTEGER, "
        "period TEXT, booking_no TEXT, document_number TEXT, booking_date TEXT, "
        "is_credit_note INTEGER, supplier TEXT, total TEXT, deducted_vat TEXT, "
        "nondeductible_vat TEXT, has_reverse_charge INTEGER, matched_document_id TEXT, "
        "match_method TEXT)"
    )


def _booking(db_conn, *, year=2023, vat="210.00", matched=None, number="E23/00000001"):
    db_conn.execute(
        "INSERT INTO accountant_journal_bookings "
        "(source, year, quarter, period, booking_no, document_number, supplier, "
        "deducted_vat, matched_document_id, match_method) "
        "VALUES ('accountant_journal', ?, 1, ?, '23600001', ?, 'Energie Exemple', ?, ?, ?)",
        (year, f"{year}-Q1", number, vat, matched, "document_number" if matched else "unmatched"),
    )


def test_alarm_when_a_deducted_invoice_is_not_in_komptine(db_conn):
    """The one thing the journal archive must shout about (art. 3 AR n°3)."""
    _journal_archive(db_conn)
    _booking(db_conn)
    db_conn.commit()

    check = audit._check_deducted_invoices_missing_from_komptine(db_conn)

    assert check.passed is False
    assert check.severity == "error"
    assert "210.00" in check.details
    assert "E23/00000001" in check.details


def test_no_alarm_when_the_deduction_has_its_invoice(db_conn):
    _journal_archive(db_conn)
    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file) VALUES ('doc-1', 'ch1', 'purchase_invoice', 'Energie Exemple', "
        "'E23/00000001', '2023-02-01', '1000.00', '210.00', '1210.00', 'f.pdf')"
    )
    _booking(db_conn, matched="doc-1")
    db_conn.commit()

    assert audit._check_deducted_invoices_missing_from_komptine(db_conn).passed is True


def test_a_missing_invoice_without_a_deduction_is_silent(db_conn):
    """A pièce komptine does not hold, for VAT nobody claimed, costs nothing."""
    _journal_archive(db_conn)
    _booking(db_conn, vat="0")
    db_conn.commit()

    assert audit._check_deducted_invoices_missing_from_komptine(db_conn).passed is True


def test_the_alarm_is_scoped_to_the_year_when_one_is_given(db_conn):
    _journal_archive(db_conn)
    _booking(db_conn, year=2023, vat="210.00")
    _booking(db_conn, year=2024, vat="21.00", number="0240001")
    db_conn.commit()

    assert "210.00" in audit._check_deducted_invoices_missing_from_komptine(db_conn, 2023).details
    assert (
        "21.00" not in audit._check_deducted_invoices_missing_from_komptine(db_conn, 2023).details
    )
    assert audit._check_deducted_invoices_missing_from_komptine(db_conn, 2025).passed is True


def test_the_alarm_tolerates_a_database_without_the_journal_archive(db_conn):
    """No journals imported yet ⇒ nothing to say, not a crash."""
    db_conn.execute("DROP TABLE IF EXISTS accountant_journal_bookings")
    db_conn.commit()

    assert audit._check_deducted_invoices_missing_from_komptine(db_conn).passed is True


# --- spreadsheet-wrecked invoice numbers -------------------------------------


def test_a_scientific_notation_number_is_flagged(db_conn):
    """Excel turns a long all-digit invoice number into 2.02E+13."""
    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file) VALUES ('d1', 'ch1', 'purchase_invoice', 'Brico Exemple', '2.02E+13', "
        "'2023-05-23', '50.00', '10.50', '60.50', 'f.pdf')"
    )
    db_conn.commit()

    check = audit._check_mangled_document_numbers(db_conn)

    assert check.passed is False
    assert "2.02E+13" in check.details


def test_a_normal_number_is_not_flagged(db_conn):
    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file) VALUES ('d1', 'ch1', 'purchase_invoice', 'Brico Exemple', '20230000000001', "
        "'2023-05-23', '50.00', '10.50', '60.50', 'f.pdf')"
    )
    db_conn.commit()

    assert audit._check_mangled_document_numbers(db_conn).passed is True


# ---------------------------------------------------------------------------
# Year attribution on global checks
# ---------------------------------------------------------------------------
#
# A global check scans every exercise at once, so a bare failure leaves the
# reader unable to tell whether the problem sits in a filed year or in the one
# being worked on.  Every failing global check therefore carries the calendar
# years its subjects fall in.


def test_years_from_extracts_and_sorts_distinct_years(db_conn):
    assert audit._years_from(db_conn, ["2023-05-01", "2021-12-31", "2023-01-01"]) == [
        "2021",
        "2023",
    ]


def test_years_from_marks_an_undated_subject(db_conn):
    """A missing or unparseable date is reported as "?", never dropped."""
    assert audit._years_from(db_conn, [None, "", "not-a-date", "2022-03-01"]) == ["2022", "?"]


def test_a_passing_global_check_carries_no_years(clean_db):
    for check in run_audit(clean_db).checks:
        assert check.passed
        assert check.years == []


def test_sign_mismatch_names_the_transaction_years(vat_db):
    _insert_bank_tx(vat_db, 1, "121.00", tx_date="2022-06-01")
    _insert_bank_tx(vat_db, 2, "242.00", tx_date="2024-02-03")
    _insert_doc_with_type(vat_db, "doc1", "purchase_invoice", "121.00")
    _insert_doc_with_type(vat_db, "doc2", "purchase_invoice", "242.00")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    _insert_allocation(vat_db, 2, "doc2", Decimal("242.00"))
    vat_db.commit()

    check = audit._check_allocation_sign_mismatches(vat_db)

    assert not check.passed
    assert check.years == ["2022", "2024"]
    assert "2022, 2024" in check.details


def test_orphaned_allocation_years_come_from_the_surviving_side(vat_db):
    """The bank tx is gone; the document still dates the orphan."""
    _insert_bank_tx(vat_db, 1, "121.00", tx_date="2021-09-09")
    _insert_doc_with_type(vat_db, "doc1", "purchase_invoice", "121.00")
    vat_db.execute("UPDATE documents SET document_date = '2021-09-09' WHERE id = 'doc1'")
    _insert_allocation(vat_db, 1, "doc1", Decimal("121.00"))
    vat_db.commit()
    # Orphan the allocation the way a broken deletion would.
    vat_db.execute("PRAGMA foreign_keys = OFF")
    vat_db.execute("DELETE FROM bank_transactions WHERE id = 1")
    vat_db.commit()
    vat_db.execute("PRAGMA foreign_keys = ON")

    check = audit._check_orphaned_allocations(vat_db)

    assert not check.passed
    assert check.years == ["2021"]


def test_sub_cent_amounts_name_their_entry_years(clean_db):
    clean_db.execute(
        "INSERT INTO journal_entries (entry_date, journal_code, description) "
        "VALUES ('2022-03-01', 'OD', 'crypto precision')"
    )
    entry_id = clean_db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
    clean_db.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, '550', '7951.472', '0')",
        (entry_id,),
    )
    clean_db.commit()

    check = audit._check_sub_cent_journal_amounts(clean_db)

    assert not check.passed
    assert check.years == ["2022"]
    assert "2022" in check.details


def test_bs_currency_mixing_names_every_year_the_account_carries(clean_db):
    add_account(clean_db, "400", "Clients", "asset")
    for date, currency in (("2023-01-15", "USD"), ("2025-02-15", None)):
        clean_db.execute(
            "INSERT INTO journal_entries (entry_date, journal_code, description) "
            "VALUES (?, 'OD', 'mixed')",
            (date,),
        )
        entry_id = clean_db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        clean_db.execute(
            "INSERT INTO journal_entry_lines "
            "(entry_id, account_code, debit, credit, original_currency) "
            "VALUES (?, '400', '50', '0', ?)",
            (entry_id, currency),
        )
    clean_db.commit()

    check = audit._check_bs_currency_mixing(clean_db)

    assert not check.passed
    assert check.years == ["2023", "2025"]


def test_invalid_account_reference_names_its_entry_year(clean_db):
    clean_db.execute(
        "INSERT INTO journal_entries (entry_date, journal_code, description) "
        "VALUES ('2024-07-07', 'OD', 'unknown account')"
    )
    entry_id = clean_db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
    clean_db.commit()
    # The FK is what normally prevents this; the check exists for the rows that
    # got in anyway (a dropped account, a raw-SQL write).
    clean_db.execute("PRAGMA foreign_keys = OFF")
    clean_db.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, '99999', '10', '0')",
        (entry_id,),
    )
    clean_db.commit()
    clean_db.execute("PRAGMA foreign_keys = ON")

    check = audit._check_valid_account_references(clean_db)

    assert not check.passed
    assert check.years == ["2024"]
    assert "99999" in check.details


def test_mangled_number_names_the_document_year(db_conn):
    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file) VALUES ('d1', 'ch1', 'purchase_invoice', 'Brico Exemple', '2.02E+13', "
        "'2023-05-23', '50.00', '10.50', '60.50', 'f.pdf')"
    )
    db_conn.commit()

    check = audit._check_mangled_document_numbers(db_conn)

    assert check.years == ["2023"]
    assert "2023" in check.details


# ---------------------------------------------------------------------------
# FA note vs balance sheet + class-2 credits (a contractor's refund pattern)
# ---------------------------------------------------------------------------


@pytest.fixture
def fa_db(db_conn):
    """A booked, registered fixed asset whose note foots to the balance sheet."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "221", "Constructions", "asset")
    add_account(db_conn, "2219", "Amort. constructions (-)", "asset")
    add_account(db_conn, "270", "Immobilisations en cours", "asset")
    add_account(db_conn, "5501", "Banque", "asset")
    add_account(db_conn, "6302", "Dotations amortissements", "expense")
    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("5501", Decimal("10000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("10000")),
        ],
    )
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) VALUES (1, 'BE123', '2025-03-01', "
        "'2025-03-01', '-1000.00', 'Exemple BV', 'ref-pay', 'test', '5501')"
    )
    create_journal_entry(
        db_conn,
        "2025-03-01",
        "FIN",
        "Bank: Exemple BV",
        [
            JournalEntryLine("221", Decimal("1000.00"), Decimal("0")),
            JournalEntryLine("5501", Decimal("0"), Decimal("1000.00")),
        ],
        bank_transaction_id=1,
    )
    from komptine.fixed_assets import add_asset

    add_asset(
        db_conn,
        "Travaux Exemple",
        "221",
        "6302",
        "2219",
        "2025-03-01",
        Decimal("1000.00"),
        10,
        bank_transaction_id=1,
    )
    db_conn.commit()
    return db_conn


class TestFaNoteTiesToBalanceSheet:
    def test_registered_booking_foots(self, fa_db):
        check = audit._check_fa_note_ties_to_balance_sheet(fa_db, 2025)
        assert check.passed, check.details

    def test_register_cost_drifted_from_ledger_fails(self, fa_db):
        # The register believes the asset cost more than the ledger booked —
        # exactly what an unregistered refund produces over time.
        fa_db.execute("UPDATE fixed_assets SET acquisition_cost = '1050.00'")
        fa_db.commit()
        check = audit._check_fa_note_ties_to_balance_sheet(fa_db, 2025)
        assert not check.passed
        assert "22/27" in check.details
        assert "-50.00" in check.details

    def test_unregistered_class2_credit_fails_global(self, fa_db):
        # A supplier refund credited to 221 that the register never learns of
        # (a contractor's refund pattern) breaks the footing for the open year.
        create_journal_entry(
            fa_db,
            "2025-06-30",
            "OD",
            "Remboursement TVA",
            [
                JournalEntryLine("5501", Decimal("50.00"), Decimal("0")),
                JournalEntryLine("221", Decimal("0"), Decimal("50.00")),
            ],
        )
        fa_db.commit()
        check = audit._check_fa_note_ties_to_balance_sheet(fa_db, None)
        assert not check.passed
        assert "2025" in check.years

    def test_bnb_filed_years_are_skipped_in_global_mode(self, fa_db):
        fa_db.execute("UPDATE fixed_assets SET acquisition_cost = '1050.00'")
        fa_db.execute(
            "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
            "VALUES (2025, '2026-01-01T00:00:00+00:00', 'tester')"
        )
        fa_db.commit()
        check = audit._check_fa_note_ties_to_balance_sheet(fa_db, None)
        assert check.passed  # 2025 is filed → frozen, asserted at deposit time
        # ... but the year-scoped run still reports the drift when asked.
        scoped = audit._check_fa_note_ties_to_balance_sheet(fa_db, 2025)
        assert not scoped.passed


class TestClass2CreditsWithoutRegisterEvent:
    def _refund_entry(self, conn, bank_transaction_id=None):
        return create_journal_entry(
            conn,
            "2025-06-30",
            "FIN" if bank_transaction_id else "OD",
            "Remboursement TVA facture 250001",
            [
                JournalEntryLine("5501", Decimal("50.00"), Decimal("0")),
                JournalEntryLine("221", Decimal("0"), Decimal("50.00")),
            ],
            bank_transaction_id=bank_transaction_id,
        )

    def test_unexplained_credit_warns(self, fa_db):
        entry_id = self._refund_entry(fa_db)
        fa_db.commit()
        check = audit._check_class2_credits_without_register_event(fa_db, 2025)
        assert not check.passed
        assert f"entry {entry_id}" in check.details
        assert check.years == ["2025"]

    def test_offset_to_the_assets_transaction_explains_it(self, fa_db):
        fa_db.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
            "bank_ref, import_batch, account_code) VALUES (2, 'BE123', '2025-06-30', "
            "'2025-06-30', '50.00', 'Exemple BV', 'ref-refund', 'test', '5501')"
        )
        self._refund_entry(fa_db, bank_transaction_id=2)
        from komptine.entities import create_entity

        contractor = create_entity(fa_db, "Exemple BV")
        fa_db.execute("UPDATE bank_transactions SET entity_id = ?", (contractor.id,))
        fa_db.commit()
        from komptine.matching import create_offset

        create_offset(fa_db, 1, 2, username="tester")
        check = audit._check_class2_credits_without_register_event(fa_db, 2025)
        assert check.passed, check.details

    def test_disposal_that_year_explains_it(self, fa_db):
        create_journal_entry(
            fa_db,
            "2025-09-30",
            "OD",
            "Cession travaux",
            [
                JournalEntryLine("5501", Decimal("1000.00"), Decimal("0")),
                JournalEntryLine("221", Decimal("0"), Decimal("1000.00")),
            ],
        )
        fa_db.execute("UPDATE fixed_assets SET disposal_date = '2025-09-30'")
        fa_db.commit()
        check = audit._check_class2_credits_without_register_event(fa_db, 2025)
        assert check.passed, check.details

    def test_class2_transfer_in_the_same_entry_explains_it(self, fa_db):
        create_journal_entry(
            fa_db,
            "2025-10-01",
            "OD",
            "Activation immobilisation en cours",
            [
                JournalEntryLine("221", Decimal("500.00"), Decimal("0")),
                JournalEntryLine("270", Decimal("0"), Decimal("500.00")),
            ],
        )
        fa_db.commit()
        check = audit._check_class2_credits_without_register_event(fa_db, 2025)
        assert check.passed, check.details

    def test_depreciation_contras_and_ouv_are_ignored(self, fa_db):
        create_journal_entry(
            fa_db,
            "2025-12-31",
            "OD",
            "Dotation",
            [
                JournalEntryLine("6302", Decimal("100.00"), Decimal("0")),
                JournalEntryLine("2219", Decimal("0"), Decimal("100.00")),
            ],
        )
        fa_db.commit()
        check = audit._check_class2_credits_without_register_event(fa_db, 2025)
        assert check.passed, check.details
