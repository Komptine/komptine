"""Tests for VAT return computation, submission import, and reconciliation."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

import pytest

from komptine.accounts import add_account
from komptine.exceptions import KomptineError, ValidationError
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.vat import (
    _parse_be_decimal,
    _parse_fr_period,
    compute_vat_return,
    import_submission,
    import_submissions_csv,
    reconcile,
    reconciliation_summary,
    submission_is_filed,
    update_submission,
    vat_timebar_states,
)


@pytest.fixture
def vat_db(db_conn):
    """DB with accounts, periods, and sample journal entries with VAT."""
    # Accounts
    add_account(db_conn, "400", "Clients", "asset")
    add_account(db_conn, "411", "TVA à récupérer", "asset")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    add_account(db_conn, "451", "TVA à payer", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "6140", "Carburant", "expense")
    add_account(db_conn, "700", "Ventes", "income")

    # Insert documents with VAT lines
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_purchase_1",
            "ch1",
            "purchase_invoice",
            "Supplier A",
            "P-001",
            "2025-01-15",
            "1000.00",
            "210.00",
            "1210.00",
            "p001.pdf",
        ),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, ?, ?, ?, ?)",
        ("doc_purchase_1", "0.21", "1000.00", "210.00", "82"),
    )

    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_sale_1",
            "ch2",
            "sale_invoice",
            "Client X",
            "S-001",
            "2025-02-10",
            "5000.00",
            "1050.00",
            "6050.00",
            "s001.pdf",
        ),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, ?, ?, ?, ?)",
        ("doc_sale_1", "0.21", "5000.00", "1050.00", "03"),
    )

    # Bank transactions + journal entries + allocations
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (1, "BE", "2025-01-15", "2025-01-15", "-1210.00", "Supplier A", "REF_P1", "batch1"),
    )
    purchase_entry_id = create_journal_entry(
        db_conn,
        "2025-01-15",
        "ACH",
        "Purchase services",
        [
            JournalEntryLine("6110", Decimal("1210.00"), Decimal("0"), "Supplier A"),
            JournalEntryLine("550", Decimal("0"), Decimal("1210.00"), "Supplier A"),
        ],
        bank_transaction_id=1,
    )
    db_conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, ?, ?, ?)",
        (1, "doc_purchase_1", "1210.00", purchase_entry_id),
    )

    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (2, "BE", "2025-02-10", "2025-02-10", "6050.00", "Client X", "REF_S1", "batch1"),
    )
    sale_entry_id = create_journal_entry(
        db_conn,
        "2025-02-10",
        "VEN",
        "Sale to Client X",
        [
            JournalEntryLine("550", Decimal("6050.00"), Decimal("0"), "Client X"),
            JournalEntryLine("700", Decimal("0"), Decimal("6050.00"), "Client X"),
        ],
        bank_transaction_id=2,
    )
    db_conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, ?, ?, ?)",
        (2, "doc_sale_1", "6050.00", sale_entry_id),
    )

    db_conn.commit()
    return db_conn


# --- compute_vat_return ---


def test_compute_vat_return_q1(vat_db):
    result = compute_vat_return(vat_db, 2025, 1, "quarter")
    assert result.year == 2025
    assert result.period == 1
    assert result.period_type == "quarter"

    # Purchase: grid 82 = 1000, grid 59 = 210
    assert result.grids["82"] == Decimal("1000.00")
    assert result.grids["59"] == Decimal("210.00")

    # Sale: grid 03 = 5000, grid 54 = 1050
    assert result.grids["03"] == Decimal("5000.00")
    assert result.grids["54"] == Decimal("1050.00")

    # Grid 71: balance = 54 - 59 = 1050 - 210 = 840
    assert result.grids["71"] == Decimal("840.00")


def test_compute_vat_return_empty_period(vat_db):
    """Q2 has no entries."""
    result = compute_vat_return(vat_db, 2025, 2, "quarter")
    assert all(v == Decimal("0") for v in result.grids.values())


def test_compute_vat_return_empty_period_q1(vat_db):
    """A period with no entries returns all-zero grids."""
    result = compute_vat_return(vat_db, 2024, 1, "quarter")
    assert all(v == Decimal("0") for v in result.grids.values())


def test_compute_vat_return_dna_non_deductible(db_conn):
    """VAT on DNA accounts (6130-6133, 6135) is not added to grid 59."""
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6130", "Frais de restaurant", "expense")
    add_account(db_conn, "6134", "Frais de déplacement", "expense")

    # --- DNA purchase (restaurant 6130): VAT NOT deductible ---
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_dna",
            "ch_dna",
            "purchase_invoice",
            "Restaurant A",
            "R-001",
            "2025-01-10",
            "100.00",
            "21.00",
            "121.00",
            "r001.pdf",
        ),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, ?, ?, ?, ?)",
        ("doc_dna", "0.21", "100.00", "21.00", "82"),
    )
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            10,
            "BE",
            "2025-01-10",
            "2025-01-10",
            "-121.00",
            "Restaurant A",
            "REF_DNA",
            "batch1",
            "550",
        ),
    )
    dna_entry = create_journal_entry(
        db_conn,
        "2025-01-10",
        "ACH",
        "Restaurant",
        [
            JournalEntryLine("6130", Decimal("121.00"), Decimal("0"), "Restaurant A"),
            JournalEntryLine("550", Decimal("0"), Decimal("121.00"), "Restaurant A"),
        ],
        bank_transaction_id=10,
    )
    db_conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, ?, ?, ?)",
        (10, "doc_dna", "121.00", dna_entry),
    )

    # --- Normal purchase (transport 6134): VAT IS deductible ---
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_transport",
            "ch_transport",
            "purchase_invoice",
            "Taxi Co",
            "T-001",
            "2025-01-12",
            "200.00",
            "42.00",
            "242.00",
            "t001.pdf",
        ),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, ?, ?, ?, ?)",
        ("doc_transport", "0.21", "200.00", "42.00", "82"),
    )
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            11,
            "BE",
            "2025-01-12",
            "2025-01-12",
            "-242.00",
            "Taxi Co",
            "REF_TRANSPORT",
            "batch1",
            "550",
        ),
    )
    transport_entry = create_journal_entry(
        db_conn,
        "2025-01-12",
        "ACH",
        "Transport",
        [
            JournalEntryLine("6134", Decimal("242.00"), Decimal("0"), "Taxi Co"),
            JournalEntryLine("550", Decimal("0"), Decimal("242.00"), "Taxi Co"),
        ],
        bank_transaction_id=11,
    )
    db_conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, ?, ?, ?)",
        (11, "doc_transport", "242.00", transport_entry),
    )

    db_conn.commit()

    result = compute_vat_return(db_conn, 2025, 1, "quarter")
    # Both purchases appear in grid 82 (base amounts)
    assert result.grids["82"] == Decimal("300.00")  # 100 + 200
    # Only transport VAT is deductible — restaurant VAT excluded from grid 59
    assert result.grids["59"] == Decimal("42.00")  # only transport's 42, not restaurant's 21
    # Grid 71: 0 + 0 + 0 - 42 = -42
    assert result.grids["71"] == Decimal("-42.00")


def test_compute_vat_return_dna_partial_deductible(db_conn):
    """6140 (gas) has 35% VAT deductibility — only 35% goes to grid 59."""
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6140", "Carburant", "expense")

    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_gas",
            "ch_gas",
            "purchase_invoice",
            "Station",
            "G-001",
            "2025-01-15",
            "100.00",
            "21.00",
            "121.00",
            "g001.pdf",
        ),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, ?, ?, ?, ?)",
        ("doc_gas", "0.21", "100.00", "21.00", "82"),
    )
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (20, "BE", "2025-01-15", "2025-01-15", "-121.00", "Station", "REF_GAS", "batch1", "550"),
    )
    gas_entry = create_journal_entry(
        db_conn,
        "2025-01-15",
        "ACH",
        "Gas",
        [
            JournalEntryLine("6140", Decimal("121.00"), Decimal("0"), "Station"),
            JournalEntryLine("550", Decimal("0"), Decimal("121.00"), "Station"),
        ],
        bank_transaction_id=20,
    )
    db_conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, ?, ?, ?)",
        (20, "doc_gas", "121.00", gas_entry),
    )
    db_conn.commit()

    result = compute_vat_return(db_conn, 2025, 1, "quarter")
    assert result.grids["82"] == Decimal("100.00")
    # 21.00 * 0.35 = 7.35
    assert result.grids["59"] == Decimal("7.35")


# --- FX / proportion scaling to EUR ---


def _add_purchase(
    conn,
    *,
    doc_id,
    bt_id,
    base,
    vat,
    grid,
    allocated,
    tx_amount,
    doc_currency="EUR",
    bank_currency="EUR",
    account_code="6110",
    tx_date="2025-01-15",
    doc_date=None,
):
    """Insert a purchase document + bank tx + journal entry + allocation.

    ``base``/``vat`` are the document VAT line in the document's currency;
    ``allocated`` is the EUR (or bank-currency) value settled; ``tx_amount`` is
    the bank transaction amount (negative for a purchase). ``doc_date`` is the
    document/invoice date (defaults to ``tx_date``); set it apart from
    ``tx_date`` to exercise accrual-basis (document-date) VAT attribution.
    """
    if doc_date is None:
        doc_date = tx_date
    incl = (Decimal(str(base)) + Decimal(str(vat))).quantize(Decimal("0.01"))
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            doc_id,
            f"ch_{doc_id}",
            "purchase_invoice",
            "Foreign Supplier",
            f"F-{doc_id}",
            doc_date,
            str(base),
            str(vat),
            str(incl),
            doc_currency,
            f"{doc_id}.pdf",
        ),
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, ?, ?, ?, ?)",
        (doc_id, "0.21" if Decimal(str(vat)) else "0.00", str(base), str(vat), grid),
    )
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, currency, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            bt_id,
            "BE",
            bank_currency,
            tx_date,
            tx_date,
            str(tx_amount),
            "Foreign Supplier",
            f"REF_{bt_id}",
            "batch1",
            "550",
        ),
    )
    entry = create_journal_entry(
        conn,
        tx_date,
        "ACH",
        "Foreign purchase",
        [
            JournalEntryLine(account_code, abs(Decimal(str(tx_amount))), Decimal("0"), "x"),
            JournalEntryLine("550", Decimal("0"), abs(Decimal(str(tx_amount))), "x"),
        ],
        bank_transaction_id=bt_id,
    )
    conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, ?, ?, ?)",
        (bt_id, doc_id, str(allocated), entry),
    )


def test_compute_vat_return_foreign_currency_scales_to_eur(db_conn):
    """A JPY document (gross in yen) is scaled to the EUR that settled.

    The native-currency base (e.g. 10000 JPY) is not added
    straight into grid 82 as if it were EUR. The allocation's EUR amount is the
    FX anchor: 10000 * (60.00 / 10000) = 60.00.
    """
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Services", "expense")
    _add_purchase(
        db_conn,
        doc_id="jpy1",
        bt_id=300,
        base="10000.00",
        vat="0.00",
        grid="82",
        allocated="60.00",
        tx_amount="-60.00",
        doc_currency="JPY",
        bank_currency="EUR",
    )
    db_conn.commit()

    result = compute_vat_return(db_conn, 2025, 1, "quarter")
    assert result.grids["82"] == Decimal("60.00")
    assert result.grids["59"] == Decimal("0.00")


def test_compute_vat_return_non_eur_bank_converts_at_invoice_rate(db_conn):
    """A USD document settled from a USD bank account is FX-converted to EUR.

    The settlement is in the same foreign currency, so the paid-fraction proportion
    carries no FX. The official rate (USD->EUR) at the invoice date is folded in, so a
    $2000 exempt sale lands in grid 46 as its EUR value, not the native 2000.
    """
    from komptine.fx import set_rate

    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "700", "Ventes", "income")
    set_rate(db_conn, "USD", "EUR", "2025-01-15", Decimal("0.95"), "test")
    _add_purchase(
        db_conn,
        doc_id="usd1",
        bt_id=302,
        base="2000.00",
        vat="0.00",
        grid="46",
        allocated="2000.00",
        tx_amount="2000.00",  # positive => sale
        doc_currency="USD",
        bank_currency="USD",
        account_code="700",
    )
    # _add_purchase posts a purchase_invoice; make it a sale so grid 46 applies.
    db_conn.execute("UPDATE documents SET document_type = 'sale_invoice' WHERE id = 'usd1'")
    db_conn.commit()

    result = compute_vat_return(db_conn, 2025, 1, "quarter")
    # 2000 USD * 0.95 = 1900.00 EUR
    assert result.grids["46"] == Decimal("1900.00")


def test_compute_vat_return_non_eur_bank_no_rate_falls_back_to_native(db_conn, caplog):
    """Without a seeded rate the non-EUR base falls back to native + a warning."""
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "700", "Ventes", "income")
    _add_purchase(
        db_conn,
        doc_id="usd2",
        bt_id=303,
        base="2000.00",
        vat="0.00",
        grid="46",
        allocated="2000.00",
        tx_amount="2000.00",
        doc_currency="USD",
        bank_currency="USD",
        account_code="700",
    )
    db_conn.execute("UPDATE documents SET document_type = 'sale_invoice' WHERE id = 'usd2'")
    db_conn.commit()

    with caplog.at_level("WARNING"):
        result = compute_vat_return(db_conn, 2025, 1, "quarter")
    assert result.grids["46"] == Decimal("2000.00")
    assert any("could not be FX-converted" in r.message for r in caplog.records)


def test_compute_vat_return_partial_allocation_scales(db_conn):
    """A EUR document only half-paid contributes half its base/VAT.

    Fixes the latent double/over-count: grid 82 and 59 reflect the settled
    fraction, not the full document.
    """
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Services", "expense")
    # Doc gross 1210 (base 1000, vat 210); only 605 paid this period.
    _add_purchase(
        db_conn,
        doc_id="part1",
        bt_id=301,
        base="1000.00",
        vat="210.00",
        grid="82",
        allocated="605.00",
        tx_amount="-605.00",
    )
    db_conn.commit()

    result = compute_vat_return(db_conn, 2025, 1, "quarter")
    # 1000 * (605/1210) = 500 ; 210 * (605/1210) = 105
    assert result.grids["82"] == Decimal("500.00")
    assert result.grids["59"] == Decimal("105.00")


def test_compute_vat_return_offset_reduces_base(db_conn):
    """Allocated amount already net of an offset → base scales to the net EUR.

    E.g. a hotel stay with a refund: a 400.00 USD invoice charged 480.00 EUR
    with a 100.00 EUR refund offset leaves 380.00 EUR settled.
    """
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Services", "expense")
    _add_purchase(
        db_conn,
        doc_id="hotel1",
        bt_id=302,
        base="400.00",
        vat="0.00",
        grid="82",
        allocated="380.00",
        tx_amount="-480.00",
        doc_currency="USD",
        bank_currency="EUR",
    )
    db_conn.commit()

    result = compute_vat_return(db_conn, 2025, 1, "quarter")
    assert result.grids["82"] == Decimal("380.00")


def test_compute_vat_return_accrual_uses_document_date(db_conn):
    """Accrual basis: a Dec-2024 invoice paid in Jan-2025 is recognised in
    2024-Q4 (the invoice's quarter), not 2025-Q1 (the payment quarter)."""
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Services", "expense")
    _add_purchase(
        db_conn,
        doc_id="straddle1",
        bt_id=400,
        base="1000.00",
        vat="210.00",
        grid="82",
        allocated="1210.00",
        tx_amount="-1210.00",
        doc_date="2024-12-20",
        tx_date="2025-01-08",
    )
    db_conn.commit()

    # Recognised in the invoice's period (2024-Q4).
    q4_2024 = compute_vat_return(db_conn, 2024, 4, "quarter")
    assert q4_2024.grids["82"] == Decimal("1000.00")
    assert q4_2024.grids["59"] == Decimal("210.00")

    # NOT in the payment period (2025-Q1).
    q1_2025 = compute_vat_return(db_conn, 2025, 1, "quarter")
    assert q1_2025.grids["82"] == Decimal("0.00")
    assert q1_2025.grids["59"] == Decimal("0.00")


def test_vat_grid_detail_accrual_uses_document_date(db_conn):
    """vat_grid_detail attributes the line to the document-date period too."""
    from komptine.vat import vat_grid_detail

    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Services", "expense")
    _add_purchase(
        db_conn,
        doc_id="straddle2",
        bt_id=401,
        base="500.00",
        vat="105.00",
        grid="82",
        allocated="605.00",
        tx_amount="-605.00",
        doc_date="2024-12-31",
        tx_date="2025-01-02",
    )
    db_conn.commit()

    q4 = vat_grid_detail(db_conn, 2024, 4, "82", "quarter")
    assert [i.document_id for i in q4] == ["straddle2"]
    q1 = vat_grid_detail(db_conn, 2025, 1, "82", "quarter")
    assert q1 == []


def test_vat_expansion_adjustments_accrual_uses_document_date(db_conn):
    """The read-time 411 expansion follows the document date as well, so the
    411 balance for a period reflects invoice-dated (not payment-dated) VAT."""
    from komptine.journal import vat_expansion_adjustments

    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "411", "TVA à récupérer", "asset")
    add_account(db_conn, "6110", "Services", "expense")
    # 2024 is a year of the books: an invoice dated before them is counted with its payment.
    create_journal_entry(
        db_conn,
        "2024-01-02",
        "OD",
        "2024",
        [
            JournalEntryLine("6110", Decimal("1"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("1")),
        ],
    )
    _add_purchase(
        db_conn,
        doc_id="straddle3",
        bt_id=402,
        base="1000.00",
        vat="210.00",
        grid="82",
        allocated="1210.00",
        tx_amount="-1210.00",
        doc_date="2024-12-15",
        tx_date="2025-01-20",
    )
    db_conn.commit()

    # Invoice period: VAT moved out of 6110 into 411.
    adj_2024, d411_2024, _, _, _ = vat_expansion_adjustments(
        db_conn, from_date="2024-10-01", to_date="2024-12-31"
    )
    assert d411_2024 == Decimal("210.00")
    assert adj_2024["6110"] == (Decimal("210.00"), Decimal("0"))

    # Payment period: no VAT expansion (the gross line is here, but the VAT
    # slice is recognised in the invoice period).
    _, d411_2025, c411_2025, _, _ = vat_expansion_adjustments(
        db_conn, from_date="2025-01-01", to_date="2025-03-31"
    )
    assert d411_2025 == Decimal("0")
    assert c411_2025 == Decimal("0")


def test_fx_eur_proportion_warns_on_non_eur_bank(caplog):
    """Safeguard: a non-EUR bank account cannot be FX-converted via the ratio.

    The proportion is a pure fraction (no FX), so komptine warns loudly and proceeds
    best-effort. EUR / None bank currency must NOT warn.
    """
    import logging

    from komptine.vat import _fx_eur_proportion

    # Non-EUR bank → warns, and factor is the pure fraction (1.0 here).
    with caplog.at_level(logging.WARNING, logger="komptine.vat"):
        prop = _fx_eur_proportion("2000.00", "2000.00", "USD", context="doc=x")
    assert prop == Decimal("1")
    assert any("non-EUR" in r.message for r in caplog.records)

    # EUR and None must be silent.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="komptine.vat"):
        _fx_eur_proportion("27.14", "21530.00", "EUR")
        _fx_eur_proportion("27.14", "21530.00", None)
    assert not caplog.records


# --- import_submission ---


def _write_submission_json(data: dict) -> Path:
    with NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(data, f)
    return Path(f.name)


def test_import_submission(vat_db):
    data = {
        "year": 2025,
        "period": 1,
        "period_type": "quarter",
        "submission_date": "2025-04-20",
        "grids": {"03": "5000.00", "54": "1050.00", "59": "210.00", "82": "1000.00"},
        "amount_due": "840.00",
        "reference": "INTERVAT-001",
    }
    json_path = _write_submission_json(data)
    sub_id = import_submission(vat_db, json_path)
    assert sub_id is not None


def test_import_submission_duplicate_raises(vat_db):
    data = {
        "year": 2025,
        "period": 1,
        "period_type": "quarter",
        "submission_date": "2025-04-20",
        "grids": {"03": "5000.00"},
    }
    json_path = _write_submission_json(data)
    import_submission(vat_db, json_path)

    json_path2 = _write_submission_json(data)
    with pytest.raises(ValidationError, match="already exists"):
        import_submission(vat_db, json_path2)


_FILED_RETURN = {
    "year": 2025,
    "period": 1,
    "period_type": "quarter",
    "submission_date": "2025-04-20",
    "grids": {"71": "840.00"},
    "reference": "INTERVAT-002",
}


@pytest.mark.parametrize("marker", ["", "{}"])
def test_import_submission_takes_the_not_filed_markers_place(vat_db, marker):
    """A quarter holding only the not-filed marker accepts its filed return, as
    a quarter with no row does: the return replaces the marker row."""
    marker_id = vat_db.execute(
        "INSERT INTO vat_submissions "
        "(period_type, year, period, submission_date, grid_data, notes) "
        "VALUES ('quarter', 2025, 1, '', ?, 'no filing found')",
        (marker,),
    ).lastrowid

    assert import_submission(vat_db, _write_submission_json(_FILED_RETURN)) == marker_id
    rows = vat_db.execute(
        "SELECT id, submission_date, grid_data, reference, notes FROM vat_submissions "
        "WHERE year = 2025 AND period = 1"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["id"] == marker_id
    assert rows[0]["submission_date"] == "2025-04-20"
    assert json.loads(rows[0]["grid_data"]) == {"71": "840.00"}
    assert (rows[0]["reference"], rows[0]["notes"]) == ("INTERVAT-002", None)
    assert reconcile(vat_db, 2025, 1, "quarter").filed["71"] == Decimal("840.00")


def test_import_submission_refuses_a_quarter_filed_as_a_nil_return(vat_db):
    """A dated row without grids is a filed nil return, not the marker: a
    second return for its quarter is refused like any other duplicate."""
    vat_db.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2025, 1, '2025-04-18', '{}')"
    )
    with pytest.raises(ValidationError, match="already exists"):
        import_submission(vat_db, _write_submission_json(_FILED_RETURN))


@pytest.mark.parametrize("marker_row", [False, True], ids=["no-row", "marker"])
def test_import_submission_needs_the_date_of_a_return_with_grids(vat_db, marker_row):
    """A return with grids is recorded with its accusé date, over the marker as
    on a quarter with no row: undated, the time-bar would count it as filed in
    time. A marker (no date, no grids) can still be recorded."""
    if marker_row:
        vat_db.execute(
            "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
            "VALUES ('quarter', 2025, 1, '', '{}')"
        )
    undated = {**_FILED_RETURN, "submission_date": ""}
    with pytest.raises(ValidationError, match="submission_date"):
        import_submission(vat_db, _write_submission_json(undated))

    import_submission(vat_db, _write_submission_json({**undated, "grids": {}}))
    rows = vat_db.execute(
        "SELECT submission_date, grid_data FROM vat_submissions WHERE year = 2025 AND period = 1"
    ).fetchall()
    assert [(r["submission_date"], r["grid_data"]) for r in rows] == [("", "{}")]


def test_import_submission_missing_field(vat_db):
    data = {"year": 2025, "period": 1}  # Missing required fields
    json_path = _write_submission_json(data)
    with pytest.raises(ValidationError, match="Missing"):
        import_submission(vat_db, json_path)


# --- reconcile ---


def test_reconcile_exact_match(vat_db):
    """Filed matches computed exactly."""
    data = {
        "year": 2025,
        "period": 1,
        "period_type": "quarter",
        "submission_date": "2025-04-20",
        "grids": {
            "03": "5000.00",
            "54": "1050.00",
            "59": "210.00",
            "82": "1000.00",
            "71": "840.00",
        },
    }
    json_path = _write_submission_json(data)
    import_submission(vat_db, json_path)

    result = reconcile(vat_db, 2025, 1, "quarter")
    assert not result.has_significant_deltas


def test_reconcile_with_deltas(vat_db):
    """Filed has different values — should flag deltas."""
    data = {
        "year": 2025,
        "period": 1,
        "period_type": "quarter",
        "submission_date": "2025-04-20",
        "grids": {
            "03": "4900.00",  # Off by 100
            "54": "1029.00",  # Off by 21
            "59": "200.00",  # Off by 10
            "82": "950.00",  # Off by 50
        },
    }
    json_path = _write_submission_json(data)
    import_submission(vat_db, json_path)

    result = reconcile(vat_db, 2025, 1, "quarter")
    assert result.has_significant_deltas
    assert result.deltas["03"] == Decimal("100.00")
    assert result.deltas["82"] == Decimal("50.00")


def test_reconcile_no_submission_raises(vat_db):
    with pytest.raises(KomptineError, match="No filed submission"):
        reconcile(vat_db, 2025, 1, "quarter")


@pytest.mark.parametrize("marker", ["", "{}"])
def test_reconcile_not_filed_marker_raises(vat_db, marker):
    """An empty grid_data row is the explicitly-not-filed marker
    (submission_is_filed): there is no filed return to reconcile against,
    not an all-zero one."""
    vat_db.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2025, 1, '', ?)",
        (marker,),
    )
    with pytest.raises(KomptineError, match="No filed submission"):
        reconcile(vat_db, 2025, 1, "quarter")


def test_reconcile_a_dated_nil_return(vat_db):
    """A dated row without grids is a filed nil return, not the not-filed
    marker: the CSV import stores an all-zero return that way, and it
    reconciles against its zeros."""
    csv_path = _write_submissions_csv(["Alpha NV;1er trimestre 2025" + ";" * 21])
    import_submissions_csv(vat_db, csv_path, company_filter="Alpha NV")
    stored = vat_db.execute(
        "SELECT submission_date, grid_data FROM vat_submissions WHERE year = 2025 AND period = 1"
    ).fetchone()
    assert (stored["submission_date"], stored["grid_data"]) == ("2025-03-31", "{}")

    result = reconcile(vat_db, 2025, 1, "quarter")
    assert set(result.filed.values()) == {Decimal("0")}
    assert result.deltas["71"] == result.computed["71"] != Decimal("0")


# --- Issue #8: submissions CSV + reconciliation summary ---


def test_parse_fr_period():
    assert _parse_fr_period("4ème trimestre 2020") == (2020, 4)
    assert _parse_fr_period("1er trimestre 2021") == (2021, 1)
    assert _parse_fr_period("2ème trimestre 2021") == (2021, 2)


def test_parse_fr_period_invalid():
    with pytest.raises(ValidationError, match="Unrecognised"):
        _parse_fr_period("foo")


def test_parse_be_decimal():
    assert _parse_be_decimal("12.345,67") == Decimal("12345.67")
    assert _parse_be_decimal("1.000,00") == Decimal("1000.00")
    assert _parse_be_decimal("12,34") == Decimal("12.34")
    assert _parse_be_decimal("") == Decimal("0")
    assert _parse_be_decimal(None) == Decimal("0")


def _write_submissions_csv(rows: list[str]) -> Path:
    header = (
        "\ufeffSociété;Période;Grille 0;Grille 3;Grille 44;Grille 47;Grille 49;"
        "Grille 54;Grille 55;Grille 56;Grille 57;Grille 59;Grille 62;Grille 63;"
        "Grille 71;Grille 72;Grille 82;Grille 83;Grille 84;Grille 85;Grille 86;"
        "Grille 87;Grille 88"
    )
    with NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8") as f:
        f.write(header + "\r\n")
        for r in rows:
            f.write(r + "\r\n")
        return Path(f.name)


def test_import_submissions_csv_basic(vat_db):
    csv_path = _write_submissions_csv(
        [
            "Alpha;4ème trimestre 2020;;4.000,00;;;;840,00;;30,00;;;;;870,00;;20.000,00;;;;;500,00;",  # noqa: E501
            "Alpha;1er trimestre 2021;;;;;;;;12,00;;;;;12,00;;15.000,00;20.000,00;;;;;200,00;",
            "Beta;4ème trimestre 2020;;;;150.000,00;;;84,00;;;1.200,00;;;;1.116,00;6.000,00;;;;;;400,00",  # noqa: E501
        ]
    )
    result = import_submissions_csv(vat_db, csv_path, company_filter="Alpha")
    assert result.inserted == 2
    assert result.skipped == 1  # Beta filtered out
    assert result.updated == 0

    row = vat_db.execute(
        "SELECT grid_data FROM vat_submissions WHERE year = 2020 AND period = 4"
    ).fetchone()
    grids = json.loads(row["grid_data"])
    assert Decimal(grids["71"]) == Decimal("870.00")
    assert Decimal(grids["03"]) == Decimal("4000.00")


def test_import_submissions_csv_keeps_an_entered_zero(vat_db):
    """A grid entered as 0,00 is a recorded zero; a blank cell stays absent."""
    csv_path = _write_submissions_csv(["Alpha;1er trimestre 2021;;;;;;;;;;0,00;;;100,00;;;;;;;;"])
    import_submissions_csv(vat_db, csv_path, company_filter="Alpha")
    row = vat_db.execute(
        "SELECT grid_data FROM vat_submissions WHERE year = 2021 AND period = 1"
    ).fetchone()
    assert json.loads(row["grid_data"]) == {"59": "0.00", "71": "100.00"}


def test_import_submissions_csv_updates_existing(vat_db):
    csv_path = _write_submissions_csv(["Alpha;1er trimestre 2021;;;;;;;;;;;;;100,00;;;;;;;;"])
    import_submissions_csv(vat_db, csv_path, company_filter="Alpha")

    csv_path2 = _write_submissions_csv(["Alpha;1er trimestre 2021;;;;;;;;;;;;;200,00;;;;;;;;"])
    result = import_submissions_csv(vat_db, csv_path2, company_filter="Alpha")
    assert result.updated == 1
    assert result.inserted == 0

    row = vat_db.execute(
        "SELECT grid_data FROM vat_submissions WHERE year = 2021 AND period = 1"
    ).fetchone()
    grids = json.loads(row["grid_data"])
    assert Decimal(grids["71"]) == Decimal("200.00")


def test_update_submission_merges_grids(vat_db):
    csv_path = _write_submissions_csv(["Alpha;1er trimestre 2021;;;;;;;;;;;;;100,00;;;;;;;;"])
    import_submissions_csv(vat_db, csv_path, company_filter="Alpha")

    update_submission(vat_db, 2021, 1, grids={"54": "42.00"}, notes="manual fix")

    row = vat_db.execute(
        "SELECT grid_data, notes FROM vat_submissions WHERE year = 2021 AND period = 1"
    ).fetchone()
    grids = json.loads(row["grid_data"])
    assert Decimal(grids["71"]) == Decimal("100.00")  # preserved
    assert Decimal(grids["54"]) == Decimal("42.00")
    assert row["notes"] == "manual fix"


def test_grid_keys_always_zero_padded_csv(vat_db):
    """CSV headers like 'Grille 3' must be stored as '03', not '3'."""
    csv_path = _write_submissions_csv(
        ["Alpha;4ème trimestre 2020;;4.000,00;;;;840,00;;30,00;;;;;870,00;;20.000,00;;;;;500,00;"]
    )
    import_submissions_csv(vat_db, csv_path, company_filter="Alpha")
    row = vat_db.execute(
        "SELECT grid_data FROM vat_submissions WHERE year = 2020 AND period = 4"
    ).fetchone()
    grids = json.loads(row["grid_data"])
    assert all(len(k) >= 2 for k in grids), f"Unpadded grid keys: {sorted(grids.keys())}"
    assert "03" in grids
    assert "3" not in grids


def test_grid_keys_always_zero_padded_json(vat_db):
    """JSON import with unpadded keys like '3' must normalize to '03'."""
    data = {
        "year": 2025,
        "period": 2,
        "period_type": "quarter",
        "submission_date": "2025-07-20",
        "grids": {"3": "10000.00", "54": "2100.00"},
    }
    json_path = _write_submission_json(data)
    import_submission(vat_db, json_path)
    row = vat_db.execute(
        "SELECT grid_data FROM vat_submissions WHERE year = 2025 AND period = 2"
    ).fetchone()
    grids = json.loads(row["grid_data"])
    assert all(len(k) >= 2 for k in grids), f"Unpadded grid keys: {sorted(grids.keys())}"
    assert "03" in grids
    assert "3" not in grids


def test_update_submission_not_found_raises(vat_db):
    with pytest.raises(KomptineError, match="No submission"):
        update_submission(vat_db, 2099, 1, grids={"71": "1"})


@pytest.mark.parametrize("marker", ["", "{}"])
def test_update_submission_on_the_not_filed_marker(vat_db, marker):
    """The not-filed marker row holds no grids: a notes edit leaves it not
    filed, and recording the return's grids makes it a filed return."""
    vat_db.execute(
        "INSERT INTO vat_submissions "
        "(period_type, year, period, submission_date, grid_data, notes) "
        "VALUES ('quarter', 2023, 1, '', ?, 'no filing found')",
        (marker,),
    )

    def stored():
        return vat_db.execute(
            "SELECT submission_date, grid_data, notes FROM vat_submissions "
            "WHERE year = 2023 AND period = 1"
        ).fetchone()

    def filed():
        row = stored()
        return submission_is_filed(row["grid_data"], submission_date=row["submission_date"])

    update_submission(vat_db, 2023, 1, notes="still no filing found")
    assert stored()["notes"] == "still no filing found"
    assert not filed()

    update_submission(vat_db, 2023, 1, grids={"71": "100.00"}, submission_date="2026-10-20")
    assert json.loads(stored()["grid_data"]) == {"71": "100.00"}
    assert filed()


@pytest.mark.parametrize("unreadable", ["  ", "null", "[]", "{not json"])
def test_update_submission_reads_the_stored_grids_through_the_shared_parser(vat_db, unreadable):
    """grid_data is read as every reader reads it (parse_submission_grids):
    whitespace, null, a list or malformed JSON holds no grids, so the edit
    neither crashes nor keeps the unreadable value."""
    vat_db.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2023, 2, '', ?)",
        (unreadable,),
    )
    update_submission(vat_db, 2023, 2, grids={"59": "12.00"}, submission_date="2023-07-20")
    row = vat_db.execute(
        "SELECT submission_date, grid_data FROM vat_submissions WHERE year = 2023 AND period = 2"
    ).fetchone()
    assert (row["submission_date"], json.loads(row["grid_data"])) == (
        "2023-07-20",
        {"59": "12.00"},
    )


def test_update_submission_files_a_not_filed_quarter_only_with_its_date(vat_db):
    """A not-filed quarter becomes filed only with its accusé date. The
    time-bar counts an undated filed row as filed in time, so a late return
    recorded without its date would read as a deduction exercised in time
    (state A) instead of out of time (state B)."""
    import datetime

    vat_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES ('doc_late_2021', 'ch_late_2021', 'purchase_invoice', 'Beta BV', "
        "'B-2021-7', '2021-02-10', '476.19', '100.00', '576.19', 'b2021.pdf')"
    )
    vat_db.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('doc_late_2021', '0.21', '476.19', '100.00', '82')"
    )
    # The accountants' journal deducted it into 2021-Q1, a quarter never filed.
    vat_db.execute(
        "INSERT INTO accountant_journal_bookings (source, year, quarter, period, "
        "booking_no, document_number, deducted_vat, matched_document_id, match_method) "
        "VALUES ('accountant_journal', 2021, 1, '2021-Q1', 'bk-7', 'B-2021-7', '100.00', "
        "'doc_late_2021', 'document_number')"
    )
    vat_db.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2021, 1, '', '{}')"
    )

    def state():
        report = vat_timebar_states(vat_db, today=datetime.date(2026, 10, 27))
        return next(d.state for d in report.documents if d.document_id == "doc_late_2021")

    assert state() == "D"  # deducted, never filed, window closed on 2024-12-31

    with pytest.raises(ValidationError, match="submission_date"):
        update_submission(vat_db, 2021, 1, grids={"59": "100.00"})
    assert state() == "D"

    update_submission(vat_db, 2021, 1, grids={"59": "100.00"}, submission_date="2026-10-20")
    assert state() == "B"  # filed, but after the deadline


def test_reconciliation_summary_cumulative(vat_db):
    csv_path = _write_submissions_csv(
        [
            "Alpha;1er trimestre 2021;;;;;;;;;;;;;100,00;;;;;;;;",
            "Alpha;2ème trimestre 2021;;;;;;;;;;;;;200,00;;;;;;;;",
            "Alpha;3ème trimestre 2021;;;;;;;;;;;;;50,00;;;;;;;;",
        ]
    )
    import_submissions_csv(vat_db, csv_path, company_filter="Alpha")

    rows = reconciliation_summary(vat_db)
    by_q = {(r.year, r.period): r for r in rows}
    assert by_q[(2021, 1)].submitted_net == Decimal("100")
    assert by_q[(2021, 1)].cumulative_submitted == Decimal("100")
    assert by_q[(2021, 2)].cumulative_submitted == Decimal("300")
    assert by_q[(2021, 3)].cumulative_submitted == Decimal("350")
    # Quarters without submissions still appear
    assert (2021, 4) in by_q
    assert by_q[(2021, 4)].submitted_net is None


def test_reconciliation_summary_with_refund_grid_72(vat_db):
    csv_path = _write_submissions_csv(
        [
            "Alpha;1er trimestre 2021;;;;;;;;;;;;;;150,00;;;;;;;",
        ]
    )
    import_submissions_csv(vat_db, csv_path, company_filter="Alpha")
    rows = reconciliation_summary(vat_db)
    by_q = {(r.year, r.period): r for r in rows}
    assert by_q[(2021, 1)].submitted_net == Decimal("-150")


def test_reconciliation_summary_reports_a_dated_nil_return_as_filed(vat_db):
    """An all-zero return is stored dated with no grids: it was filed, so it
    reports its zeros, while the undated not-filed marker reports nothing."""
    csv_path = _write_submissions_csv(["Alpha NV;1er trimestre 2021" + ";" * 21])
    import_submissions_csv(vat_db, csv_path, company_filter="Alpha NV")
    vat_db.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2021, 2, '', '{}')"
    )
    rows = reconciliation_summary(vat_db, year_from=2021, year_to=2021)
    by_q = {(r.year, r.period): r for r in rows}
    assert by_q[(2021, 1)].submitted_net == Decimal("0")
    assert by_q[(2021, 1)].submitted_recover == Decimal("0")
    assert by_q[(2021, 2)].submitted_net is None


def test_reconciliation_summary_computed_matches_grid_engine(vat_db):
    """The computed side must equal the grid-faithful compute_vat_return.

    reconciliation_summary must not sum input and output VAT by bank-transaction sign
    on the document header vat_amount, which would diverge from the INTERVAT grids (no
    deductibility cap, no reverse-charge self-assessment, no wage-redistribution VAT).
    It mirrors grid 54 (output), grid 59 (input) and grid 71 − 72 (net) exactly.
    """
    rows = reconciliation_summary(vat_db)
    by_q = {(r.year, r.period): r for r in rows}

    for (y, q), r in by_q.items():
        grids = compute_vat_return(vat_db, y, q, "quarter").grids
        # compute_vat_return stores the net as a signed grid 71 (grid 72 only
        # appears on filed submissions), so net = 71 − 72 = grid 71 here.
        assert r.computed_pay == grids["54"], f"{y}-Q{q} output"
        assert r.computed_recover == grids["59"], f"{y}-Q{q} input"
        assert r.computed_net == grids["71"] - grids.get("72", Decimal("0")), f"{y}-Q{q} net"

    # The fixture books a Q1-2025 purchase (grid 59 = 210) and sale
    # (grid 54 = 1050) → net grid 71 = 840, recognised on the invoice date.
    q1 = by_q[(2025, 1)]
    assert q1.computed_pay == Decimal("1050.00")
    assert q1.computed_recover == Decimal("210.00")
    assert q1.computed_net == Decimal("840.00")


# --- vat_date_discrepancies ---


def _insert_allocated_doc(
    conn, doc_id, doc_date, tx_date, vat, supplier="TestCo", doc_number="INV-1"
):
    """Insert a document with an allocated bank transaction for discrepancy tests."""
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, 'purchase_invoice', ?, ?, ?, '100', ?, '121', 'f.pdf')",
        (doc_id, f"ch_{doc_id}", supplier, doc_number, doc_date, str(vat)),
    )
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES (?, ?, ?, '-121', ?, ?, 'b')",
        ("BE", tx_date, tx_date, supplier, f"bref_{doc_id}"),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '121')",
        (tx_id, doc_id),
    )


def test_vat_date_discrepancies_finds_mismatches(vat_db):
    from komptine.vat import vat_date_discrepancies

    # Same quarter — no discrepancy
    _insert_allocated_doc(vat_db, "ok1", "2021-01-15", "2021-02-01", Decimal("21"))
    # Doc in Q4 2020, bank tx in Q1 2021 — discrepancy
    _insert_allocated_doc(
        vat_db, "disc1", "2020-12-20", "2021-01-05", Decimal("42"), supplier="LatePayCo"
    )
    vat_db.commit()

    result = vat_date_discrepancies(vat_db, 2021, 1)
    assert len(result) == 1
    assert result[0].document_id == "disc1"
    assert result[0].doc_quarter == "2020-Q4"
    assert result[0].tx_quarter == "2021-Q1"
    assert result[0].vat_amount == Decimal("42")


def test_vat_date_discrepancies_empty_when_dates_match(vat_db):
    from komptine.vat import vat_date_discrepancies

    _insert_allocated_doc(vat_db, "ok1", "2021-01-15", "2021-02-01", Decimal("21"))
    _insert_allocated_doc(vat_db, "ok2", "2021-03-20", "2021-03-25", Decimal("42"))
    vat_db.commit()

    result = vat_date_discrepancies(vat_db, 2021, 1)
    assert len(result) == 0


def test_vat_detail_no_abs_on_credit_notes(vat_db):
    """Credit note VAT is not abs()'d — uses raw stored value."""
    from komptine.vat import vat_detail

    # Purchase invoice allocated to negative bank tx
    vat_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES ('p1', 'ch_p1', 'purchase_invoice', 'X', 'N', '2021-01-10', "
        "'100', '21', '121', 'f.pdf')"
    )
    vat_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES ('BE', '2021-01-10', '2021-01-10', "
        "'-121', 'X', 'bref_p1', 'b')"
    )
    tx1 = vat_db.execute("SELECT last_insert_rowid()").fetchone()[0]
    vat_db.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'p1', '121')",
        (tx1,),
    )

    # Credit note refund allocated to positive bank tx
    vat_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES ('cn1', 'ch_cn1', 'credit_note_purchase_reversal', 'X', 'CN', '2021-02-01', "
        "'50', '10.50', '60.50', 'f.pdf')"
    )
    vat_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES ('BE', '2021-02-01', '2021-02-01', "
        "'60.50', 'X', 'bref_cn1', 'b')"
    )
    tx2 = vat_db.execute("SELECT last_insert_rowid()").fetchone()[0]
    vat_db.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'cn1', '60.50')",
        (tx2,),
    )
    vat_db.commit()

    lines = vat_detail(vat_db, 2021, 1)
    input_lines = [line for line in lines if line.direction == "input"]
    output_lines = [line for line in lines if line.direction == "output"]

    # Purchase → input (negative bank tx)
    assert len(input_lines) == 1
    assert input_lines[0].vat_amount == Decimal("21")

    # Credit note refund → output (positive bank tx), VAT not abs()'d
    assert len(output_lines) == 1
    assert output_lines[0].vat_amount == Decimal("10.50")


# --- Settlement status derivation ---


# --- compute_vat_accrual_comparison ---


def test_accrual_comparison_same_quarter(vat_db):
    """When all documents have same entry_date and document_date quarter, delta is zero."""
    from komptine.vat import compute_vat_accrual_comparison

    result = compute_vat_accrual_comparison(vat_db)
    # Both docs are in Q1 (entry_date and document_date both in Jan/Feb 2025)
    assert result.delta == Decimal("0")
    assert result.cash_total == result.accrual_total
    assert result.mismatched_count == 0
    assert len(result.quarters) == 1
    assert result.quarters[0].quarter == "2025-Q1"


def test_accrual_comparison_cross_quarter(vat_db):
    """Document dated in Q4 but paid in Q1 shifts VAT between quarters."""
    from komptine.vat import compute_vat_accrual_comparison

    # Move doc_purchase_1's document_date to Q4 2024 (invoice in Dec, paid in Jan)
    vat_db.execute("UPDATE documents SET document_date = '2024-12-15' WHERE id = 'doc_purchase_1'")
    vat_db.commit()

    result = compute_vat_accrual_comparison(vat_db)
    # Cash: purchase in 2025-Q1, sale in 2025-Q1
    # Accrual: purchase in 2024-Q4, sale in 2025-Q1
    assert result.mismatched_count > 0

    q_map = {q.quarter: q for q in result.quarters}
    # Cash has the purchase in Q1; accrual has it in Q4 2024
    assert "2024-Q4" in q_map
    assert "2025-Q1" in q_map

    # Q4 2024: accrual has the purchase VAT, cash has nothing
    q4 = q_map["2024-Q4"]
    assert q4.cash_71 == Decimal("0")
    assert q4.accrual_71 != Decimal("0")

    # All-time totals must still match (same documents, just shifted)
    assert result.delta == Decimal("0")
    assert result.cash_total == result.accrual_total


# --- Grid / document type compatibility ---


@pytest.mark.parametrize(
    "doc_type,grid",
    [
        ("purchase_invoice", "81"),
        ("purchase_invoice", "82"),
        ("purchase_invoice", "83"),
        ("purchase_invoice", "86"),
        ("purchase_invoice", "87"),
        ("purchase_invoice", "88"),
        ("purchase_invoice", "TAX"),
        ("purchase_invoice", "OTHER"),
        ("purchase_invoice", "WRITEOFF"),
        ("credit_note_purchase_reversal", "81"),
        ("sale_invoice", "01"),
        ("sale_invoice", "02"),
        ("sale_invoice", "03"),
        ("sale_invoice", "45"),
        ("sale_invoice", "46"),
        ("sale_invoice", "47"),
        ("sale_invoice", "TAX"),
        ("credit_note_sale_reversal", "03"),
        ("tax_govt", "TAX"),
        ("tax_govt", "OTHER"),
        ("receipt", "81"),
        ("other", "03"),
    ],
)
def test_grid_compatible_with_doc_type(doc_type, grid):
    from komptine.vat import check_grid_document_type_compatibility

    assert check_grid_document_type_compatibility(doc_type, grid) is None


@pytest.mark.parametrize(
    "doc_type,grid",
    [
        ("purchase_invoice", "01"),
        ("purchase_invoice", "02"),
        ("purchase_invoice", "03"),
        ("purchase_invoice", "45"),
        ("purchase_invoice", "46"),
        ("purchase_invoice", "47"),
        ("credit_note_purchase_reversal", "45"),
        ("credit_note_purchase_reversal", "03"),
        ("sale_invoice", "81"),
        ("sale_invoice", "82"),
        ("sale_invoice", "83"),
        ("sale_invoice", "86"),
        ("sale_invoice", "87"),
        ("sale_invoice", "88"),
        ("credit_note_sale_reversal", "81"),
        ("tax_govt", "81"),
        ("tax_govt", "01"),
    ],
)
def test_grid_incompatible_with_doc_type(doc_type, grid):
    from komptine.vat import check_grid_document_type_compatibility

    result = check_grid_document_type_compatibility(doc_type, grid)
    assert result is not None
    assert "not compatible" in result


# ---------------------------------------------------------------------------
# Per-account VAT-deductibility override
# ---------------------------------------------------------------------------


def _seed_purchase_on_account(
    conn,
    *,
    doc_id: str,
    expense_account: str,
    base: str,
    vat: str,
    grid: str,
    date: str = "2025-01-15",
    bt_id: int = 100,
):
    """Seed a fully-allocated purchase invoice booked on ``expense_account``."""
    incl = str(Decimal(base) + Decimal(vat))
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, 'purchase_invoice', 'Supplier', ?, ?, ?, ?, ?, ?)",
        (doc_id, doc_id, f"N-{doc_id}", date, base, vat, incl, f"{doc_id}.pdf"),
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, '0.21', ?, ?, ?)",
        (doc_id, base, vat, grid),
    )
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES (?, 'BE', ?, ?, ?, 'Supplier', ?, 'batch1', '550')",
        (bt_id, date, date, f"-{incl}", f"REF-{doc_id}"),
    )
    entry_id = create_journal_entry(
        conn,
        date,
        "ACH",
        f"Purchase {doc_id}",
        [
            JournalEntryLine(expense_account, Decimal(incl), Decimal("0"), "Supplier"),
            JournalEntryLine("550", Decimal("0"), Decimal(incl), "Supplier"),
        ],
        bank_transaction_id=bt_id,
    )
    conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, ?, ?, ?)",
        (bt_id, doc_id, incl, entry_id),
    )
    return entry_id


def test_resolve_vat_deductibility_rules():
    from komptine.vat import resolve_vat_deductibility

    # None → 1
    assert resolve_vat_deductibility(None) == Decimal("1")
    assert resolve_vat_deductibility(None, {"613190": Decimal("0.5")}) == Decimal("1")
    # Uncapped account → 1
    assert resolve_vat_deductibility("700000") == Decimal("1")
    # Prefix default without override (6131 events cap swallows the service acct)
    assert resolve_vat_deductibility("613190") == Decimal("0")
    assert resolve_vat_deductibility("613190", {}) == Decimal("0")
    # Override beats prefix
    assert resolve_vat_deductibility("613190", {"613190": Decimal("1")}) == Decimal("1")
    # Override on an *uncapped* account is still returned by the resolver
    # (the CLI guards *setting*, not the resolver itself).
    assert resolve_vat_deductibility("700000", {"700000": Decimal("0.5")}) == Decimal("0.5")


def test_is_vat_capped():
    from komptine.vat import is_vat_capped

    assert is_vat_capped("613190") is True  # under 6131 (events)
    assert is_vat_capped("241000") is True  # under 241 (car)
    assert is_vat_capped("700000") is False  # sales — uncapped
    assert is_vat_capped("613400") is False  # 6134 transport — not in cap table


def test_load_vat_deductibility_overrides(db_conn):
    from komptine.vat import load_vat_deductibility_overrides

    assert load_vat_deductibility_overrides(db_conn) == {}
    db_conn.execute(
        "INSERT INTO account_vat_deductibility (account_code, rate) VALUES ('613190', '1.0')"
    )
    db_conn.commit()
    assert load_vat_deductibility_overrides(db_conn) == {"613190": Decimal("1.0")}


def test_compute_vat_return_service_override(db_conn):
    """A 613190 (fees) purchase is swallowed by the 6131 events cap (grid 59
    == 0) until an override restores full deductibility; a 6130 restaurant
    purchase stays 0% either way (behaviour-preserving)."""
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "613190", "Honoraires", "expense")
    add_account(db_conn, "6130", "Restaurant", "expense")

    _seed_purchase_on_account(
        db_conn,
        doc_id="fees",
        expense_account="613190",
        base="1000.00",
        vat="210.00",
        grid="82",
        bt_id=100,
    )
    _seed_purchase_on_account(
        db_conn,
        doc_id="resto",
        expense_account="6130",
        base="100.00",
        vat="21.00",
        grid="82",
        bt_id=101,
    )
    db_conn.commit()

    # No override: the 6131 prefix cap (0%) strands the fees VAT.
    r = compute_vat_return(db_conn, 2025, 1, "quarter")
    assert r.grids["82"] == Decimal("1100.00")  # both bases present
    assert r.grids["59"] == Decimal("0.00")  # neither VAT deductible

    # Override 613190 → 100%: the fees VAT is reclaimable; restaurant unchanged.
    db_conn.execute(
        "INSERT INTO account_vat_deductibility (account_code, rate) VALUES ('613190', '1.0')"
    )
    db_conn.commit()
    r2 = compute_vat_return(db_conn, 2025, 1, "quarter")
    assert r2.grids["82"] == Decimal("1100.00")
    assert r2.grids["59"] == Decimal("210.00")  # only the fees VAT, restaurant still 0


def test_vat_expansion_adjustments_service_override(db_conn):
    """The P&L net-of-VAT (411 expansion) reflects the 613190 override."""
    from komptine.journal import vat_expansion_adjustments

    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "411", "TVA à récupérer", "asset")
    add_account(db_conn, "613190", "Honoraires", "expense")

    _seed_purchase_on_account(
        db_conn,
        doc_id="fees",
        expense_account="613190",
        base="1000.00",
        vat="210.00",
        grid="82",
        bt_id=100,
    )
    db_conn.commit()

    # No override: 6131 cap = 0% → no VAT split out of the expense.
    _, d411, _, pnl_d411, _ = vat_expansion_adjustments(
        db_conn, from_date="2025-01-01", to_date="2025-03-31"
    )
    assert d411 == Decimal("0")
    assert pnl_d411 == Decimal("0")

    # Override → 100%: the €210 VAT moves out of 613190 into 411.
    db_conn.execute(
        "INSERT INTO account_vat_deductibility (account_code, rate) VALUES ('613190', '1.0')"
    )
    db_conn.commit()
    adj, d411b, _, pnl_d411b, _ = vat_expansion_adjustments(
        db_conn, from_date="2025-01-01", to_date="2025-03-31"
    )
    assert d411b == Decimal("210.00")
    assert pnl_d411b == Decimal("210.00")
    assert adj["613190"][0] == Decimal("210.00")


def test_cli_set_vat_deductibility_rejects_sales(monkeypatch, db_conn):
    """A sales account cannot take an input VAT decision."""
    from click.testing import CliRunner

    from komptine.cli import main

    add_account(db_conn, "700000", "Sales", "income")
    monkeypatch.setattr("komptine.cli._get_conn", lambda ctx: db_conn)
    result = CliRunner().invoke(
        main,
        [
            "accounts",
            "set-vat-deductibility",
            "700000",
            "1.0",
            "--effective-from",
            "2026-01-01",
            "--basis",
            "Business use",
            "--username",
            "agent",
        ],
    )
    assert result.exit_code != 0
    assert "purchase" in result.output


# --- Reverse-charge box mapping ---


def _add_reverse_charge_purchase(db, doc_id, grid, base, account, tx_id, date="2025-01-20"):
    """Insert a reverse-charge purchase doc (vat_rate=0, vat_amount=0) booked
    to ``account`` with a matching bank tx + allocation."""
    db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            doc_id,
            f"ch_{doc_id}",
            "purchase_invoice",
            "RC Supplier",
            f"RC-{doc_id}",
            date,
            base,
            "0.00",
            base,
            f"{doc_id}.pdf",
        ),
    )
    db.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, ?, ?, ?, ?)",
        (doc_id, "0", base, "0.00", grid),
    )
    db.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (tx_id, "BE", date, date, f"-{base}", "RC Supplier", f"REF_{doc_id}", "batch1", "550"),
    )
    entry_id = create_journal_entry(
        db,
        date,
        "ACH",
        f"RC purchase {doc_id}",
        [
            JournalEntryLine(account, Decimal(base), Decimal("0"), "RC Supplier"),
            JournalEntryLine("550", Decimal("0"), Decimal(base), "RC Supplier"),
        ],
        bank_transaction_id=tx_id,
    )
    db.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, ?, ?, ?)",
        (tx_id, doc_id, base, entry_id),
    )
    return entry_id


def test_reverse_charge_box_split(vat_db):
    """Official INTERVAT boxes: 55 = 21% of (86+88), 56 = 21% of 87.

    Grid 71 is unchanged by the self-assessment (full deductibility): the VAT
    due and its grid-59 deduction cancel exactly.
    """
    _add_reverse_charge_purchase(vat_db, "doc_rc86", "86", "1000.00", "6110", 20)
    _add_reverse_charge_purchase(vat_db, "doc_rc88", "88", "500.00", "6110", 21)
    _add_reverse_charge_purchase(vat_db, "doc_rc87", "87", "2000.00", "6110", 22)
    vat_db.commit()

    result = compute_vat_return(vat_db, 2025, 1, "quarter")
    assert result.grids["86"] == Decimal("1000.00")
    assert result.grids["88"] == Decimal("500.00")
    assert result.grids["87"] == Decimal("2000.00")
    # Tax due: 55 from intra-EU (86+88), 56 from co-contractor/other (87)
    assert result.grids["55"] == Decimal("315.00")  # 21% of 1500
    assert result.grids["56"] == Decimal("420.00")  # 21% of 2000
    # Fully deductible → 59 = base 210 (fixture) + 315 + 420
    assert result.grids["59"] == Decimal("945.00")
    # 71 unchanged vs the fixture-only return (self-assessment is a wash)
    assert result.grids["71"] == Decimal("840.00")


def test_reverse_charge_sale_grid_45_generates_no_vat_due(vat_db):
    """Grid 45 (own co-contractor turnover) — the customer owes the VAT:
    no grid 55/56 and no grid-59 deduction may be derived from it."""
    vat_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_sale45",
            "ch_sale45",
            "sale_invoice",
            "Client Cocontractant",
            "S-45",
            "2025-01-25",
            "3000.00",
            "0.00",
            "3000.00",
            "s45.pdf",
        ),
    )
    vat_db.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, ?, ?, ?, ?)",
        ("doc_sale45", "0", "3000.00", "0.00", "45"),
    )
    vat_db.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            30,
            "BE",
            "2025-01-25",
            "2025-01-25",
            "3000.00",
            "Client Cocontractant",
            "REF_S45",
            "batch1",
        ),
    )
    entry_id = create_journal_entry(
        vat_db,
        "2025-01-25",
        "VEN",
        "Co-contractor sale",
        [
            JournalEntryLine("550", Decimal("3000.00"), Decimal("0"), "Client"),
            JournalEntryLine("700", Decimal("0"), Decimal("3000.00"), "Client"),
        ],
        bank_transaction_id=30,
    )
    vat_db.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, ?, ?, ?)",
        (30, "doc_sale45", "3000.00", entry_id),
    )
    vat_db.commit()

    result = compute_vat_return(vat_db, 2025, 1, "quarter")
    assert result.grids["45"] == Decimal("3000.00")
    assert result.grids["55"] == Decimal("0.00")
    assert result.grids["56"] == Decimal("0.00")
    # 59 unchanged (fixture's 210 only); 71 unchanged
    assert result.grids["59"] == Decimal("210.00")
    assert result.grids["71"] == Decimal("840.00")


def test_reverse_charge_deduction_scaled_by_deductibility(vat_db):
    """A reverse-charge purchase on a 35%-capped account: tax due (56) stays
    the full 21%, but grid 59 only deducts 21% × base × 0.35 — grid 71 rises
    by the non-deductible remainder."""
    _add_reverse_charge_purchase(vat_db, "doc_rc_car", "87", "1000.00", "6140", 40)
    vat_db.commit()

    result = compute_vat_return(vat_db, 2025, 1, "quarter")
    assert result.grids["87"] == Decimal("1000.00")
    assert result.grids["56"] == Decimal("210.00")
    assert result.grids["55"] == Decimal("0.00")
    # 59 = fixture 210 + 210 × 0.35 = 283.50
    assert result.grids["59"] == Decimal("283.50")
    # 71 = 840 + non-deductible 136.50
    assert result.grids["71"] == Decimal("976.50")


def test_vat_grid_detail_reverse_charge_boxes(vat_db):
    """Per-line detail mirrors the return: 88 → 55, 87 → 56, 59 scaled."""
    from komptine.vat import vat_grid_detail

    _add_reverse_charge_purchase(vat_db, "doc_rc88", "88", "500.00", "6110", 21)
    _add_reverse_charge_purchase(vat_db, "doc_rc_car", "87", "1000.00", "6140", 40)
    vat_db.commit()

    items_55 = vat_grid_detail(vat_db, 2025, 1, "55", "quarter")
    assert [i.document_id for i in items_55] == ["doc_rc88"]
    assert items_55[0].grid_contribution == Decimal("105.00")

    items_56 = vat_grid_detail(vat_db, 2025, 1, "56", "quarter")
    assert [i.document_id for i in items_56] == ["doc_rc_car"]
    assert items_56[0].grid_contribution == Decimal("210.00")

    items_59 = {
        i.document_id: i.grid_contribution
        for i in vat_grid_detail(vat_db, 2025, 1, "59", "quarter")
    }
    assert items_59["doc_rc88"] == Decimal("105.00")  # fully deductible
    assert items_59["doc_rc_car"] == Decimal("73.50")  # 210 × 0.35


# ---------------------------------------------------------------------------
# Per-account INCOME-deductibility overrides (account_income_deductibility)
# ---------------------------------------------------------------------------


def test_resolve_income_deductibility_rules():
    from komptine.vat import resolve_income_deductibility

    # Uncapped account → 1
    assert resolve_income_deductibility("700000") == Decimal("1")
    assert resolve_income_deductibility("700000", {}) == Decimal("1")
    # 4-char prefix (6131 réception, 50%) swallows a 6-digit honoraires account
    assert resolve_income_deductibility("613190") == Decimal("0.50")
    # 3-char prefix (658 fines, 0%) swallows a 6-digit bank-charges account
    assert resolve_income_deductibility("658190") == Decimal("0")
    # The seeded fines account (6430 Amendes et pénalités) — art. 53, 6°
    assert resolve_income_deductibility("6430") == Decimal("0")
    # ... and its 4-char prefix catches an Exact 643000, which may be another
    # nature (some charts book the company social contribution there):
    # the override declares it.
    assert resolve_income_deductibility("643000") == Decimal("0")
    assert resolve_income_deductibility("643000", {"643000": Decimal("1")}) == Decimal("1")
    # The rest of 643 "charges d'exploitation diverses" stays uncapped
    assert resolve_income_deductibility("6431") == Decimal("1")
    # 4-char prefix tried before 3-char (6130 restaurant 69%, not a 613 rule)
    assert resolve_income_deductibility("613050") == Decimal("0.69")
    # Override beats prefix — e.g. honoraires and bank charges on such sub-accounts
    assert resolve_income_deductibility("613190", {"613190": Decimal("1")}) == Decimal("1")
    assert resolve_income_deductibility("658190", {"658190": Decimal("1")}) == Decimal("1")
    # Override on an *uncapped* account is still returned by the resolver
    # (the CLI guards *setting*, not the resolver itself).
    assert resolve_income_deductibility("700000", {"700000": Decimal("0.5")}) == Decimal("0.5")


def test_is_income_capped():
    from komptine.vat import is_income_capped

    assert is_income_capped("613190") is True  # under 6131 (réception 50%)
    assert is_income_capped("658190") is True  # under 658 (amendes 0%)
    assert is_income_capped("643000") is True  # under 6430 (amendes 0%) — overridable
    assert is_income_capped("614000") is True  # under 6140 (carburant 50%)
    assert is_income_capped("700000") is False  # sales — uncapped
    assert is_income_capped("640000") is False  # taxes diverses — not listed


def test_load_income_deductibility_overrides(db_conn):
    from komptine.vat import load_income_deductibility_overrides

    assert load_income_deductibility_overrides(db_conn) == {}
    db_conn.execute(
        "INSERT INTO account_income_deductibility (account_code, rate) VALUES ('613190', '1.0')"
    )
    db_conn.commit()
    assert load_income_deductibility_overrides(db_conn) == {"613190": Decimal("1.0")}


def test_grid_detail_adds_up_to_the_grid_without_vat_payments(db_conn):
    """A refund from the State and a payment to it are not in grids 59 and 54.

    compute_vat_return leaves standalone 411/451 entries out on purpose: they settle a
    balance-sheet debt. The drill-down does not list them, so it adds up to the
    grid it explains.
    """
    from komptine.vat import compute_vat_return, vat_grid_detail

    for code, label, kind in (
        ("411", "TVA à récupérer", "asset"),
        ("451", "TVA à payer", "liability"),
        ("550", "Banque", "asset"),
    ):
        add_account(db_conn, code, label, kind)
    refund = [
        JournalEntryLine("550", Decimal("100.00"), Decimal("0")),
        JournalEntryLine("411", Decimal("0"), Decimal("100.00")),
    ]
    payment = [
        JournalEntryLine("451", Decimal("250.00"), Decimal("0")),
        JournalEntryLine("550", Decimal("0"), Decimal("250.00")),
    ]
    create_journal_entry(db_conn, "2025-02-10", "OD", "Remboursement TVA", refund)
    create_journal_entry(db_conn, "2025-02-20", "OD", "Paiement TVA", payment)
    db_conn.commit()

    vat_return = compute_vat_return(db_conn, 2025, 1)
    for grid in ("59", "54"):
        items = vat_grid_detail(db_conn, 2025, 1, grid)
        listed = sum((i.grid_contribution for i in items), Decimal("0"))
        assert listed == Decimal(vat_return.grids[grid]), f"grid {grid}"
        assert items == [], f"grid {grid}"
