"""Tests for Excel export."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from openpyxl import load_workbook

from komptine.accounts import add_account
from komptine.excel import (
    write_balance_sheet_xlsx,
    write_general_ledger_xlsx,
    write_journal_xlsx,
    write_ledger_xlsx,
    write_pnl_xlsx,
    write_trial_balance_xlsx,
    write_workbook_xlsx,
)
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import (
    account_ledger,
    balance_sheet,
    profit_and_loss,
    trial_balance,
)


@pytest.fixture
def report_db(db_conn):
    """DB with sample data for Excel export tests."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "400", "Clients", "asset")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "700", "Ventes", "income")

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
        "2025-01-15",
        "ACH",
        "Maintenance",
        [
            JournalEntryLine("6110", Decimal("500"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("500")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2025-02-10",
        "VEN",
        "Sale",
        [
            JournalEntryLine("400", Decimal("2000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("2000")),
        ],
    )
    db_conn.commit()
    return db_conn


def test_trial_balance_xlsx(report_db):
    rows = trial_balance(report_db)
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "tb.xlsx"
        write_trial_balance_xlsx(rows, path)
        assert path.exists()

        wb = load_workbook(path)
        ws = wb.active
        assert ws.title == "Trial Balance"
        assert ws.cell(row=1, column=1).value == "Account"
        assert ws.cell(row=1, column=1).font.bold
        # Data rows
        assert ws.cell(row=2, column=1).value is not None


def test_pnl_xlsx(report_db):
    pnl = profit_and_loss(report_db, "2025-01-01", "2025-12-31")
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "pnl.xlsx"
        write_pnl_xlsx(pnl, path)
        assert path.exists()

        wb = load_workbook(path)
        ws = wb.active
        assert ws.title == "P&L"


def test_balance_sheet_xlsx(report_db):
    bs = balance_sheet(report_db, "2025-12-31")
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "bs.xlsx"
        write_balance_sheet_xlsx(bs, path)
        assert path.exists()

        wb = load_workbook(path)
        ws = wb.active
        assert ws.title == "Balance Sheet"


def test_ledger_xlsx(report_db):
    rows = account_ledger(report_db, "550")
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "ledger.xlsx"
        write_ledger_xlsx(rows, "550", path)
        assert path.exists()

        wb = load_workbook(path)
        ws = wb.active
        assert "550" in ws.title
        assert ws.cell(row=1, column=1).value == "Date"


def test_general_ledger_xlsx(report_db):
    blocks = [("550", "Banque", account_ledger(report_db, "550"))]
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "gl.xlsx"
        write_general_ledger_xlsx(blocks, path)
        assert path.exists()
        ws = load_workbook(path).active
        assert ws.title == "General ledger"
        headers = [c.value for c in ws[1] if c.value]
        assert headers[0] == "Account"
        assert headers[1] == "Label"
        # the account code is repeated on every posting row
        if ws.max_row >= 2:
            assert ws.cell(row=2, column=1).value == "550"


def _sample_journal_rows():
    return [
        {
            "id": 1,
            "entry_date": "2024-03-04",
            "journal_code": "ACH",
            "description": "Internal note: reclass Acme rent",
            "bank_transaction_id": 7,
            "account_code": "6110",
            "debit": "500.00",
            "credit": "0",
            "line_desc": "",
            "document_ids": ("abcdef0123456789abcdef0123456789",),
        },
        {
            "id": 1,
            "entry_date": "2024-03-04",
            "journal_code": "ACH",
            "description": "Internal note: reclass Acme rent",
            "bank_transaction_id": 7,
            "account_code": "5500",
            "debit": "0",
            "credit": "500.00",
            "line_desc": "",
            "document_ids": (),
        },
    ]


def test_journal_xlsx():
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "journal.xlsx"
        write_journal_xlsx(_sample_journal_rows(), path)
        assert path.exists()
        ws = load_workbook(path).active
        assert ws.title == "Journal"
        headers = [c.value for c in ws[1] if c.value]
        assert headers[0] == "Entry #"
        assert "Description" in headers
        assert ws.cell(row=2, column=4).value == "Internal note: reclass Acme rent"


def _sample_bank_txns():
    return [
        {
            "tx_date": "2025-01-15",
            "bank_account": "BE68539007547034",
            "counterparty_name": "ACME",
            "entity_name": "Acme NV",
            "structured_comm": "",
            "free_comm": "invoice 42",
            "amount": Decimal("-500.00"),
            "currency": "EUR",
            "account_locked": True,
            "target_account": {"code": "6110", "label": "Entretien"},
            "doc_status": "Documented",
        }
    ]


class _GridItem:
    """Minimal stand-in for VatGridDetailItem."""

    def __init__(self):
        self.entry_date = "2025-01-15"
        self.document_date = "2025-01-10"
        self.supplier_or_customer = "ACME"
        self.document_number = "F-42"
        self.document_type = "purchase_invoice"
        self.vat_rate = Decimal("0.21")
        self.base_amount = Decimal("413.22")
        self.vat_amount = Decimal("86.78")
        self.grid_contribution = Decimal("413.22")


@pytest.mark.parametrize("marker", ["", "{}"])
def test_workbook_lists_the_not_filed_vat_marker(report_db, marker):
    """The VAT Submissions sheet lists the not-filed marker row
    (vat.submission_is_filed) as not filed, its grid cells blank rather than
    0, where the VAT Reconciliation sheet leaves its submitted net blank; a
    dated nil return is filed, with its zeros, on both sheets."""
    report_db.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2025, 1, '2025-04-18', ?)",
        ('{"54": "420.00", "71": "420.00"}',),
    )
    report_db.execute(
        "INSERT INTO vat_submissions "
        "(period_type, year, period, submission_date, grid_data, notes) "
        "VALUES ('quarter', 2025, 2, '', ?, 'no filing found')",
        (marker,),
    )
    report_db.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2025, 3, '2025-10-17', '{}')"
    )
    report_db.commit()
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "wb.xlsx"
        write_workbook_xlsx(report_db, path, 2025, company_name="Test")
        wb = load_workbook(path)
        ws = wb["VAT Submissions"]
        header = [c.value for c in ws[1]]
        filed, not_filed, nil = (
            dict(zip(header, r, strict=True)) for r in ws.iter_rows(min_row=2, values_only=True)
        )
        recon = {
            r[0]: r[1] for r in wb["VAT Reconciliation"].iter_rows(min_row=2, values_only=True)
        }
    assert (filed["Period"], filed["Status"], filed["Grid 54"], filed["Grid 71"]) == (
        1,
        "filed",
        420,
        420,
    )
    assert (not_filed["Period"], not_filed["Status"], not_filed["Notes"]) == (
        2,
        "not filed",
        "no filing found",
    )
    assert (not_filed["Grid 54"], not_filed["Grid 71"]) == (None, None)
    assert (nil["Period"], nil["Status"], nil["Grid 54"], nil["Grid 71"]) == (3, "filed", 0, 0)
    assert (recon["2025-Q1"], recon["2025-Q2"], recon["2025-Q3"]) == (420, None, 0)


@pytest.mark.parametrize("marker", ["", "{}"])
def test_workbook_reconciliation_leaves_unfiled_submitted_net_blank(report_db, marker):
    """A quarter never filed (the marker row, or no row at all) has no
    submitted net: the VAT Reconciliation sheet leaves it blank, not 0.00."""
    report_db.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2024, 4, '2025-01-20', ?)",
        ('{"71": "100.00"}',),
    )
    report_db.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2025, 1, '', ?)",
        (marker,),
    )
    report_db.commit()
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "wb.xlsx"
        write_workbook_xlsx(report_db, path, 2025, company_name="Test")
        ws = load_workbook(path)["VAT Reconciliation"]
        submitted = {r[0]: r[1] for r in ws.iter_rows(min_row=2, values_only=True)}
    assert submitted["2024-Q4"] == 100
    assert submitted["2025-Q1"] is None  # the marker row
    assert submitted["2025-Q2"] is None  # no row
