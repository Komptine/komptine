"""Credit notes with a negative VAT subtotal (issue #29).

A supplier credit note may net returned packaging deposits (or credited goods,
positive) against goods still charged on the same document (a negative subtotal),
producing a smaller net credit payable — e.g. +150.00 deposit return (outside VAT,
art. 28, 4° CTVA) and -100.00 goods / -21.00 VAT = +29.00 credit payable.

The document stays a single document (1 file = 1 document = 1 bank movement):
- ``doc record`` accepts and checks it against the payable total;
- ``vat_filing.prepare_return`` places the negative subtotal in the non-credit
  direction (purchase grids 81-83 + 59, or sale grids 01-03 + 54);
- read-time VAT expansion, trial balance, P&L, balance sheet, and the 411 ledger
  render the input VAT cleanly on the debit side without negative debit/credit columns.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal

from komptine.audit import _check_ledger_trial_balance_consistency
from komptine.company import set_company
from komptine.documents import create_document_file
from komptine.ingest import record_documents
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    expand_entry_vat,
    get_journal_entry,
)
from komptine.matching import add_rule
from komptine.reports import (
    account_ledger,
    balance_sheet,
    ledger_index_accounts,
    pnl_by_entity,
    profit_and_loss,
    trial_balance,
)
from komptine.vat import compute_vat_return, vat_grid_detail
from komptine.vat_filing import enable_vat_filing, prepare_return
from tests.dbtemplate import apply_schema
from tests.test_implied_vat_closed_year import _close

ENTERPRISE = "0123456749"
IBAN = "BE68539007547034"
FILE_ID = "d" * 32


def _make_books(tmp_path):
    db_file = tmp_path / "books.db"

    def connect():
        conn = sqlite3.connect(str(db_file), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    conn = connect()
    apply_schema(conn)
    for code, label, acct_type in (
        ("550", "Banque", "asset"),
        ("411", "TVA à récupérer", "asset"),
        ("451", "TVA à payer", "liability"),
        ("600", "Achats de matières premières", "expense"),
        ("610", "Services et biens divers", "expense"),
    ):
        conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
            (code, label, acct_type),
        )
    conn.execute(
        "INSERT OR IGNORE INTO bank_accounts (iban, currency, account_code, label) "
        "VALUES (?, 'EUR', '550', 'Compte courant')",
        (IBAN,),
    )
    set_company(
        conn,
        {
            "name": "Alpha Construct SRL",
            "vat_number": f"BE{ENTERPRISE}",
            "vat_regime": "quarterly",
            "legal_form": "SRL",
        },
        username="tester",
    )
    enable_vat_filing(conn, start="2026-Q3", basis="test company", username="tester")
    conn.commit()
    conn.close()
    return connect


def test_credit_note_with_negative_subtotal_end_to_end(tmp_path):
    """Issue #29: +150.00 deposit return (OTHER) netted against -100.00 / -21.00 goods
    = +29.00 credit payable works across doc record, matching, VAT expansion, reports,
    ledgers, and vat_filing."""
    connect = _make_books(tmp_path)
    conn = connect()
    create_document_file(conn, FILE_ID, "cn-materials.xml", "application/xml", 256)
    conn.commit()
    conn.close()

    [recorded] = record_documents(
        connect,
        [
            {
                "file_id": FILE_ID,
                "document_type": "credit_note_purchase_reversal",
                "supplier_or_customer": "Beta Materials NV",
                "document_number": "CN-2026-42",
                "document_date": "2026-08-18",
                "amount_incl_vat": "29.00",
                "addressee": "company",
                "vat_lines": [
                    {
                        "vat_rate": "0",
                        "base_amount": "150.00",
                        "vat_amount": "0.00",
                        "vat_grid_code": "OTHER",
                    },
                    {
                        "vat_rate": "0.21",
                        "base_amount": "-100.00",
                        "vat_amount": "-21.00",
                        "vat_grid_code": "81",
                    },
                ],
            }
        ],
        import_batch="test",
    )
    assert recorded.error is None, recorded.error
    assert recorded.document_id == FILE_ID

    conn = connect()
    entity_id = conn.execute("SELECT entity_id FROM documents WHERE id = ?", (FILE_ID,)).fetchone()[
        "entity_id"
    ]
    add_rule(conn, entity_id=entity_id, account_code="600")

    # Book the +29.00 bank refund and allocate it to the credit note
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, bank_ref, tx_date, booking_date, amount, counterparty_name, "
        "entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', 'REF-CN-1', '2026-08-20', '2026-08-20', '29.00', "
        "'Beta Materials NV', ?, '550', 'test')",
        (IBAN, entity_id),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '29.00')",
        (tx_id, FILE_ID),
    )
    entry_id = create_journal_entry(
        conn,
        "2026-08-20",
        "FIN",
        "Beta Materials NV",
        [
            JournalEntryLine("550", Decimal("29.00"), Decimal("0")),
            JournalEntryLine("600", Decimal("0"), Decimal("29.00")),
        ],
        bank_transaction_id=tx_id,
    )
    conn.commit()

    # 1. Invoice-basis VAT return (vat_filing): +100.00 on 81, +21.00 on 59, 21.00 credit in 72
    prepared = prepare_return(conn, 2026, 3)
    assert not prepared.blockers, prepared.blockers
    assert {g: str(v) for g, v in prepared.grids.items() if v} == {
        "81": "100.00",
        "59": "21.00",
        "72": "21.00",
    }

    # 2. Per-entry VAT expansion: Dr 550 29.00, Dr 411 21.00, Cr 600 50.00 (no negative columns)
    expanded = expand_entry_vat(conn, get_journal_entry(conn, entry_id))
    assert all(ln.debit >= 0 and ln.credit >= 0 for ln in expanded.lines)
    by_acct = {ln.account_code: (ln.debit, ln.credit) for ln in expanded.lines}
    assert by_acct == {
        "550": (Decimal("29.00"), Decimal("0")),
        "411": (Decimal("21.00"), Decimal("0")),
        "600": (Decimal("0"), Decimal("50.00")),
    }

    # 3. Trial balance: non-negative debits/credits, balanced
    tb = {r.account_code: r for r in trial_balance(conn, "2026-01-01", "2026-12-31")}
    assert tb["550"].closing_debit == Decimal("29.00")
    assert tb["411"].period_debit == Decimal("21.00")
    assert tb["411"].period_credit == Decimal("0.00")
    assert tb["600"].closing_credit == Decimal("50.00")

    # 4. Balance sheet, P&L, P&L by entity
    bs = balance_sheet(conn, "2026-12-31")
    assert bs.total_assets == bs.total_liabilities_equity == Decimal("50.00")
    bs_assets = {r.account_code: r.balance for r in bs.assets}
    assert bs_assets["550"] == Decimal("29.00")
    assert bs_assets["411"] == Decimal("21.00")

    pnl = profit_and_loss(conn, "2026-01-01", "2026-12-31")
    pnl_by_acct = {r.account_code: r.amount for r in pnl.rows}
    assert pnl_by_acct["600"] == Decimal("-50.00")
    assert pnl_by_entity(conn, "2026-01-01", "2026-12-31").entity_expense == Decimal("-50.00")

    # 5. Unified 411 ledger: positive debit 21.00, matches trial balance
    vat_rows = account_ledger(conn, "411", "2026-01-01", "2026-12-31")
    assert len(vat_rows) == 1
    assert vat_rows[0].debit == Decimal("21.00")
    assert vat_rows[0].credit == Decimal("0.00")
    assert _check_ledger_trial_balance_consistency(conn, year=2026).passed

    # 6. Payment-linked VAT engine (before vat_filing start): also +100 on 81, +21 on 59
    conn.execute("UPDATE documents SET document_date = '2026-06-18' WHERE id = ?", (FILE_ID,))
    conn.commit()
    q2 = compute_vat_return(conn, 2026, 2)
    assert q2.grids["81"] == Decimal("100.00")
    assert q2.grids["59"] == Decimal("21.00")
    conn.close()


def test_credit_note_with_credited_goods_and_negative_charged_subtotal(tmp_path):
    """When the positive subtotal is on grid 81 (150.00 at 0%) and the negative subtotal
    is on grid 81 (-100.00 + -21.00 VAT), grid 85 gets 150.00, grid 59 gets 21.00, and
    grid 81 absorbs 100.00 leaving 50.00 carried out."""
    connect = _make_books(tmp_path)
    conn = connect()
    create_document_file(conn, FILE_ID, "cn-mixed.xml", "application/xml", 256)
    conn.commit()
    conn.close()

    [recorded] = record_documents(
        connect,
        [
            {
                "file_id": FILE_ID,
                "document_type": "credit_note_purchase_reversal",
                "supplier_or_customer": "Beta Materials NV",
                "document_number": "CN-2026-43",
                "document_date": "2026-08-18",
                "amount_incl_vat": "29.00",
                "addressee": "company",
                "vat_lines": [
                    {
                        "vat_rate": "0",
                        "base_amount": "150.00",
                        "vat_amount": "0.00",
                        "vat_grid_code": "81",
                    },
                    {
                        "vat_rate": "0.21",
                        "base_amount": "-100.00",
                        "vat_amount": "-21.00",
                        "vat_grid_code": "81",
                    },
                ],
            }
        ],
        import_batch="test",
    )
    assert recorded.error is None, recorded.error
    conn = connect()
    entity_id = conn.execute("SELECT entity_id FROM documents WHERE id = ?", (FILE_ID,)).fetchone()[
        "entity_id"
    ]
    add_rule(conn, entity_id=entity_id, account_code="600")
    conn.commit()

    prepared = prepare_return(conn, 2026, 3)
    conn.close()
    assert not prepared.blockers, prepared.blockers
    assert {g: str(v) for g, v in prepared.grids.items() if v} == {
        "85": "150.00",
        "59": "21.00",
        "72": "21.00",
    }
    assert prepared.unabsorbed == {"81": Decimal("50.00")}


def test_sale_credit_note_with_negative_subtotal_places_charge_on_sale_grids(tmp_path):
    """Issued credit note with +200/+42 credited and -50/-10.50 charged: 49=200, 64=42,
    03=50, 54=10.50."""
    connect = _make_books(tmp_path)
    conn = connect()
    create_document_file(conn, FILE_ID, "cn-sale.xml", "application/xml", 256)
    conn.commit()
    conn.close()

    [recorded] = record_documents(
        connect,
        [
            {
                "file_id": FILE_ID,
                "document_type": "credit_note_sale_reversal",
                "supplier_or_customer": "Gamma Client NV",
                "document_number": "CN-S-1",
                "document_date": "2026-08-18",
                "amount_incl_vat": "181.50",
                "addressee": "company",
                "vat_lines": [
                    {
                        "vat_rate": "0.21",
                        "base_amount": "200.00",
                        "vat_amount": "42.00",
                        "vat_grid_code": "03",
                    },
                    {
                        "vat_rate": "0.21",
                        "base_amount": "-50.00",
                        "vat_amount": "-10.50",
                        "vat_grid_code": "03",
                    },
                ],
            }
        ],
        import_batch="test",
    )
    assert recorded.error is None, recorded.error
    conn = connect()
    prepared = prepare_return(conn, 2026, 3)
    conn.close()
    assert not prepared.blockers, prepared.blockers
    assert {g: str(v) for g, v in prepared.grids.items() if v} == {
        "03": "50.00",
        "54": "10.50",
        "49": "200.00",
        "64": "42.00",
        "72": "31.50",
    }


def test_invoice_with_negative_line_and_mixed_sign_line_still_block(tmp_path):
    """Negative VAT lines on a regular invoice still block with negative_line, and a single
    line with opposite signs on base and VAT blocks with mixed_sign_line."""
    connect = _make_books(tmp_path)
    conn = connect()
    own_id = int(
        conn.execute("SELECT value FROM company_info WHERE key = 'own_entity_id'").fetchone()[0]
    )
    conn.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Beta Materials NV', 'supplier')"
    )
    sup_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    add_rule(conn, entity_id=sup_id, account_code="600")

    # Purchase invoice with negative line -> negative_line blocker
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file, entity_id, addressee_entity_id) "
        "VALUES ('inv-neg', 'ch-1', 'purchase_invoice', 'Beta Materials NV', 'F-1', "
        "'2026-08-18', '50.00', '10.50', '60.50', 'EUR', 'f1.pdf', ?, ?)",
        (sup_id, own_id),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('inv-neg', '0.21', '-50.00', '-10.50', '81')"
    )

    # Credit note with mixed signs on a single line -> mixed_sign_line blocker
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file, entity_id, addressee_entity_id) "
        "VALUES ('cn-mixed', 'ch-2', 'credit_note_purchase_reversal', 'Beta Materials NV', 'CN-1', "
        "'2026-08-18', '-100.00', '21.00', '-79.00', 'EUR', 'cn.pdf', ?, ?)",
        (sup_id, own_id),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('cn-mixed', '0.21', '-100.00', '21.00', '81')"
    )
    conn.commit()

    prepared = prepare_return(conn, 2026, 3)
    conn.close()
    blockers = {(b.code, b.document_id) for b in prepared.blockers}
    assert ("negative_line", "inv-neg") in blockers
    assert ("mixed_sign_line", "cn-mixed") in blockers


def test_fully_negative_and_non_positive_net_credit_notes_block(tmp_path):
    """Finding 1: a fully negative credit note (-100 / -21) or one whose net total is
    not strictly positive must block with negative_line rather than reversing into a
    deductible purchase."""
    connect = _make_books(tmp_path)
    conn = connect()
    own_id = int(
        conn.execute("SELECT value FROM company_info WHERE key = 'own_entity_id'").fetchone()[0]
    )
    conn.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Beta Materials NV', 'supplier')"
    )
    sup_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    add_rule(conn, entity_id=sup_id, account_code="600")

    # Fully negative credit note (-100 base, -21 VAT -> -121 net)
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file, entity_id, addressee_entity_id) "
        "VALUES ('cn-all-neg', 'ch-an', 'credit_note_purchase_reversal', 'Beta Materials NV', "
        "'CN-NEG-1', '2026-08-18', '-100.00', '-21.00', '-121.00', 'EUR', 'cn1.pdf', ?, ?)",
        (sup_id, own_id),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('cn-all-neg', '0.21', '-100.00', '-21.00', '81')"
    )

    # Mixed credit note whose net total is negative (+50 OTHER, -100/-21 -> -71 net)
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file, entity_id, addressee_entity_id) "
        "VALUES ('cn-neg-net', 'ch-nn', 'credit_note_purchase_reversal', 'Beta Materials NV', "
        "'CN-NEG-2', '2026-08-18', '-50.00', '-21.00', '-71.00', 'EUR', 'cn2.pdf', ?, ?)",
        (sup_id, own_id),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('cn-neg-net', '0', '50.00', '0.00', 'OTHER')"
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('cn-neg-net', '0.21', '-100.00', '-21.00', '81')"
    )
    conn.commit()

    prepared = prepare_return(conn, 2026, 3)
    conn.close()
    blockers = {(b.code, b.document_id) for b in prepared.blockers}
    assert ("negative_line", "cn-all-neg") in blockers
    assert ("negative_line", "cn-neg-net") in blockers
    assert prepared.grids.get("59", Decimal("0")) == Decimal("0")
    assert prepared.grids.get("81", Decimal("0")) == Decimal("0")


def test_gross_split_booking_attributes_vat_exclusively_to_goods_line(tmp_path):
    """Finding 2: splitting +150 deposit return and -121 goods purchase onto opposite sides
    (Dr 550 29, Dr 600 121, Cr 416 150) must book Purchases = 100 Dr, 411 = 21 Dr, and
    Returned deposit = 150 Cr across every report, and resolve deductibility from the
    charge-side line only."""
    connect = _make_books(tmp_path)
    conn = connect()
    conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) "
        "VALUES ('416', 'Cautionnements reçus/rendus', 'asset')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) "
        "VALUES ('6145', 'Location de voitures (50%)', 'expense')"
    )
    create_document_file(conn, FILE_ID, "cn-split.xml", "application/xml", 256)
    conn.commit()
    conn.close()

    [recorded] = record_documents(
        connect,
        [
            {
                "file_id": FILE_ID,
                "document_type": "credit_note_purchase_reversal",
                "supplier_or_customer": "Beta Materials NV",
                "document_number": "CN-2026-SPLIT",
                "document_date": "2026-08-18",
                "amount_incl_vat": "29.00",
                "addressee": "company",
                "vat_lines": [
                    {
                        "vat_rate": "0",
                        "base_amount": "150.00",
                        "vat_amount": "0.00",
                        "vat_grid_code": "OTHER",
                    },
                    {
                        "vat_rate": "0.21",
                        "base_amount": "-100.00",
                        "vat_amount": "-21.00",
                        "vat_grid_code": "81",
                    },
                ],
            }
        ],
        import_batch="test",
    )
    assert recorded.error is None, recorded.error

    conn = connect()
    entity_id = conn.execute("SELECT entity_id FROM documents WHERE id = ?", (FILE_ID,)).fetchone()[
        "entity_id"
    ]
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, bank_ref, tx_date, booking_date, amount, counterparty_name, "
        "entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', 'REF-SPLIT-1', '2026-08-20', '2026-08-20', '29.00', "
        "'Beta Materials NV', ?, '550', 'test')",
        (IBAN, entity_id),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '29.00')",
        (tx_id, FILE_ID),
    )
    entry_id = create_journal_entry(
        conn,
        "2026-08-20",
        "FIN",
        "Beta Materials NV",
        [
            JournalEntryLine("550", Decimal("29.00"), Decimal("0")),
            JournalEntryLine("600", Decimal("121.00"), Decimal("0")),
            JournalEntryLine("416", Decimal("0"), Decimal("150.00")),
        ],
        bank_transaction_id=tx_id,
    )
    conn.commit()

    # 1. Expanded entry: Dr 550 29, Dr 600 100, Dr 411 21, Cr 416 150
    expanded = expand_entry_vat(conn, get_journal_entry(conn, entry_id))
    assert all(ln.debit >= 0 and ln.credit >= 0 for ln in expanded.lines)
    by_acct = {ln.account_code: (ln.debit, ln.credit) for ln in expanded.lines}
    assert by_acct == {
        "550": (Decimal("29.00"), Decimal("0")),
        "600": (Decimal("100.00"), Decimal("0")),
        "411": (Decimal("21.00"), Decimal("0")),
        "416": (Decimal("0"), Decimal("150.00")),
    }

    # 2. Trial balance & ledger overview match to the cent with zero negative columns
    tb = {r.account_code: r for r in trial_balance(conn, "2026-01-01", "2026-12-31")}
    assert (tb["550"].period_debit, tb["550"].period_credit) == (Decimal("29.00"), Decimal("0.00"))
    assert (tb["600"].period_debit, tb["600"].period_credit) == (Decimal("100.00"), Decimal("0.00"))
    assert (tb["411"].period_debit, tb["411"].period_credit) == (Decimal("21.00"), Decimal("0.00"))
    assert (tb["416"].period_debit, tb["416"].period_credit) == (Decimal("0.00"), Decimal("150.00"))

    idx = {a["code"]: a for a in ledger_index_accounts(conn, 2026)}
    assert (idx["600"]["debit"], idx["600"]["credit"]) == (Decimal("100.00"), Decimal("0.00"))
    assert (idx["411"]["debit"], idx["411"]["credit"]) == (Decimal("21.00"), Decimal("0.00"))
    assert (idx["416"]["debit"], idx["416"]["credit"]) == (Decimal("0.00"), Decimal("150.00"))

    # 3. P&L, P&L by entity, balance sheet, and ledger consistency
    pnl = {r.account_code: r.amount for r in profit_and_loss(conn, "2026-01-01", "2026-12-31").rows}
    assert pnl["600"] == Decimal("100.00")
    assert pnl_by_entity(conn, "2026-01-01", "2026-12-31").entity_expense == Decimal("100.00")
    bs = balance_sheet(conn, "2026-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    assert _check_ledger_trial_balance_consistency(conn, year=2026).passed

    # 4. VAT return (no counterparty rule needed: booking on 600 governs the purchase leg)
    prepared = prepare_return(conn, 2026, 3)
    assert not prepared.blockers, prepared.blockers
    assert {g: str(v) for g, v in prepared.grids.items() if v} == {
        "81": "100.00",
        "59": "21.00",
        "72": "21.00",
    }

    # 5. Capped charge account (6145 car = 35% VAT deductible, art. 45 §2 CTVA) alongside
    # uncapped class-6 credit line (600): deductibility must follow 6145 exclusively
    # (7.35, not blended with 600).
    conn.execute(
        "UPDATE journal_entry_lines SET account_code = '6145' WHERE entry_id = ? "
        "AND account_code = '600'",
        (entry_id,),
    )
    conn.execute(
        "UPDATE journal_entry_lines SET account_code = '600' WHERE entry_id = ? "
        "AND account_code = '416'",
        (entry_id,),
    )
    conn.commit()
    prepared_car = prepare_return(conn, 2026, 3)
    assert not prepared_car.blockers, prepared_car.blockers
    assert prepared_car.grids["59"] == Decimal("7.35")
    expanded_car = expand_entry_vat(conn, get_journal_entry(conn, entry_id))
    car_by_acct = {ln.account_code: (ln.debit, ln.credit) for ln in expanded_car.lines}
    assert car_by_acct["6145"] == (Decimal("113.65"), Decimal("0"))
    assert car_by_acct["411"] == (Decimal("7.35"), Decimal("0"))
    assert car_by_acct["600"] == (Decimal("0"), Decimal("150.00"))
    conn.execute("UPDATE documents SET document_date = '2026-06-18' WHERE id = ?", (FILE_ID,))
    conn.commit()
    assert compute_vat_return(conn, 2026, 2).grids["59"] == Decimal("7.35")
    detail_59 = vat_grid_detail(conn, 2026, 2, "59")
    assert sum((item.grid_contribution for item in detail_59), Decimal("0")) == Decimal("7.35")

    # A legacy close used the blended rate (121 × 35% + 150) / 271.
    _close(conn, 2026)
    assert compute_vat_return(conn, 2026, 2).grids["59"] == Decimal("14.91")
    detail_59 = vat_grid_detail(conn, 2026, 2, "59")
    assert sum((item.grid_contribution for item in detail_59), Decimal("0")) == Decimal("14.91")
    conn.close()


def test_ambiguous_same_side_split_booking_blocks_prepare_return(tmp_path):
    """Finding 2b: splitting a mixed credit note across multiple lines all on the same side
    (e.g. Cr 416 20 + Cr 600 9) is ambiguous and blocks vat_filing.prepare_return."""
    connect = _make_books(tmp_path)
    conn = connect()
    conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) "
        "VALUES ('416', 'Cautionnements', 'asset')"
    )
    create_document_file(conn, FILE_ID, "cn-ambig.xml", "application/xml", 256)
    conn.commit()
    conn.close()

    [recorded] = record_documents(
        connect,
        [
            {
                "file_id": FILE_ID,
                "document_type": "credit_note_purchase_reversal",
                "supplier_or_customer": "Beta Materials NV",
                "document_number": "CN-2026-AMB",
                "document_date": "2026-08-18",
                "amount_incl_vat": "29.00",
                "addressee": "company",
                "vat_lines": [
                    {
                        "vat_rate": "0",
                        "base_amount": "150.00",
                        "vat_amount": "0.00",
                        "vat_grid_code": "OTHER",
                    },
                    {
                        "vat_rate": "0.21",
                        "base_amount": "-100.00",
                        "vat_amount": "-21.00",
                        "vat_grid_code": "81",
                    },
                ],
            }
        ],
        import_batch="test",
    )
    assert recorded.error is None, recorded.error

    conn = connect()
    entity_id = conn.execute("SELECT entity_id FROM documents WHERE id = ?", (FILE_ID,)).fetchone()[
        "entity_id"
    ]
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, bank_ref, tx_date, booking_date, amount, counterparty_name, "
        "entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', 'REF-AMB-1', '2026-08-20', '2026-08-20', '29.00', "
        "'Beta Materials NV', ?, '550', 'test')",
        (IBAN, entity_id),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '29.00')",
        (tx_id, FILE_ID),
    )
    create_journal_entry(
        conn,
        "2026-08-20",
        "FIN",
        "Beta Materials NV",
        [
            JournalEntryLine("550", Decimal("29.00"), Decimal("0")),
            JournalEntryLine("416", Decimal("0"), Decimal("20.00")),
            JournalEntryLine("600", Decimal("0"), Decimal("9.00")),
        ],
        bank_transaction_id=tx_id,
    )
    conn.commit()

    prepared = prepare_return(conn, 2026, 3)
    conn.close()
    assert ("ambiguous_split_booking", FILE_ID) in {
        (b.code, b.document_id) for b in prepared.blockers
    }


def test_lapsed_purchase_component_on_credit_note_is_time_barred_independently(tmp_path):
    """Finding 3: a 2026 purchase component inside a credit note declared in Q1 2030 must
    trigger deduction_lapsed (art. 4 AR n° 3) and yield 0 deduction in grid 59, while any
    credit-side lines (85 / 63) on a mixed credit note remain declarable."""
    connect = _make_books(tmp_path)
    conn = connect()
    # Mark every quarter from 2026-Q3 through 2029-Q4 as filed (empty filings) so 2030-Q1
    # sees 2026 documents as late and past the 3-year art. 4 AR n° 3 deadline.
    year, quarter = 2026, 3
    while (year, quarter) <= (2029, 4):
        filed_on = f"{year + 1}-01-20" if quarter == 4 else f"{year}-{quarter * 3 + 1:02d}-20"
        cur = conn.execute(
            "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
            "VALUES ('quarter', ?, ?, ?, '{}')",
            (year, quarter, filed_on),
        )
        conn.execute(
            "INSERT INTO vat_filings (submission_id, period_type, year, period, xml_sha256, "
            "restitution, client_listing_nihil, filed_on, recorded_by) "
            "VALUES (?, 'quarter', ?, ?, ?, 0, ?, ?, 'tester')",
            (
                cur.lastrowid,
                year,
                quarter,
                f"sha-{year}q{quarter}",
                1 if quarter == 4 else 0,
                filed_on,
            ),
        )
        year, quarter = (year + 1, 1) if quarter == 4 else (year, quarter + 1)

    own_id = int(
        conn.execute("SELECT value FROM company_info WHERE key = 'own_entity_id'").fetchone()[0]
    )
    conn.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Beta Materials NV', 'supplier')"
    )
    sup_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    add_rule(conn, entity_id=sup_id, account_code="600")

    # (a) 2026 deposit return (+150 OTHER) minus goods purchase (-100 / -21) -> only purchase
    # component hits VAT grids, so deduction_lapsed drops the entire return impact.
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file, entity_id, addressee_entity_id) "
        "VALUES ('cn-lapsed-dep', 'ch-ld1', 'credit_note_purchase_reversal', "
        "'Beta Materials NV', 'CN-2026-L1', '2026-08-18', '50.00', '-21.00', '29.00', "
        "'EUR', 'l1.pdf', ?, ?)",
        (sup_id, own_id),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('cn-lapsed-dep', '0', '150.00', '0.00', 'OTHER')"
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('cn-lapsed-dep', '0.21', '-100.00', '-21.00', '81')"
    )

    # (b) 2026 mixed credit note with BOTH credited goods (+200 / +42) AND charged goods
    # (-100 / -21): credit-side 85/63 MUST stay, purchase-side 81/59 MUST lapse!
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file, entity_id, addressee_entity_id) "
        "VALUES ('cn-lapsed-both', 'ch-ld2', 'credit_note_purchase_reversal', "
        "'Beta Materials NV', 'CN-2026-L2', '2026-08-18', '100.00', '21.00', '121.00', "
        "'EUR', 'l2.pdf', ?, ?)",
        (sup_id, own_id),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('cn-lapsed-both', '0.21', '200.00', '42.00', '81')"
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('cn-lapsed-both', '0.21', '-100.00', '-21.00', '81')"
    )

    # A 2030 purchase so grid 81 has room to absorb the 200 credit on cn-lapsed-both
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file, entity_id, addressee_entity_id) "
        "VALUES ('inv-2030', 'ch-30', 'purchase_invoice', 'Beta Materials NV', "
        "'F-2030-1', '2030-02-01', '500.00', '105.00', '605.00', 'EUR', 'f30.pdf', ?, ?)",
        (sup_id, own_id),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('inv-2030', '0.21', '500.00', '105.00', '81')"
    )
    conn.commit()

    prepared = prepare_return(conn, 2030, 1)
    assert not prepared.blockers, prepared.blockers
    # Grid 59 gets ONLY the 2030 invoice (105.00), NOT +21 from either 2026 credit note!
    # Grid 63 gets 42.00 from cn-lapsed-both's credit side; grid 85 gets 200.00;
    # grid 81 gets 500 - 200 = 300.00 (neither 2026 +100 purchase component counted).
    assert prepared.grids["59"] == Decimal("105.00")
    assert prepared.grids["63"] == Decimal("42.00")
    assert prepared.grids["85"] == Decimal("200.00")
    assert prepared.grids["81"] == Decimal("300.00")
    warnings = {(w.code, w.document_id) for w in prepared.warnings}
    assert ("deduction_lapsed", "cn-lapsed-dep") in warnings
    assert ("deduction_lapsed", "cn-lapsed-both") in warnings
    assert ("late_document", "cn-lapsed-both") in warnings
    assert ("late_document", "cn-lapsed-dep") not in warnings

    # File Q1 2030 with its exact natural & placed manifest, then prepare Q2 2030:
    # the expired €21 deduction on cn-lapsed-both must NEVER reappear in Q2 as a grid-62
    # correction!
    import json

    cur = conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2030, 1, '2030-04-20', ?)",
        (json.dumps({g: str(v) for g, v in prepared.grids.items() if v}),),
    )
    fcur = conn.execute(
        "INSERT INTO vat_filings (submission_id, period_type, year, period, xml_sha256, "
        "restitution, client_listing_nihil, filed_on, recorded_by) "
        "VALUES (?, 'quarter', 2030, 1, 'sha-2030q1', 0, 0, '2030-04-20', 'tester')",
        (cur.lastrowid,),
    )
    filing_id = fcur.lastrowid
    for kind, items in (("natural", prepared.natural), ("placed", prepared.placed)):
        for c in items:
            conn.execute(
                "INSERT INTO vat_filing_lines (filing_id, kind, grid, amount, source, source_id, "
                "line_id, note, line_rate, line_base, line_vat, line_grid) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    filing_id,
                    kind,
                    c.grid,
                    str(c.amount),
                    c.source,
                    c.source_id,
                    c.line_id,
                    c.note,
                    None if c.line_rate is None else str(c.line_rate),
                    None if c.line_base is None else str(c.line_base),
                    None if c.line_vat is None else str(c.line_vat),
                    c.line_grid,
                ),
            )
    conn.commit()

    q2 = prepare_return(conn, 2030, 2)
    conn.close()
    assert not q2.blockers, q2.blockers
    assert q2.grids.get("62", Decimal("0")) == Decimal("0")
    assert q2.grids.get("59", Decimal("0")) == Decimal("0")
    assert q2.grids.get("72", Decimal("0")) == Decimal("0")
    assert ("correction", "cn-lapsed-both") not in {(w.code, w.document_id) for w in q2.warnings}


def test_partial_payments_with_different_booking_methods_match_vat_return_and_411(tmp_path):
    """Partial payments of one mixed credit note where one payment is booked as a single
    net line (0% deductible 6131) and the other as a gross split (100% deductible 600 +
    deposit 416) must yield the exact same €10.50 in grid 59 and account 411."""
    connect = _make_books(tmp_path)
    conn = connect()
    conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) "
        "VALUES ('416', 'Cautionnements', 'asset')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) "
        "VALUES ('6131', 'Frais de réception (0% TVA)', 'expense')"
    )
    create_document_file(conn, FILE_ID, "cn-partial.xml", "application/xml", 256)
    conn.commit()
    conn.close()

    [recorded] = record_documents(
        connect,
        [
            {
                "file_id": FILE_ID,
                "document_type": "credit_note_purchase_reversal",
                "supplier_or_customer": "Beta Materials NV",
                "document_number": "CN-2026-PART",
                "document_date": "2026-08-18",
                "amount_incl_vat": "29.00",
                "addressee": "company",
                "vat_lines": [
                    {
                        "vat_rate": "0",
                        "base_amount": "150.00",
                        "vat_amount": "0.00",
                        "vat_grid_code": "OTHER",
                    },
                    {
                        "vat_rate": "0.21",
                        "base_amount": "-100.00",
                        "vat_amount": "-21.00",
                        "vat_grid_code": "81",
                    },
                ],
            }
        ],
        import_batch="test",
    )
    assert recorded.error is None, recorded.error

    conn = connect()
    entity_id = conn.execute("SELECT entity_id FROM documents WHERE id = ?", (FILE_ID,)).fetchone()[
        "entity_id"
    ]

    # Payment 1 (+14.50, 50%): single net line on 6131 (0% deductible -> 411 = 0.00)
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, bank_ref, tx_date, booking_date, amount, counterparty_name, "
        "entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', 'REF-P1', '2026-08-20', '2026-08-20', '14.50', "
        "'Beta Materials NV', ?, '550', 'test')",
        (IBAN, entity_id),
    )
    tx1 = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '14.50')",
        (tx1, FILE_ID),
    )
    create_journal_entry(
        conn,
        "2026-08-20",
        "FIN",
        "Beta Materials NV (part 1)",
        [
            JournalEntryLine("550", Decimal("14.50"), Decimal("0")),
            JournalEntryLine("6131", Decimal("0"), Decimal("14.50")),
        ],
        bank_transaction_id=tx1,
    )

    # Payment 2 (+14.50, 50%): gross split on 600 (100% deductible -> 411 = 10.50) + 416 deposit
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, bank_ref, tx_date, booking_date, amount, counterparty_name, "
        "entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', 'REF-P2', '2026-08-21', '2026-08-21', '14.50', "
        "'Beta Materials NV', ?, '550', 'test')",
        (IBAN, entity_id),
    )
    tx2 = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '14.50')",
        (tx2, FILE_ID),
    )
    create_journal_entry(
        conn,
        "2026-08-21",
        "FIN",
        "Beta Materials NV (part 2)",
        [
            JournalEntryLine("550", Decimal("14.50"), Decimal("0")),
            JournalEntryLine("600", Decimal("60.50"), Decimal("0")),
            JournalEntryLine("416", Decimal("0"), Decimal("75.00")),
        ],
        bank_transaction_id=tx2,
    )
    conn.commit()

    tb = {r.account_code: r for r in trial_balance(conn, "2026-01-01", "2026-12-31")}
    assert tb["411"].period_debit == Decimal("10.50")
    assert tb["411"].period_credit == Decimal("0.00")

    prepared = prepare_return(conn, 2026, 3)
    assert not prepared.blockers, prepared.blockers
    assert prepared.grids["59"] == Decimal("10.50")

    # Payment-linked engine and its detail agree too
    conn.execute("UPDATE documents SET document_date = '2026-06-18' WHERE id = ?", (FILE_ID,))
    conn.commit()
    assert compute_vat_return(conn, 2026, 2).grids["59"] == Decimal("10.50")
    detail_59 = vat_grid_detail(conn, 2026, 2, "59")
    assert sum((i.grid_contribution for i in detail_59), Decimal("0")) == Decimal("10.50")
    conn.close()


def test_ledger_overview_and_trial_balance_have_no_negative_columns(tmp_path):
    """Finding 4: both (a) ledger_index_accounts on a negative-VAT credit note (411 shows
    +21 Dr, never -21 Cr) and (b) a mixed-rate credit note whose reversed VAT exceeds the
    net credit (+100/+21 at 21% vs -110 at 0% = +11 net -> Dr 600 10, Cr 411 21) produce
    non-negative debit and credit columns across every reporting path."""
    connect = _make_books(tmp_path)
    conn = connect()
    file_a = "a" * 32
    file_b = "b" * 32
    create_document_file(conn, file_a, "cn-dep.xml", "application/xml", 256)
    create_document_file(conn, file_b, "cn-rate.xml", "application/xml", 256)
    conn.commit()
    conn.close()

    results = record_documents(
        connect,
        [
            {
                "file_id": file_a,
                "document_type": "credit_note_purchase_reversal",
                "supplier_or_customer": "Beta Materials NV",
                "document_number": "CN-2026-A",
                "document_date": "2026-08-18",
                "amount_incl_vat": "29.00",
                "addressee": "company",
                "vat_lines": [
                    {
                        "vat_rate": "0",
                        "base_amount": "150.00",
                        "vat_amount": "0.00",
                        "vat_grid_code": "OTHER",
                    },
                    {
                        "vat_rate": "0.21",
                        "base_amount": "-100.00",
                        "vat_amount": "-21.00",
                        "vat_grid_code": "81",
                    },
                ],
            },
            {
                "file_id": file_b,
                "document_type": "credit_note_purchase_reversal",
                "supplier_or_customer": "Gamma Supply NV",
                "document_number": "CN-2026-B",
                "document_date": "2026-08-19",
                "amount_incl_vat": "11.00",
                "addressee": "company",
                "vat_lines": [
                    {
                        "vat_rate": "0.21",
                        "base_amount": "100.00",
                        "vat_amount": "21.00",
                        "vat_grid_code": "81",
                    },
                    {
                        "vat_rate": "0",
                        "base_amount": "-110.00",
                        "vat_amount": "0.00",
                        "vat_grid_code": "OTHER",
                    },
                ],
            },
        ],
        import_batch="test",
    )
    assert all(r.error is None for r in results), results

    conn = connect()
    eid_a = conn.execute("SELECT entity_id FROM documents WHERE id = ?", (file_a,)).fetchone()[0]
    eid_b = conn.execute("SELECT entity_id FROM documents WHERE id = ?", (file_b,)).fetchone()[0]

    # Book (a) on 600 (+29 bank refund -> Cr 600 29, expanded Cr 600 50, Dr 411 21)
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, bank_ref, tx_date, booking_date, amount, counterparty_name, "
        "entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', 'REF-A', '2026-08-20', '2026-08-20', '29.00', "
        "'Beta Materials NV', ?, '550', 'test')",
        (IBAN, eid_a),
    )
    tx_a = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '29.00')",
        (tx_a, file_a),
    )
    create_journal_entry(
        conn,
        "2026-08-20",
        "FIN",
        "Beta Materials NV",
        [
            JournalEntryLine("550", Decimal("29.00"), Decimal("0")),
            JournalEntryLine("600", Decimal("0"), Decimal("29.00")),
        ],
        bank_transaction_id=tx_a,
    )

    # Book (b) on 610 (+11 bank refund -> Cr 610 11, reversed VAT 21 > 11 -> Dr 610 10, Cr 411 21)
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, bank_ref, tx_date, booking_date, amount, counterparty_name, "
        "entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', 'REF-B', '2026-08-21', '2026-08-21', '11.00', "
        "'Gamma Supply NV', ?, '550', 'test')",
        (IBAN, eid_b),
    )
    tx_b = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '11.00')",
        (tx_b, file_b),
    )
    entry_b = create_journal_entry(
        conn,
        "2026-08-21",
        "FIN",
        "Gamma Supply NV",
        [
            JournalEntryLine("550", Decimal("11.00"), Decimal("0")),
            JournalEntryLine("610", Decimal("0"), Decimal("11.00")),
        ],
        bank_transaction_id=tx_b,
    )
    conn.commit()

    # Expanded entry for (b): Dr 550 11, Dr 610 10, Cr 411 21 (all >= 0)
    exp_b = expand_entry_vat(conn, get_journal_entry(conn, entry_b))
    assert all(ln.debit >= 0 and ln.credit >= 0 for ln in exp_b.lines)
    assert {ln.account_code: (ln.debit, ln.credit) for ln in exp_b.lines} == {
        "550": (Decimal("11.00"), Decimal("0")),
        "610": (Decimal("10.00"), Decimal("0")),
        "411": (Decimal("0"), Decimal("21.00")),
    }

    # Trial balance: NO negative debit or credit anywhere
    tb_rows = trial_balance(conn, "2026-01-01", "2026-12-31")
    for r in tb_rows:
        assert r.period_debit >= 0, (r.account_code, r.period_debit)
        assert r.period_credit >= 0, (r.account_code, r.period_credit)
        assert r.closing_debit >= 0, (r.account_code, r.closing_debit)
        assert r.closing_credit >= 0, (r.account_code, r.closing_credit)
    tb = {r.account_code: r for r in tb_rows}
    assert (tb["600"].period_debit, tb["600"].period_credit) == (Decimal("0.00"), Decimal("50.00"))
    assert (tb["610"].period_debit, tb["610"].period_credit) == (Decimal("10.00"), Decimal("0.00"))
    assert (tb["411"].period_debit, tb["411"].period_credit) == (Decimal("21.00"), Decimal("21.00"))

    # Ledger overview (ledger_index_accounts): NO negative debit or credit, matches drill-down
    idx_rows = ledger_index_accounts(conn, 2026)
    for a in idx_rows:
        assert a["debit"] >= 0, (a["code"], a["debit"])
        assert a["credit"] >= 0, (a["code"], a["credit"])
    idx = {a["code"]: a for a in idx_rows}
    assert (idx["600"]["debit"], idx["600"]["credit"]) == (Decimal("0.00"), Decimal("50.00"))
    assert (idx["610"]["debit"], idx["610"]["credit"]) == (Decimal("10.00"), Decimal("0.00"))
    assert (idx["411"]["debit"], idx["411"]["credit"]) == (Decimal("21.00"), Decimal("21.00"))

    # Detailed ledgers: NO negative debit or credit, sums match overview & TB
    for code in ("600", "610", "411"):
        rows = account_ledger(conn, code, "2026-01-01", "2026-12-31")
        assert all(r.debit >= 0 and r.credit >= 0 for r in rows), (code, rows)
        assert sum((r.debit for r in rows), Decimal("0")) == idx[code]["debit"]
        assert sum((r.credit for r in rows), Decimal("0")) == idx[code]["credit"]

    bs = balance_sheet(conn, "2026-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    assert _check_ledger_trial_balance_consistency(conn, year=2026).passed
    conn.close()


def test_docparse_prompt_and_reading_rules_align_on_deposits_and_mixed_credit_notes():
    """Additional concern: docparse prompt and reading-rules.md both assign qualifying
    refundable packaging deposits to OTHER (art. 28, 4° CTVA) and allow negative subtotals
    on mixed credit notes with a positive net credit."""
    from pathlib import Path

    from komptine.docparse import get_system_prompt

    prompt = get_system_prompt("Alpha SRL", "BE0123456749")
    assert "art. 28, 4° CTVA" in prompt
    assert "mixed credit note" in prompt
    assert 'vat_grid_code "OTHER"' in prompt

    rules = Path("docs/playbook/reading-rules.md").read_text(encoding="utf-8")
    assert "art. 28, 4° CTVA" in rules
    assert "a deposit, a third party's\n  service on the same bill — gets its own" not in rules
