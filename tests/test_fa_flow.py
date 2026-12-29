"""Tests for the fixed-asset register flow: journal VAT split on match,
pending entries, and sanity check."""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.audit import run_audit
from komptine.exceptions import ValidationError
from komptine.fixed_assets import (
    add_asset,
    fixed_asset_vat_grid_violations,
    get_asset,
    pending_fixed_assets,
    update_asset,
)
from komptine.journal import JournalEntryLine, create_journal_entry, get_journal_entry
from komptine.matching import book_bank_transaction, manual_match


@pytest.fixture
def fa_flow_db(db_conn):
    """DB with accounts, periods, bank account, and a bank TX for furniture purchase."""
    add_account(db_conn, "240", "Mobilier", "asset")
    add_account(db_conn, "2490", "Amort. mobilier", "asset")
    add_account(db_conn, "6304", "Dotation amort. mobilier", "expense")
    add_account(db_conn, "411", "TVA à récupérer", "asset")
    add_account(db_conn, "451", "TVA à payer", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "5501", "Banque KBC", "asset")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    add_account(db_conn, "6110", "Entretien", "expense")

    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '5501')"
    )

    db_conn.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Exemple Mobilier', 'supplier')"
    )
    supplier_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Telenet', 'supplier')")
    telenet_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    # Furniture purchase: -447.70 gross (370.00 net + 77.70 VAT at 21%)
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-04-08",
            "2025-04-08",
            "-447.70",
            "Exemple Mobilier",
            "REF-FA1",
            "batch1",
            "5501",
            supplier_id,
        ),
    )

    # A regular expense TX
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-04-14",
            "2025-04-14",
            "-100.00",
            "Telenet",
            "REF-EXP1",
            "batch1",
            "5501",
            telenet_id,
        ),
    )

    db_conn.commit()
    return db_conn


def _insert_document(
    conn,
    doc_id,
    excl_vat,
    vat,
    incl_vat,
    doc_type="purchase_invoice",
    vat_grid_code="83",
):
    """Insert a test document with VAT line, linked to the supplier entity."""
    entity_id = conn.execute("SELECT id FROM entities WHERE name = 'Exemple Mobilier'").fetchone()[
        "id"
    ]
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, amount_excl_vat, vat_amount, "
        "amount_incl_vat, supplier_or_customer, document_number, document_date, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            doc_id,
            f"hash-{doc_id}",
            doc_type,
            str(excl_vat),
            str(vat),
            str(incl_vat),
            "Exemple Mobilier",
            doc_id,
            "2025-04-08",
            "test.pdf",
            entity_id,
        ),
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, ?, ?, ?, ?)",
        (doc_id, "0.21", str(excl_vat), str(vat), vat_grid_code),
    )
    conn.commit()


# --- Booking without document: gross entry ---


def test_book_without_document_gross_entry(fa_flow_db):
    """Booking a bank TX to a class 2 account without a document books the full gross amount."""
    txns = fa_flow_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    tx_id = txns[0]["id"]

    entry_id = book_bank_transaction(fa_flow_db, tx_id, "240")
    entry = get_journal_entry(fa_flow_db, entry_id)

    assert len(entry.lines) == 2
    asset_line = next(ln for ln in entry.lines if ln.account_code == "240")
    bank_line = next(ln for ln in entry.lines if ln.account_code == "5501")
    assert asset_line.debit == Decimal("447.70")
    assert bank_line.credit == Decimal("447.70")


# --- Booking with document: VAT split ---


def test_book_with_document_no_vat_split(fa_flow_db):
    """Booking a bank TX with a linked document creates a 2-line gross entry."""
    _insert_document(fa_flow_db, "DOC001", "370.00", "77.70", "447.70")

    txns = fa_flow_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    tx_id = txns[0]["id"]

    fa_flow_db.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, ?)",
        (tx_id, "DOC001", "447.70"),
    )
    fa_flow_db.commit()

    entry_id = book_bank_transaction(fa_flow_db, tx_id, "240")
    entry = get_journal_entry(fa_flow_db, entry_id)

    assert len(entry.lines) == 2
    asset_line = next(ln for ln in entry.lines if ln.account_code == "240")
    bank_line = next(ln for ln in entry.lines if ln.account_code == "5501")
    assert asset_line.debit == Decimal("447.70")
    assert bank_line.credit == Decimal("447.70")


# --- Rebook on match ---


def test_match_links_to_existing_entry(fa_flow_db):
    """Matching a document to an already-booked TX links the allocation to the existing entry."""
    _insert_document(fa_flow_db, "DOC002", "370.00", "77.70", "447.70")

    txns = fa_flow_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    tx_id = txns[0]["id"]

    entry_id = book_bank_transaction(fa_flow_db, tx_id, "240")
    entry = get_journal_entry(fa_flow_db, entry_id)
    assert len(entry.lines) == 2

    manual_match(fa_flow_db, tx_id, "DOC002")

    # Entry still exists (no rebook/delete)
    entry_row = fa_flow_db.execute(
        "SELECT id FROM journal_entries WHERE bank_transaction_id = ?", (tx_id,)
    ).fetchone()
    assert entry_row is not None
    assert entry_row["id"] == entry_id

    # Allocation linked to the existing entry
    alloc = fa_flow_db.execute(
        "SELECT journal_entry_id FROM allocations "
        "WHERE bank_transaction_id = ? AND document_id = 'DOC002'",
        (tx_id,),
    ).fetchone()
    assert alloc["journal_entry_id"] == entry_id


def test_rebook_on_match_updates_fa_register(fa_flow_db):
    """When a document is matched to an already-booked TX that has an FA entry,
    acquisition_cost stays gross and net_acquisition_cost derives the net amount."""
    _insert_document(fa_flow_db, "DOC003", "370.00", "77.70", "447.70")

    txns = fa_flow_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    tx_id = txns[0]["id"]

    # Book to 240 (gross)
    book_bank_transaction(fa_flow_db, tx_id, "240")

    # Register the FA (with gross amount initially)
    asset_id = add_asset(
        fa_flow_db,
        label="Test machine",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-04-08",
        acquisition_cost=Decimal("447.70"),
        useful_life_years=5,
        bank_transaction_id=tx_id,
    )

    # Now match the document — rebooks but acquisition_cost stays gross
    manual_match(fa_flow_db, tx_id, "DOC003")

    asset = get_asset(fa_flow_db, asset_id)
    assert asset.acquisition_cost == Decimal("447.70")
    assert asset.recoverable_vat == Decimal("77.70")
    assert asset.net_acquisition_cost == Decimal("370.00")


# --- Pending fixed assets ---


def test_pending_fixed_assets(fa_flow_db):
    """Booking to a class 2 account without an FA entry shows as pending."""
    txns = fa_flow_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    tx_id = txns[0]["id"]

    book_bank_transaction(fa_flow_db, tx_id, "240")

    pending = pending_fixed_assets(fa_flow_db)
    assert len(pending) == 1
    assert pending[0].bank_transaction_id == tx_id
    assert pending[0].account_code == "240"
    assert pending[0].amount == Decimal("447.70")


def test_pending_clears_after_registration(fa_flow_db):
    """Once an FA entry is created with the bank_transaction_id, it's no longer pending."""
    txns = fa_flow_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    tx_id = txns[0]["id"]

    book_bank_transaction(fa_flow_db, tx_id, "240")
    assert len(pending_fixed_assets(fa_flow_db)) == 1

    add_asset(
        fa_flow_db,
        label="Test machine",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-04-08",
        acquisition_cost=Decimal("447.70"),
        useful_life_years=5,
        bank_transaction_id=tx_id,
    )

    assert len(pending_fixed_assets(fa_flow_db)) == 0


def test_non_asset_booking_not_pending(fa_flow_db):
    """Booking to a non-class-2 account should not appear as pending."""
    txns = fa_flow_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    tx_id = txns[1]["id"]  # expense TX

    book_bank_transaction(fa_flow_db, tx_id, "6110")

    pending = pending_fixed_assets(fa_flow_db)
    assert len(pending) == 0


def test_pending_excludes_financial_fixed_assets(fa_flow_db):
    """Class 28 (financial fixed assets: loans to affiliated companies,
    participations) is a balance-sheet fixed asset but NON-depreciable, so a
    debit to it must not be offered as a pending depreciable-asset acquisition --
    while an ordinary depreciable class-24 booking still is.

    The pending filter does not span classes 20-28: intercompany-loan disbursements
    can never be registered."""
    add_account(fa_flow_db, "281", "Loan to affiliated company", "asset")
    fa_flow_db.commit()
    txns = fa_flow_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    furniture_tx, loan_tx = txns[0]["id"], txns[1]["id"]

    book_bank_transaction(fa_flow_db, furniture_tx, "240")  # class 24 -- depreciable
    book_bank_transaction(fa_flow_db, loan_tx, "281")  # class 28 -- financial fixed asset

    pending = pending_fixed_assets(fa_flow_db)
    assert {p.account_code for p in pending} == {"240"}
    assert all(p.account_code != "281" for p in pending)


def _book_furniture_sale_through_the_bank(conn) -> int:
    """Sell furniture for 150: D bank, D 2409 (its depreciation), C 240 (its cost)."""
    from komptine.journal import JournalEntryLine, create_journal_entry

    add_account(conn, "2409", "Amortissements actés sur mobilier (-)", "asset")
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES ('BE123', '2025-09-01', '2025-09-01', '150.00', 'Alpha NV', "
        "'REF-SALE', 'batch1', '5501')"
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    create_journal_entry(
        conn,
        "2025-09-01",
        "FIN",
        "Sale of furniture",
        [
            JournalEntryLine("5501", Decimal("150"), Decimal("0")),
            JournalEntryLine("2409", Decimal("300"), Decimal("0")),
            JournalEntryLine("240", Decimal("0"), Decimal("450")),
        ],
        bank_transaction_id=tx_id,
    )
    conn.commit()
    return tx_id


def test_pending_skips_a_debit_on_a_four_digit_contra(fa_flow_db):
    """A disposal debiting 2409 is not an acquisition: offering it would register
    an asset on 2409 and create a contra 24099 for it."""
    _book_furniture_sale_through_the_bank(fa_flow_db)
    assert pending_fixed_assets(fa_flow_db) == []


def test_register_names_a_contra_it_creates_as_the_seeded_chart_does(db_conn):
    """One wording per account: the register's auto-created 2419 / 6302 read
    like the bundled chart's."""
    from komptine.accounts import get_account

    add_account(db_conn, "241", "Matériel roulant", "asset")
    add_asset(
        db_conn,
        label="Utility van",
        asset_account="241",
        depreciation_account="6302",
        accumulated_account="2419",
        acquisition_date="2025-01-01",
        acquisition_cost=Decimal("10000"),
        useful_life_years=5,
    )
    assert get_account(db_conn, "2419").label == "Amortissements actés sur matériel roulant (-)"
    assert get_account(db_conn, "2419").parent_code == "241"
    assert get_account(db_conn, "6302").label == "Dotation amort. immobilisations corporelles"


# --- Audit sanity check ---


def test_audit_check_passes_when_register_matches_gl(fa_flow_db):
    """Audit passes when GL debits match registered acquisition costs."""
    add_account(fa_flow_db, "100", "Capital", "equity")

    txns = fa_flow_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    tx_id = txns[0]["id"]

    book_bank_transaction(fa_flow_db, tx_id, "240")

    add_asset(
        fa_flow_db,
        label="Test machine",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-04-08",
        acquisition_cost=Decimal("447.70"),
        useful_life_years=5,
        bank_transaction_id=tx_id,
    )

    result = run_audit(fa_flow_db)
    cov = next(c for c in result.checks if c.name == "Fixed-asset register coverage")
    assert cov.passed


def test_audit_check_warns_on_mismatch(fa_flow_db):
    """Audit warns when GL debits don't match registered costs."""
    add_account(fa_flow_db, "100", "Capital", "equity")

    txns = fa_flow_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    tx_id = txns[0]["id"]

    book_bank_transaction(fa_flow_db, tx_id, "240")
    # Don't register the asset — mismatch

    result = run_audit(fa_flow_db)
    cov = next(c for c in result.checks if c.name == "Fixed-asset register coverage")
    assert not cov.passed
    assert "240" in cov.details


def test_audit_check_excludes_financial_fixed_assets(fa_flow_db):
    """Class 28 (financial fixed assets) debits must not trigger the FA register
    coverage check -- non-depreciable, never registered -- while an unregistered
    class-24 booking still does. Audit-side mirror of
    test_pending_excludes_financial_fixed_assets (the two filters must agree)."""
    add_account(fa_flow_db, "100", "Capital", "equity")
    add_account(fa_flow_db, "281", "Loan to affiliated company", "asset")
    fa_flow_db.commit()
    txns = fa_flow_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    furniture_tx, loan_tx = txns[0]["id"], txns[1]["id"]

    book_bank_transaction(fa_flow_db, furniture_tx, "240")  # class 24 -- depreciable, unregistered
    book_bank_transaction(fa_flow_db, loan_tx, "281")  # class 28 -- financial fixed asset

    result = run_audit(fa_flow_db)
    cov = next(c for c in result.checks if c.name == "Fixed-asset register coverage")
    assert not cov.passed  # the unregistered class-24 booking still triggers
    assert "240" in cov.details
    assert "281" not in cov.details  # but the class-28 loan is excluded


def test_audit_check_excludes_contra_accounts(fa_flow_db):
    """Debits to 2x9 contra accounts should not trigger the check."""
    add_account(fa_flow_db, "100", "Capital", "equity")

    from komptine.journal import JournalEntryLine, create_journal_entry

    # Post a debit to accumulated depreciation account (2490) — e.g. disposal
    create_journal_entry(
        fa_flow_db,
        "2025-06-01",
        "OD",
        "Disposal reversal",
        [
            JournalEntryLine("2490", Decimal("500"), Decimal("0")),
            JournalEntryLine("240", Decimal("0"), Decimal("500")),
        ],
    )
    fa_flow_db.commit()

    result = run_audit(fa_flow_db)
    cov = next(c for c in result.checks if c.name == "Fixed-asset register coverage")
    # Should not flag 2490 as a mismatch
    assert "2490" not in (cov.details or "")


def test_audit_check_excludes_trailing_nine_contra_accounts(fa_flow_db):
    """A disposal's reprise debit on an ``asset_account + '9'`` contra (the
    ``depreciation_accounts_for`` convention — 241 → 2419, 240 → 2409) must not
    read as an unregistered acquisition: the check once excluded only
    third-position-9 codes."""
    add_account(fa_flow_db, "100", "Capital", "equity")
    add_account(fa_flow_db, "2409", "Amort. actés s/ mobilier", "asset")
    add_account(fa_flow_db, "661", "Moins-values sur réalisations", "expense")
    add_account(fa_flow_db, "416", "Créances diverses", "asset")

    from komptine.journal import JournalEntryLine, create_journal_entry

    create_journal_entry(
        fa_flow_db,
        "2025-06-01",
        "OD",
        "Cession — sortie du mobilier",
        [
            JournalEntryLine("416", Decimal("1500"), Decimal("0")),
            JournalEntryLine("2409", Decimal("1200"), Decimal("0")),
            JournalEntryLine("661", Decimal("300"), Decimal("0")),
            JournalEntryLine("240", Decimal("0"), Decimal("3000")),
        ],
    )
    fa_flow_db.commit()

    result = run_audit(fa_flow_db)
    cov = next(c for c in result.checks if c.name == "Fixed-asset register coverage")
    assert "2409" not in (cov.details or "")


# --- Fixed-asset VAT classification: documents must be grid 83 (capital goods) ---


def _link_doc_to_furniture_tx(conn, doc_id, vat_grid_code):
    """Insert a document with the given grid and allocate it to the furniture TX."""
    _insert_document(conn, doc_id, "370.00", "77.70", "447.70", vat_grid_code=vat_grid_code)
    tx_id = conn.execute("SELECT id FROM bank_transactions ORDER BY id").fetchone()["id"]
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, ?)",
        (tx_id, doc_id, "447.70"),
    )
    conn.commit()
    return tx_id


def _register_furniture_asset(conn, tx_id):
    return add_asset(
        conn,
        label="Furniture",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-04-08",
        acquisition_cost=Decimal("447.70"),
        useful_life_years=5,
        bank_transaction_id=tx_id,
    )


def test_register_accepts_grid_83(fa_flow_db):
    tx_id = _link_doc_to_furniture_tx(fa_flow_db, "DOC83", "83")
    asset_id = _register_furniture_asset(fa_flow_db, tx_id)
    assert get_asset(fa_flow_db, asset_id) is not None


@pytest.mark.parametrize("grid", ["TAX", "OTHER", "WRITEOFF"])
def test_register_accepts_non_vat_grids(fa_flow_db, grid):
    """Non-VAT grids are acceptable (private-party purchase, levy, write-off)."""
    tx_id = _link_doc_to_furniture_tx(fa_flow_db, f"DOC{grid}", grid)
    asset_id = _register_furniture_asset(fa_flow_db, tx_id)
    assert get_asset(fa_flow_db, asset_id) is not None


@pytest.mark.parametrize("grid", ["81", "82", "86", "87", "88", "45"])
def test_register_rejects_non_capital_grids(fa_flow_db, grid):
    """81/82 (goods/services) and reverse-charge regime grids are not capital goods."""
    tx_id = _link_doc_to_furniture_tx(fa_flow_db, f"DOC{grid}", grid)
    with pytest.raises(ValidationError, match="grid 83"):
        _register_furniture_asset(fa_flow_db, tx_id)


def test_register_rejects_null_grid(fa_flow_db):
    tx_id = _link_doc_to_furniture_tx(fa_flow_db, "DOCNULL", None)
    with pytest.raises(ValidationError, match="grid 83"):
        _register_furniture_asset(fa_flow_db, tx_id)


def test_register_no_document_is_allowed(fa_flow_db):
    """A bank TX with no linked document registers fine (the link is optional)."""
    tx_id = fa_flow_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchone()["id"]
    asset_id = _register_furniture_asset(fa_flow_db, tx_id)
    assert get_asset(fa_flow_db, asset_id) is not None


def test_violations_lists_offending_lines(fa_flow_db):
    tx_id = _link_doc_to_furniture_tx(fa_flow_db, "DOC82", "82")
    assert fixed_asset_vat_grid_violations(fa_flow_db, tx_id) == [("DOC82", "82")]


def test_violations_empty_for_grid_83(fa_flow_db):
    tx_id = _link_doc_to_furniture_tx(fa_flow_db, "DOC83b", "83")
    assert fixed_asset_vat_grid_violations(fa_flow_db, tx_id) == []


def test_update_asset_rejects_relinking_to_bad_grid(fa_flow_db):
    """Re-pointing an asset's bank_transaction_id to a TX whose doc is non-83 fails."""
    tx_id = fa_flow_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchone()["id"]
    asset_id = _register_furniture_asset(fa_flow_db, tx_id)
    _link_doc_to_furniture_tx(fa_flow_db, "DOC81", "81")
    with pytest.raises(ValidationError, match="grid 83"):
        update_asset(fa_flow_db, asset_id, bank_transaction_id=tx_id)


# --- A booking split between class 2 and a charge: only the capitalised part is grid 83 ---
#
# The furniture payment (447.70) settles a chair the books capitalise (320.00 + 67.20 VAT =
# 387.20 on 240) and paper they charge to the year (50.00 + 10.50 VAT = 60.50 on 6110).


def _furniture_tx(conn) -> int:
    return conn.execute("SELECT id FROM bank_transactions ORDER BY id").fetchone()["id"]


def _book_furniture_tx(conn, debits, credited=()) -> int:
    """Book the furniture payment: ``[(account, amount)]`` debited, and credited beside the bank."""
    tx_id = _furniture_tx(conn)
    paid = sum((Decimal(a) for _, a in debits), Decimal("0")) - sum(
        (Decimal(a) for _, a in credited), Decimal("0")
    )
    create_journal_entry(
        conn,
        "2025-04-08",
        "FIN",
        "Furniture and supplies",
        [JournalEntryLine(account, Decimal(amount), Decimal("0")) for account, amount in debits]
        + [JournalEntryLine(account, Decimal("0"), Decimal(amount)) for account, amount in credited]
        + [JournalEntryLine("5501", Decimal("0"), paid)],
        bank_transaction_id=tx_id,
    )
    conn.commit()
    return tx_id


def _invoice(conn, doc_id, lines, *, allocated=None, doc_type="purchase_invoice") -> None:
    """A document with a VAT line per ``(base, vat, grid)``, allocated to the furniture payment."""
    excl = sum((Decimal(base) for base, _, _ in lines), Decimal("0"))
    vat = sum((Decimal(v) for _, v, _ in lines), Decimal("0"))
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, amount_excl_vat, vat_amount, "
        "amount_incl_vat, supplier_or_customer, document_number, document_date, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, 'Exemple Mobilier', ?, '2025-04-08', 'test.pdf')",
        (doc_id, f"hash-{doc_id}", doc_type, str(excl), str(vat), str(excl + vat), doc_id),
    )
    for base, line_vat, grid in lines:
        conn.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES (?, '0.21', ?, ?, ?)",
            (doc_id, base, line_vat, grid),
        )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, ?)",
        (_furniture_tx(conn), doc_id, allocated or str(excl + vat)),
    )
    conn.commit()


def _register_the_chair(conn, tx_id, cost="387.20"):
    return add_asset(
        conn,
        label="Chair",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-04-08",
        acquisition_cost=Decimal(cost),
        useful_life_years=5,
        bank_transaction_id=tx_id,
    )


CHAIR = ("320.00", "67.20")
PAPER = ("50.00", "10.50")
CHAIR_AND_PAPER = [("240", "387.20"), ("6110", "60.50")]


@pytest.mark.parametrize("grid", ["81", "82", "86", "87", "88", "45", None])
def test_a_mixed_invoice_registers_its_capitalised_part(fa_flow_db, grid):
    """The paper charged to the year keeps its own grid: it is no part of the asset."""
    tx_id = _book_furniture_tx(fa_flow_db, CHAIR_AND_PAPER)
    _invoice(fa_flow_db, "MIX", [(*CHAIR, "83"), (*PAPER, grid)])

    assert fixed_asset_vat_grid_violations(fa_flow_db, tx_id) == []
    asset = get_asset(fa_flow_db, _register_the_chair(fa_flow_db, tx_id))
    assert asset.acquisition_cost == Decimal("387.20")


def test_a_mixed_invoice_nets_the_vat_of_the_capitalised_part_only(fa_flow_db):
    tx_id = _book_furniture_tx(fa_flow_db, CHAIR_AND_PAPER)
    _invoice(fa_flow_db, "MIX", [(*CHAIR, "83"), (*PAPER, "82")])

    asset = get_asset(fa_flow_db, _register_the_chair(fa_flow_db, tx_id))
    assert asset.recoverable_vat == Decimal("67.20")
    assert asset.net_acquisition_cost == Decimal("320.00")


def test_the_capitalised_part_of_a_mixed_invoice_still_goes_on_83(fa_flow_db):
    """Both lines on 82: 447.70 on that grid, and the booking charges 60.50 only."""
    tx_id = _book_furniture_tx(fa_flow_db, CHAIR_AND_PAPER)
    _invoice(fa_flow_db, "MIX", [(*CHAIR, "82"), (*PAPER, "82")])

    assert fixed_asset_vat_grid_violations(fa_flow_db, tx_id) == [("MIX", "82"), ("MIX", "82")]
    with pytest.raises(ValidationError, match="grid 83") as refused:
        _register_the_chair(fa_flow_db, tx_id)
    assert "447.70" in str(refused.value)
    assert "60.50" in str(refused.value)


def test_a_cent_charged_to_the_year_does_not_lift_the_rule(fa_flow_db):
    tx_id = _book_furniture_tx(fa_flow_db, [("240", "447.69"), ("6110", "0.01")])
    _invoice(fa_flow_db, "ALL82", [("370.00", "77.70", "82")])

    with pytest.raises(ValidationError, match="grid 83"):
        _register_the_chair(fa_flow_db, tx_id, cost="447.69")


def test_two_invoices_settled_by_one_payment(fa_flow_db):
    tx_id = _book_furniture_tx(fa_flow_db, CHAIR_AND_PAPER)
    _invoice(fa_flow_db, "CHAIR", [(*CHAIR, "83")])
    _invoice(fa_flow_db, "PAPER", [(*PAPER, "82")])

    assert fixed_asset_vat_grid_violations(fa_flow_db, tx_id) == []
    assert _register_the_chair(fa_flow_db, tx_id)


def test_a_mixed_invoice_paid_by_half(fa_flow_db):
    """The amounts on each grid are scaled to what the payment settles."""
    tx_id = _book_furniture_tx(fa_flow_db, CHAIR_AND_PAPER)
    _invoice(
        fa_flow_db,
        "HALF",
        [("640.00", "134.40", "83"), ("100.00", "21.00", "82")],
        allocated="447.70",
    )

    assert fixed_asset_vat_grid_violations(fa_flow_db, tx_id) == []


def test_two_asset_accounts_leave_nothing_for_another_grid(fa_flow_db):
    """A payment split between two class 2 accounts is capitalised whole."""
    add_account(fa_flow_db, "230", "Installations", "asset")
    tx_id = _book_furniture_tx(fa_flow_db, [("240", "387.20"), ("230", "60.50")])
    _invoice(fa_flow_db, "MIX", [(*CHAIR, "83"), (*PAPER, "82")])

    assert fixed_asset_vat_grid_violations(fa_flow_db, tx_id) == [("MIX", "82")]


def test_a_financial_fixed_asset_is_outside_grid_83(fa_flow_db):
    """Grid 83 takes classes 20 to 27, not 28 (the notice, n° 155 and 156)."""
    add_account(fa_flow_db, "288", "Cautionnements", "asset")
    tx_id = _book_furniture_tx(fa_flow_db, [("240", "387.20"), ("288", "60.50")])
    _invoice(fa_flow_db, "MIX", [(*CHAIR, "83"), (*PAPER, "82")])

    assert fixed_asset_vat_grid_violations(fa_flow_db, tx_id) == []


def test_a_credit_note_on_the_charge_is_a_movement_outside_class_2(fa_flow_db):
    """A chair (508.20 on 240) paid net of a credit note on paper (60.50 back on 6110)."""
    tx_id = _book_furniture_tx(fa_flow_db, [("240", "508.20")], credited=[("6110", "60.50")])
    _invoice(fa_flow_db, "CHAIR", [("420.00", "88.20", "83")])
    _invoice(fa_flow_db, "CN", [(*PAPER, "82")], doc_type="credit_note_purchase_reversal")

    assert fixed_asset_vat_grid_violations(fa_flow_db, tx_id) == []


def test_the_refusal_says_why_and_both_ways_out(fa_flow_db):
    """The case of the small equipment read on 82 and booked on 240."""
    tx_id = _book_furniture_tx(fa_flow_db, [("240", "447.70")])
    _invoice(fa_flow_db, "DOC82", [("370.00", "77.70", "82")])

    with pytest.raises(ValidationError) as refused:
        _register_the_chair(fa_flow_db, tx_id, cost="447.70")
    message = str(refused.value)
    # Why: the grid follows the books.
    assert "class 2" in message and "grid 83" in message
    # What is wrong: the document, its grid and its amount.
    assert "document DOC82: 447.70 on grid 82" in message
    # The two ways out: the line to 83, or the payment to a charge.
    assert "PUT /documents/{doc_id}/vat-lines" in message
    assert "class 6" in message
    # And what does not decide it.
    assert "1,000" in message
