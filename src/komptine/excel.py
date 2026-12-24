"""Excel export for all reports using openpyxl."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, numbers
from openpyxl.utils import get_column_letter

from komptine.branding import display_name
from komptine.db import Connection, sql_money_sum
from komptine.vat import _normalize_grid_keys, parse_submission_grids, submission_is_filed


def _setup_sheet(
    ws, headers: list[str], money_cols: list[int] | None = None, header_row: int = 1
) -> None:
    """Apply standard formatting to a worksheet header row.

    *header_row* is 1 unless the sheet carries something above its table.
    """
    bold = Font(bold=True)
    for col_idx, header in enumerate(headers, 1):
        cell = ws.cell(row=header_row, column=col_idx, value=header)
        cell.font = bold

    # Freeze the header row, enable auto-filter on it
    ws.freeze_panes = f"A{header_row + 1}"
    ws.auto_filter.ref = f"A{header_row}:{get_column_letter(len(headers))}{header_row}"

    # Set money column format
    if money_cols:
        for col_idx in money_cols:
            ws.column_dimensions[
                get_column_letter(col_idx)
            ].number_format = numbers.FORMAT_NUMBER_COMMA_SEPARATED1


def _save_workbook(wb, output_path) -> None:
    """Save *wb*, with every formula-looking text stored as plain text.

    komptine writes no formula of its own.  A cell that starts with '=' holds data
    -- a counterparty name, a bank communication, an invoice field, written by
    a third party -- and openpyxl would store it as a live formula, run when
    the file is opened (every role's exports alike).
    It becomes a string cell, shown exactly as written.
    """
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
    wb.save(output_path)


def _write_money(ws, row: int, col: int, value: Decimal) -> None:
    """Write a Decimal value as a float for Excel formatting."""
    cell = ws.cell(row=row, column=col, value=float(value))
    cell.number_format = "#,##0.00"
    cell.alignment = Alignment(horizontal="right")


def _write_text(ws, row: int, col: int, value: str) -> None:
    """Write a text value, formatted as text (prevents Excel number interpretation)."""
    cell = ws.cell(row=row, column=col, value=value)
    cell.number_format = "@"


def write_trial_balance_xlsx(rows: list, output_path: Path) -> None:
    """Export trial balance to Excel."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Trial Balance"

    headers = [
        "Account",
        "Label",
        "Open Debit",
        "Open Credit",
        "Period Debit",
        "Period Credit",
        "Close Debit",
        "Close Credit",
    ]
    _setup_sheet(ws, headers, money_cols=[3, 4, 5, 6, 7, 8])

    for idx, r in enumerate(rows, 2):
        _write_text(ws, idx, 1, r.account_code)
        ws.cell(row=idx, column=2, value=r.account_label)
        _write_money(ws, idx, 3, r.opening_debit)
        _write_money(ws, idx, 4, r.opening_credit)
        _write_money(ws, idx, 5, r.period_debit)
        _write_money(ws, idx, 6, r.period_credit)
        _write_money(ws, idx, 7, r.closing_debit)
        _write_money(ws, idx, 8, r.closing_credit)

    # Totals row
    total_row = len(rows) + 2
    ws.cell(row=total_row, column=1, value="TOTAL").font = Font(bold=True)
    # Summed as Decimals, like every figure: adding the cells' floats can be a cent off.
    columns = (
        "opening_debit",
        "opening_credit",
        "period_debit",
        "period_credit",
        "closing_debit",
        "closing_credit",
    )
    for col_idx, name in enumerate(columns, 3):
        _write_money(ws, total_row, col_idx, sum((getattr(r, name) for r in rows), Decimal("0")))
        ws.cell(row=total_row, column=col_idx).font = Font(bold=True)

    _save_workbook(wb, output_path)


def write_pnl_xlsx(pnl, output_path: Path) -> None:
    """Export P&L report to Excel."""
    wb = Workbook()
    ws = wb.active
    ws.title = "P&L"

    headers = ["Account", "Label", "Amount"]
    _setup_sheet(ws, headers, money_cols=[3])

    for idx, r in enumerate(pnl.rows, 2):
        _write_text(ws, idx, 1, r.account_code)
        ws.cell(row=idx, column=2, value=r.account_label)
        _write_money(ws, idx, 3, r.amount)

    summary_row = len(pnl.rows) + 3
    bold = Font(bold=True)
    ws.cell(row=summary_row, column=2, value="Total Income").font = bold
    _write_money(ws, summary_row, 3, pnl.total_income)
    ws.cell(row=summary_row + 1, column=2, value="Total Expenses").font = bold
    _write_money(ws, summary_row + 1, 3, pnl.total_expenses)
    ws.cell(row=summary_row + 2, column=2, value="Result Before Tax Provision").font = bold
    _write_money(ws, summary_row + 2, 3, pnl.result_before_tax)
    offset = 3
    losses_used = sum((d.losses_consumed for d in pnl.tax_details), Decimal("0"))
    if losses_used > Decimal("0"):
        ws.cell(row=summary_row + offset, column=2, value="Fiscal Losses Applied").font = bold
        _write_money(ws, summary_row + offset, 3, -losses_used)
        offset += 1
    ws.cell(row=summary_row + offset, column=2, value="Tax Provision (fiscal)").font = bold
    _write_money(ws, summary_row + offset, 3, pnl.tax_provision)
    ws.cell(row=summary_row + offset + 1, column=2, value="Net Result").font = bold
    _write_money(ws, summary_row + offset + 1, 3, pnl.net_result)

    _save_workbook(wb, output_path)


def write_balance_sheet_xlsx(bs, output_path: Path) -> None:
    """Export balance sheet to Excel."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Balance Sheet"

    headers = ["Account", "Label", "Balance"]
    _setup_sheet(ws, headers, money_cols=[3])
    bold = Font(bold=True)

    row_idx = 2
    ws.cell(row=row_idx, column=1, value="ASSETS").font = bold
    row_idx += 1
    for r in bs.assets:
        _write_text(ws, row_idx, 1, r.account_code)
        ws.cell(row=row_idx, column=2, value=r.account_label)
        _write_money(ws, row_idx, 3, r.balance)
        if r.subrows:
            ws.cell(row=row_idx, column=2).font = bold
        row_idx += 1
        for sub in r.subrows or ():
            _write_text(ws, row_idx, 1, f"  {sub.account_code}")
            ws.cell(row=row_idx, column=2, value=f"  {sub.account_label}")
            _write_money(ws, row_idx, 3, sub.balance)
            row_idx += 1
    ws.cell(row=row_idx, column=2, value="TOTAL ASSETS").font = bold
    _write_money(ws, row_idx, 3, bs.total_assets)
    ws.cell(row=row_idx, column=3).font = bold

    row_idx += 2
    ws.cell(row=row_idx, column=1, value="LIABILITIES & EQUITY").font = bold
    row_idx += 1
    for r in bs.liabilities_equity:
        _write_text(ws, row_idx, 1, r.account_code)
        ws.cell(row=row_idx, column=2, value=r.account_label)
        _write_money(ws, row_idx, 3, r.balance)
        row_idx += 1
    ws.cell(row=row_idx, column=2, value="TOTAL LIABILITIES & EQUITY").font = bold
    _write_money(ws, row_idx, 3, bs.total_liabilities_equity)
    ws.cell(row=row_idx, column=3).font = bold

    _save_workbook(wb, output_path)


def _auto_width(ws) -> None:
    """Auto-fit column widths up to 60 chars."""
    for col_cells in ws.columns:
        col_letter = get_column_letter(col_cells[0].column)
        widest = 0
        for cell in col_cells:
            if cell.value is None:
                continue
            widest = max(widest, len(str(cell.value)))
        ws.column_dimensions[col_letter].width = min(max(widest + 2, 8), 60)


def _sheet_rows(
    wb: Workbook,
    title: str,
    headers: list[str],
    rows: list[list],
    money_cols: list[int] | None = None,
) -> None:
    """Helper: create a sheet, write headers + rows, set widths."""
    ws = wb.create_sheet(title[:31])
    _setup_sheet(ws, headers, money_cols=money_cols)
    money_set = set(money_cols or [])
    for r_idx, row in enumerate(rows, 2):
        for c_idx, val in enumerate(row, 1):
            if isinstance(val, Decimal):
                _write_money(ws, r_idx, c_idx, val)
                continue
            if c_idx in money_set and val not in (None, ""):
                try:
                    _write_money(ws, r_idx, c_idx, Decimal(str(val)))
                    continue
                except Exception:
                    pass
            ws.cell(row=r_idx, column=c_idx, value=val if val is not None else "")
    _auto_width(ws)


def write_workbook_xlsx(
    conn: Connection,
    output_path: Path,
    year: int,
    company_name: str = "",
) -> dict:
    """Export a comprehensive multi-sheet workbook for accountant handoff.

    One workbook with 15 sheets: summary, trial balance, P&L, balance sheet,
    journal, documents, bank, allocations, fixed assets, depreciation schedule,
    VAT reconciliation, VAT submissions, counterparty rules, accounts, entry
    deletions, unmatched.  Returns a dict of per-sheet row counts.
    """
    from komptine.fixed_assets import (
        depreciation_schedule,
        list_assets,
    )
    from komptine.reports import (
        filed_balance_sheet,
        profit_and_loss,
        trial_balance,
        unmatched_report,
    )
    from komptine.vat import reconciliation_summary

    from_date = f"{year}-01-01"
    to_date = f"{year}-12-31"
    as_of = to_date

    wb = Workbook()
    # Drop the default blank sheet
    default_ws = wb.active
    wb.remove(default_ws)
    counts: dict[str, int] = {}

    def _add_sheet(title, headers, rows, money_cols=None):
        _sheet_rows(wb, title, headers, rows, money_cols=money_cols)

    # ----- 1. Summary
    ws = wb.create_sheet("Summary")
    fields = [
        ("Company", company_name or display_name()),
        ("Year", year),
        ("As of", to_date),
        ("Generated at", datetime.now().isoformat(timespec="seconds")),
        ("Source", f"{display_name()} operational ledger"),
    ]
    for i, (label, value) in enumerate(fields):
        row = i + 1
        ws.cell(row=row, column=1, value=label).font = Font(bold=True)
        ws.cell(row=row, column=2, value=value)
    _auto_width(ws)
    counts["Summary"] = len(fields)

    # ----- 2. Trial balance
    tb = trial_balance(conn, from_date=from_date, to_date=to_date)
    _add_sheet(
        "Trial Balance",
        ["Account", "Label", "Open D", "Open C", "Period D", "Period C", "Close D", "Close C"],
        [
            [
                r.account_code,
                r.account_label,
                r.opening_debit,
                r.opening_credit,
                r.period_debit,
                r.period_credit,
                r.closing_debit,
                r.closing_credit,
            ]
            for r in tb
        ],
        money_cols=[3, 4, 5, 6, 7, 8],
    )
    counts["Trial Balance"] = len(tb)

    # ----- 3. P&L
    pnl = profit_and_loss(conn, from_date, to_date)
    _add_sheet(
        "P&L",
        ["Account", "Label", "Amount"],
        [[r.account_code, r.account_label, r.amount] for r in pnl.rows]
        + [
            ["", "TOTAL INCOME", pnl.total_income],
            ["", "TOTAL EXPENSES", pnl.total_expenses],
            ["", "RESULT BEFORE TAX PROVISION", pnl.result_before_tax],
            ["", "TAX PROVISION", pnl.tax_provision],
            ["", "NET RESULT", pnl.net_result],
        ],
        money_cols=[3],
    )
    counts["P&L"] = len(pnl.rows) + 5

    # ----- 4. Balance sheet
    bs = filed_balance_sheet(conn, as_of)
    bs_rows: list[list] = [["ASSETS", "", ""]]
    for r in bs.assets:
        bs_rows.append([r.account_code, r.account_label, r.balance])
        for sub in r.subrows or ():
            bs_rows.append([f"  {sub.account_code}", f"  {sub.account_label}", sub.balance])
    bs_rows.append(["", "TOTAL ASSETS", bs.total_assets])
    bs_rows.append(["", "", ""])
    bs_rows.append(["LIAB. & EQUITY", "", ""])
    for r in bs.liabilities_equity:
        bs_rows.append([r.account_code, r.account_label, r.balance])
    bs_rows.append(["", "TOTAL LIAB & EQUITY", bs.total_liabilities_equity])
    _add_sheet(
        "Balance Sheet",
        ["Account", "Label", "Balance"],
        bs_rows,
        money_cols=[3],
    )
    counts["Balance Sheet"] = len(bs_rows)

    # ----- 5. Journal entries (one row per line, joined with the header)
    je_rows = _journal_rows(conn, from_date, to_date)
    _add_sheet(
        "Journal",
        [
            "Entry #",
            "Date",
            "Code",
            "Description",
            "Bank tx",
            "Account",
            "Debit",
            "Credit",
            "Line description",
            "Document",
        ],
        [
            [
                r["id"],
                r["entry_date"],
                r["journal_code"],
                r["description"],
                r["bank_transaction_id"] or "",
                r["account_code"] or "",
                Decimal(str(r["debit"] or "0")),
                Decimal(str(r["credit"] or "0")),
                r["line_desc"] or "",
                ", ".join(d[:16] for d in r["document_ids"]),
            ]
            for r in je_rows
        ],
        money_cols=[7, 8],
    )
    counts["Journal"] = len(je_rows)

    # ----- 6. Documents
    doc_rows = conn.execute(
        "SELECT id, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, structured_comm, payment_reference, duplicate_of, source_file, "
        "document_date_extracted "
        "FROM documents WHERE is_void = 0 "
        "AND document_date >= ? AND document_date <= ? "
        "ORDER BY document_date, id",
        (from_date, to_date),
    ).fetchall()
    _add_sheet(
        "Documents",
        [
            "ID",
            "Type",
            "Supplier/Customer",
            "Doc #",
            "Date",
            "Excl VAT",
            "VAT",
            "Incl VAT",
            "Currency",
            "Struct comm",
            "Payment ref",
            "Duplicate of",
            "Source file",
            "Date extracted",
        ],
        [
            [
                (r["id"] or "")[:16],
                r["document_type"],
                r["supplier_or_customer"],
                r["document_number"],
                r["document_date"],
                Decimal(str(r["amount_excl_vat"] or "0")),
                Decimal(str(r["vat_amount"] or "0")),
                Decimal(str(r["amount_incl_vat"] or "0")),
                r["currency"],
                r["structured_comm"] or "",
                r["payment_reference"] or "",
                (r["duplicate_of"] or "")[:16],
                r["source_file"] or "",
                r["document_date_extracted"] or "",
            ]
            for r in doc_rows
        ],
        money_cols=[6, 7, 8],
    )
    counts["Documents"] = len(doc_rows)

    # ----- 7. Bank transactions
    bank_rows = conn.execute(
        "SELECT bt.id, bt.tx_date, bt.booking_date, bt.bank_account, "
        "bt.amount, bt.currency, bt.counterparty_name, "
        "bt.counterparty_account, bt.structured_comm, bt.free_comm, "
        "bt.bank_ref, "
        "COALESCE(agg.alloc_total, 0) AS alloc_total "
        "FROM bank_transactions bt "
        "LEFT JOIN ("
        f"  SELECT bank_transaction_id, {sql_money_sum('allocated_amount')} AS alloc_total "
        "  FROM allocations GROUP BY bank_transaction_id"
        ") agg ON agg.bank_transaction_id = bt.id "
        "WHERE bt.tx_date >= ? AND bt.tx_date <= ? "
        "ORDER BY bt.tx_date, bt.id",
        (from_date, to_date),
    ).fetchall()
    bank_headers = [
        "Tx #",
        "Date",
        "Booking date",
        "Account",
        "Amount",
        "Currency",
        "Counterparty",
        "Counterparty IBAN",
        "Struct comm",
        "Free comm",
        "Bank ref",
        "Documented",
    ]
    bank_data = []
    for r in bank_rows:
        row = [
            r["id"],
            r["tx_date"],
            r["booking_date"],
            r["bank_account"],
            Decimal(str(r["amount"] or "0")),
            r["currency"],
            r["counterparty_name"] or "",
            r["counterparty_account"] or "",
            r["structured_comm"] or "",
            r["free_comm"] or "",
            r["bank_ref"] or "",
        ]
        row.append(
            "yes" if Decimal(str(r["alloc_total"])) >= abs(Decimal(str(r["amount"] or "0"))) else ""
        )
        bank_data.append(row)
    _add_sheet("Bank", bank_headers, bank_data, money_cols=[5])
    counts["Bank"] = len(bank_rows)

    # ----- 8. Allocations
    alloc_rows = conn.execute(
        "SELECT a.bank_transaction_id, a.document_id, a.allocated_amount, "
        "a.journal_entry_id, d.supplier_or_customer, d.document_number, "
        "t.tx_date "
        "FROM allocations a "
        "LEFT JOIN documents d ON d.id = a.document_id "
        "LEFT JOIN bank_transactions t ON t.id = a.bank_transaction_id "
        "WHERE t.tx_date >= ? AND t.tx_date <= ? "
        "ORDER BY t.tx_date, a.id",
        (from_date, to_date),
    ).fetchall()
    _add_sheet(
        "Allocations",
        ["Bank tx #", "Tx date", "Document", "Doc #", "Supplier/Customer", "Documented", "Entry #"],
        [
            [
                r["bank_transaction_id"],
                r["tx_date"],
                (r["document_id"] or "")[:16],
                r["document_number"] or "",
                r["supplier_or_customer"] or "",
                Decimal(str(r["allocated_amount"] or "0")),
                r["journal_entry_id"] or "",
            ]
            for r in alloc_rows
        ],
        money_cols=[6],
    )
    counts["Allocations"] = len(alloc_rows)

    # ----- 9. Fixed assets (register) + depreciation schedule
    assets = list_assets(conn)
    asset_headers = [
        "ID",
        "Label",
        "Acquired",
        "Cost (gross)",
        "Recoverable VAT",
        "Cost (net)",
        "Life (y)",
        "Residual",
        "Method",
        "Asset acct",
        "Deprec acct",
        "Accum acct",
        "Notes",
    ]
    asset_data = []
    for a in assets:
        row = [
            a.id,
            a.label,
            a.acquisition_date,
            a.acquisition_cost,
            a.recoverable_vat,
            a.net_acquisition_cost,
            a.useful_life_years,
            a.residual_value,
            a.method,
            a.asset_account,
            a.depreciation_account,
            a.accumulated_account,
            a.notes or "",
        ]
        asset_data.append(row)
    _add_sheet("Fixed Assets", asset_headers, asset_data, money_cols=[4, 5, 6, 8])
    counts["Fixed Assets"] = len(assets)

    sched_rows: list[list] = [
        [a.id, a.label, s.year, s.annual_depreciation, s.accumulated, s.net_book_value]
        for a in assets
        for s in depreciation_schedule(a)
    ]
    _add_sheet(
        "Depreciation Schedule",
        ["Asset #", "Label", "Year", "Annual", "Accumulated", "Net book value"],
        sched_rows,
        money_cols=[4, 5, 6],
    )
    counts["Depreciation Schedule"] = len(sched_rows)

    # ----- 10. VAT reconciliation
    recon = reconciliation_summary(conn)
    _add_sheet(
        "VAT Reconciliation",
        [
            "Period",
            "Submitted net",
            "Computed net",
            "Δ period",
            "Cum submitted",
            "Cum computed",
            "Cum Δ",
        ],
        [
            [
                f"{r.year}-Q{r.period}",
                r.submitted_net if r.submitted_net is not None else "",
                r.computed_net,
                r.period_delta if r.period_delta is not None else "",
                r.cumulative_submitted,
                r.cumulative_computed,
                r.cumulative_delta,
            ]
            for r in recon
        ],
        money_cols=[2, 3, 4, 5, 6, 7],
    )
    counts["VAT Reconciliation"] = len(recon)

    # ----- 11. VAT submissions (filed grid details).  A row
    # that is not filed (vat.submission_is_filed: the not-filed marker) says so and
    # leaves its grid cells blank, never 0 — as the reconciliation's submitted net does.
    sub_rows = conn.execute(
        "SELECT year, period, period_type, submission_date, grid_data, "
        "amount_due, reference, notes "
        "FROM vat_submissions ORDER BY year, period"
    ).fetchall()
    all_grids: set[str] = set()
    decoded = []
    for r in sub_rows:
        filed = submission_is_filed(r["grid_data"], submission_date=r["submission_date"])
        grids = _normalize_grid_keys(parse_submission_grids(r["grid_data"]))
        all_grids.update(grids.keys())
        decoded.append((r, filed, grids))
    grid_cols = sorted(all_grids, key=lambda g: (len(g), g))
    headers = ["Year", "Period", "Type", "Status", "Submission date", "Reference", "Notes"]
    headers += [f"Grid {g}" for g in grid_cols]
    money_cols = list(range(8, 8 + len(grid_cols)))
    sub_data_rows = []
    for r, filed, grids in decoded:
        row = [
            r["year"],
            r["period"],
            r["period_type"],
            "filed" if filed else "not filed",
            r["submission_date"],
            r["reference"] or "",
            r["notes"] or "",
        ]
        for g in grid_cols:
            row.append(Decimal(grids.get(g, "0")) if filed else "")
        sub_data_rows.append(row)
    _add_sheet("VAT Submissions", headers, sub_data_rows, money_cols=money_cols)
    counts["VAT Submissions"] = len(sub_rows)

    # ----- 12. Counterparty rules
    rule_rows = conn.execute(
        "SELECT cr.id, e.name AS entity_name, cr.default_account_code, cr.description "
        "FROM counterparty_rules cr "
        "JOIN entities e ON e.id = cr.entity_id "
        "ORDER BY cr.id"
    ).fetchall()
    _add_sheet(
        "Rules",
        ["ID", "Entity", "Default account", "Description"],
        [
            [r["id"], r["entity_name"], r["default_account_code"], r["description"] or ""]
            for r in rule_rows
        ],
    )
    counts["Rules"] = len(rule_rows)

    # ----- 13. Accounts (chart)
    acct_rows = conn.execute(
        "SELECT code, label, account_type, parent_code, is_active FROM accounts ORDER BY code"
    ).fetchall()
    _add_sheet(
        "Accounts",
        ["Code", "Label", "Type", "Parent", "Active"],
        [
            [
                r["code"],
                r["label"],
                r["account_type"],
                r["parent_code"] or "",
                "yes" if r["is_active"] else "no",
            ]
            for r in acct_rows
        ],
    )
    counts["Accounts"] = len(acct_rows)

    # ----- 14. Entry deletions (the audit trail of deleted entries)
    del_rows = conn.execute(
        "SELECT original_entry_id, entry_date, journal_code, description, "
        "bank_transaction_id, reason, deleted_at, lines_json "
        "FROM entry_deletions "
        "ORDER BY deleted_at DESC"
    ).fetchall()
    _add_sheet(
        "Entry Deletions",
        [
            "Original #",
            "Date",
            "Code",
            "Description",
            "Bank tx",
            "Reason",
            "Deleted at",
            "Lines (JSON)",
        ],
        [
            [
                r["original_entry_id"],
                r["entry_date"],
                r["journal_code"],
                r["description"],
                r["bank_transaction_id"] or "",
                r["reason"],
                r["deleted_at"],
                r["lines_json"],
            ]
            for r in del_rows
        ],
    )
    counts["Entry Deletions"] = len(del_rows)

    # ----- 15. Unmatched items
    unmatched = unmatched_report(conn)
    un_rows = []
    for tx in unmatched.unmatched_bank_txns:
        un_rows.append(
            [
                "bank",
                tx["id"],
                tx["tx_date"],
                tx["counterparty_name"] or "",
                Decimal(str(tx["amount"])),
            ]
        )
    for d in unmatched.unmatched_documents:
        un_rows.append(
            [
                "doc",
                d["id"][:16],
                d["document_date"],
                d["supplier_or_customer"],
                Decimal(str(d["amount_incl_vat"])),
            ]
        )
    _add_sheet(
        "Unmatched",
        ["Kind", "ID", "Date", "Counterparty/Supplier", "Amount"],
        un_rows,
        money_cols=[5],
    )
    counts["Unmatched"] = len(un_rows)

    _save_workbook(wb, output_path)
    return counts


_LEDGER_CCY_HEADERS = ["Ccy", "Original amount", "Original ccy"]


def _ledger_needs_ccy_columns(rows: list, reconciliation) -> bool:
    """True when a ledger sheet must carry per-row currency columns.

    Any row whose amounts are non-EUR (``amount_currency``) or that carries a
    native original (``original_currency``), or an account with a position
    reconciliation, needs the columns; a pure-EUR ledger keeps the historical
    layout byte-for-byte.
    """
    if reconciliation is not None:
        return True
    return any(r.original_currency or r.amount_currency for r in rows)


def _ledger_row_ccy_cells(ws, idx: int, col: int, r) -> None:
    """Write the Ccy / Original amount / Original ccy cells for a ledger row.

    The original amount is written as text to preserve the exact native
    quantity (BTC quantities have more precision than money cells carry).
    """
    ws.cell(row=idx, column=col, value=r.amount_currency or "EUR")
    if r.original_currency and r.original_currency != "EUR" and r.original_amount is not None:
        ws.cell(row=idx, column=col + 1, value=str(r.original_amount))
        ws.cell(row=idx, column=col + 2, value=r.original_currency)


def _ledger_reconciliation_cells(
    ws,
    idx: int,
    reconciliation,
    *,
    date_col: int,
    desc_col: int,
    balance_col: int,
    ccy_col: int,
) -> int:
    """Append the EUR position-carrying reconciliation rows.

    One row per position lot (EUR carrying in the Balance column, marked EUR
    in the Ccy column, native quantity in the Original columns) plus a signed
    total equal to the account's balance-sheet line.  Returns the next row
    index.
    """
    for d in reconciliation.details:
        ws.cell(row=idx, column=date_col, value=reconciliation.as_of_date)
        ws.cell(row=idx, column=date_col + 1, value="POS")
        ws.cell(
            row=idx,
            column=desc_col,
            value=(f"Valeur comptable EUR — {d.description} (position #{d.position_id})"),
        )
        _write_money(ws, idx, balance_col, d.carrying_value_eur)
        ws.cell(row=idx, column=ccy_col, value="EUR")
        ws.cell(row=idx, column=ccy_col + 1, value=str(d.quantity))
        ws.cell(row=idx, column=ccy_col + 2, value=d.currency)
        idx += 1
    ws.cell(row=idx, column=date_col, value=reconciliation.as_of_date)
    ws.cell(row=idx, column=date_col + 1, value="POS")
    cell = ws.cell(
        row=idx, column=desc_col, value="Valeur au bilan (EUR, signée débit +) — positions"
    )
    cell.font = Font(bold=True)
    _write_money(ws, idx, balance_col, reconciliation.signed_eur)
    ws.cell(row=idx, column=ccy_col, value="EUR")
    return idx + 1


def _document_cell(row) -> str:
    """Render a ledger row's supporting documents into one cell.

    A posting settling several invoices is one row carrying several documents, so the cell lists
    them rather than the sheet repeating the posting once per document.
    """
    ids = row.document_ids or ((row.document_id,) if row.document_id else ())
    return ", ".join(doc_id[:12] for doc_id in ids)


def write_ledger_xlsx(
    rows: list,
    account_code: str,
    output_path: Path,
    reconciliation=None,
) -> None:
    """Export account ledger to Excel.

    Non-EUR-touched ledgers gain Ccy / Original columns so no euro-implied
    column ever carries a native quantity, and a position-carried account
    appends its EUR carrying reconciliation; a pure-EUR ledger
    keeps the historical layout.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = f"Ledger {account_code}"[:31]

    headers = [
        "Date",
        "Journal",
        "Entry #",
        "Description",
        "Document",
        "Debit",
        "Credit",
        "Balance",
    ]
    with_ccy = _ledger_needs_ccy_columns(rows, reconciliation)
    if with_ccy:
        headers = headers + _LEDGER_CCY_HEADERS
    _setup_sheet(ws, headers, money_cols=[6, 7, 8])

    idx = 2
    for r in rows:
        ws.cell(row=idx, column=1, value=r.entry_date)
        ws.cell(row=idx, column=2, value=r.journal_code)
        ws.cell(row=idx, column=3, value=r.entry_id)
        desc = r.description
        ws.cell(row=idx, column=4, value=desc or "")
        ws.cell(row=idx, column=5, value=_document_cell(r))
        _write_money(ws, idx, 6, r.debit)
        _write_money(ws, idx, 7, r.credit)
        _write_money(ws, idx, 8, r.balance)
        if with_ccy:
            _ledger_row_ccy_cells(ws, idx, 9, r)
        idx += 1
    if reconciliation is not None:
        idx = _ledger_reconciliation_cells(
            ws,
            idx,
            reconciliation,
            date_col=1,
            desc_col=4,
            balance_col=8,
            ccy_col=9,
        )

    _save_workbook(wb, output_path)


def write_general_ledger_xlsx(blocks: list, output_path: Path) -> None:
    """Export the general ledger (every account with activity) to Excel.

    *blocks* is a list of ``(account_code, account_label, rows)`` or
    ``(account_code, account_label, rows, reconciliation)`` tuples, one per
    account, where each row is a :class:`reports.LedgerRow` (the same rows the
    per-account ledger page/export uses) and *reconciliation* an optional
    :class:`reports.LedgerPositionReconciliation` (position-carried B/S
    accounts).  The flat sheet carries an Account + Label column
    on every line plus a per-account running Balance.  Non-EUR-touched exports
    gain Ccy / Original columns; a pure-EUR export keeps the historical
    layout.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "General ledger"

    norm_blocks = [(b[0], b[1], b[2], b[3] if len(b) > 3 else None) for b in blocks]

    headers = [
        "Account",
        "Label",
        "Date",
        "Journal",
        "Entry #",
        "Description",
        "Document",
        "Debit",
        "Credit",
        "Balance",
    ]
    with_ccy = any(_ledger_needs_ccy_columns(rows, recon) for _, _, rows, recon in norm_blocks)
    if with_ccy:
        headers = headers + _LEDGER_CCY_HEADERS
    _setup_sheet(ws, headers, money_cols=[8, 9, 10])

    idx = 2
    for account_code, account_label, rows, recon in norm_blocks:
        for r in rows:
            ws.cell(row=idx, column=1, value=account_code)
            ws.cell(row=idx, column=2, value=account_label or "")
            ws.cell(row=idx, column=3, value=r.entry_date)
            ws.cell(row=idx, column=4, value=r.journal_code)
            ws.cell(row=idx, column=5, value=r.entry_id)
            desc = r.description
            ws.cell(row=idx, column=6, value=desc or "")
            ws.cell(row=idx, column=7, value=_document_cell(r))
            _write_money(ws, idx, 8, r.debit)
            _write_money(ws, idx, 9, r.credit)
            _write_money(ws, idx, 10, r.balance)
            if with_ccy:
                _ledger_row_ccy_cells(ws, idx, 11, r)
            idx += 1
        if recon is not None:
            start = idx
            idx = _ledger_reconciliation_cells(
                ws,
                idx,
                recon,
                date_col=3,
                desc_col=6,
                balance_col=10,
                ccy_col=11,
            )
            for ridx in range(start, idx):
                ws.cell(row=ridx, column=1, value=account_code)
                ws.cell(row=ridx, column=2, value=account_label or "")

    _save_workbook(wb, output_path)


def _journal_rows(conn, from_date: str, to_date: str, journal_code: str | None = None) -> list:
    """Journal postings for the window, one row per line, with its documents.

    The supporting documents are resolved through ``journal.line_documents``
    instead of joined onto the row query: joining ``allocations`` repeated each
    line once per allocated document, so a transaction settling three invoices
    printed every one of its lines three times.

    Appends the same fixed-asset depreciation shortfall atoms (``AMO``) the
    journal web page shows, so the Excel export matches the display:

    - ``journal_code is None`` — posted lines + AMO atoms
    - ``journal_code == "OD"`` — posted OD lines + AMO atoms (dashboard OD filter)
    - ``journal_code == "AMO"`` — AMO atoms only
    - any other code — posted lines of that code only (no AMO)
    """
    from komptine.fixed_assets import DERIVED_DEPRECIATION_JOURNAL, derived_depreciation_atoms
    from komptine.journal import line_documents

    rows: list = []
    amo = DERIVED_DEPRECIATION_JOURNAL
    include_derived = journal_code is None or journal_code in (amo, "OD")
    include_posted = journal_code != amo
    posted_filter = None if journal_code in (None, amo) else journal_code

    if include_posted:
        query = (
            "SELECT je.id, je.entry_date, je.journal_code, je.description, "
            "je.bank_transaction_id, jel.id AS line_id, "
            "jel.account_code, jel.debit, jel.credit, "
            "jel.original_currency, jel.original_amount, "
            "jel.description AS line_desc "
            "FROM journal_entries je "
            "LEFT JOIN journal_entry_lines jel ON jel.entry_id = je.id "
            "WHERE je.entry_date >= ? AND je.entry_date <= ?"
        )
        params: list = [from_date, to_date]
        if posted_filter:
            query += " AND je.journal_code = ?"
            params.append(posted_filter)
        query += " ORDER BY je.entry_date, je.id, jel.id"

        raw = conn.execute(query, params).fetchall()
        docs_by_line = line_documents(conn, [r["id"] for r in raw])
        for r in raw:
            row = dict(r)
            row["document_ids"] = docs_by_line.get(r["line_id"], ())
            rows.append(row)

    if include_derived:
        for atom in derived_depreciation_atoms(conn, from_date, to_date):
            rows.append(
                {
                    "id": None,
                    "entry_date": atom.entry_date,
                    "journal_code": atom.journal_code,
                    "description": atom.description,
                    "bank_transaction_id": None,
                    "line_id": None,
                    "account_code": atom.account_code,
                    "debit": str(atom.debit),
                    "credit": str(atom.credit),
                    "original_currency": None,
                    "original_amount": None,
                    "line_desc": None,
                    "document_ids": (),
                    "source": atom.source,
                }
            )

    rows.sort(
        key=lambda r: (
            r["entry_date"] or "",
            r["id"] is None,  # synthetic after posted on the same date
            r["id"] or 0,
            r.get("line_id") or 0,
        )
    )
    return rows


def write_journal_xlsx(rows: list, output_path: Path) -> None:
    """Export journal entries (one row per posting line) to Excel.

    Each row in *rows* is a mapping with keys: ``id``, ``entry_date``,
    ``journal_code``, ``description``,
    ``bank_transaction_id``, ``account_code``, ``debit``, ``credit``,
    ``line_desc``, ``document_ids`` (the supporting documents for that line),
    and optionally ``original_currency`` / ``original_amount``.  When any line
    is non-EUR the sheet gains a Ccy column labelling what the Debit/Credit
    cells are denominated in (the journal is the posted record — native
    amounts, never converted); a pure-EUR journal keeps the
    historical layout.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "Journal"

    def _ccy(r) -> str | None:
        try:
            return r["original_currency"]
        except (KeyError, IndexError):
            return None

    with_ccy = any(_ccy(r) for r in rows)
    headers = [
        "Entry #",
        "Date",
        "Code",
        "Description",
        "Bank tx",
        "Account",
        "Debit",
        "Credit",
        *(["Ccy"] if with_ccy else []),
        "Line description",
        "Document",
    ]
    _setup_sheet(ws, headers, money_cols=[7, 8])

    shift = 1 if with_ccy else 0
    for idx, r in enumerate(rows, 2):
        ws.cell(row=idx, column=1, value=r["id"])
        ws.cell(row=idx, column=2, value=r["entry_date"])
        ws.cell(row=idx, column=3, value=r["journal_code"])
        desc = r["description"]
        ws.cell(row=idx, column=4, value=desc or "")
        ws.cell(row=idx, column=5, value=r["bank_transaction_id"] or "")
        ws.cell(row=idx, column=6, value=r["account_code"] or "")
        _write_money(ws, idx, 7, Decimal(str(r["debit"] or "0")))
        _write_money(ws, idx, 8, Decimal(str(r["credit"] or "0")))
        if with_ccy:
            ws.cell(row=idx, column=9, value=_ccy(r) or "EUR")
        ws.cell(row=idx, column=9 + shift, value=r["line_desc"] or "")
        ws.cell(
            row=idx,
            column=10 + shift,
            value=", ".join(d[:16] for d in r["document_ids"]),
        )

    _save_workbook(wb, output_path)


def write_bank_xlsx(transactions: list[dict], output_path: Path) -> None:
    """Export bank transactions with attribution to Excel.

    Each dict in *transactions* must have keys: tx_date, bank_account,
    counterparty_name, structured_comm, free_comm, amount, currency,
    doc_status, target_account (dict with code/label or None).
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "Bank Transactions"

    headers = [
        "Date",
        "Bank Account",
        "Counterparty",
        "Entity",
        "Communication",
        "Amount",
        "Currency",
        "Account Code",
        "Account Label",
    ]
    headers += ["Status", "Locked"]
    _setup_sheet(ws, headers, money_cols=[6])

    for idx, tx in enumerate(transactions, 2):
        ws.cell(row=idx, column=1, value=tx["tx_date"])
        _write_text(ws, idx, 2, tx["bank_account"])
        ws.cell(row=idx, column=3, value=tx.get("counterparty_name") or "")
        ws.cell(row=idx, column=4, value=tx.get("entity_name") or "")
        comm = tx.get("structured_comm") or tx.get("free_comm") or ""
        ws.cell(row=idx, column=5, value=comm)
        _write_money(ws, idx, 6, tx["amount"])
        ws.cell(row=idx, column=7, value=tx.get("currency", "EUR"))
        target = tx.get("target_account")
        ws.cell(row=idx, column=8, value=target["code"] if target else "")
        ws.cell(row=idx, column=9, value=target["label"] if target else "")
        status = tx.get("doc_status", "Undocumented")
        ws.cell(row=idx, column=10, value=status)
        ws.cell(row=idx, column=11, value="Yes" if tx.get("account_locked") else "")

    for col_idx in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = max(
            len(headers[col_idx - 1]) + 4, 14
        )

    _save_workbook(wb, output_path)


def write_vat_grid_detail_xlsx(items: list, grid: str, output_path: Path) -> None:
    """Export the contributing items for a single VAT grid code to Excel.

    Each item is a ``VatGridDetailItem`` with attributes: entry_date,
    document_date, supplier_or_customer, document_number, document_type,
    vat_rate, base_amount, vat_amount, grid_contribution.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = f"Grid {grid}"

    headers = [
        "Entry Date",
        "Doc Date",
        "Counterparty",
        "Document #",
        "Type",
        "VAT Rate",
        "Base (excl.)",
        "VAT",
        f"Grid {grid}",
    ]
    _setup_sheet(ws, headers, money_cols=[7, 8, 9])

    for idx, item in enumerate(items, 2):
        ws.cell(row=idx, column=1, value=item.entry_date)
        ws.cell(row=idx, column=2, value=item.document_date)
        ws.cell(row=idx, column=3, value=item.supplier_or_customer or "")
        _write_text(ws, idx, 4, item.document_number or "")
        ws.cell(row=idx, column=5, value=item.document_type or "")
        rate_cell = ws.cell(row=idx, column=6, value=float(item.vat_rate))
        rate_cell.number_format = "0%"
        _write_money(ws, idx, 7, item.base_amount)
        _write_money(ws, idx, 8, item.vat_amount)
        _write_money(ws, idx, 9, item.grid_contribution)

    # Total row
    total_row = len(items) + 2
    total_cell = ws.cell(row=total_row, column=5, value="Total")
    total_cell.font = Font(bold=True)
    total = sum((item.grid_contribution for item in items), Decimal("0"))
    _write_money(ws, total_row, 9, total)
    ws.cell(row=total_row, column=9).font = Font(bold=True)

    for col_idx in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = max(
            len(headers[col_idx - 1]) + 4, 14
        )

    _save_workbook(wb, output_path)


def write_coverage_xlsx(
    tx_gaps: list[dict],
    doc_gaps: list[dict],
    na_txs: list[dict],
    exempt_accounts: list[dict],
    output_path: Path,
) -> None:
    """Export the standing document-coverage page to Excel (3 sheets).

    Sheet 1 (TX Gaps): booked bank transactions still needing a document —
    dicts from the bank-dashboard enrichment (tx_date, bank_account,
    counterparty_name, amount, currency, target_account, doc_status).
    Sheet 2 (Doc Gaps): invoices with an unallocated remainder — dicts with
    document_date, supplier_or_customer, document_type, amount_incl_vat,
    allocated, remaining, currency, status.
    Sheet 3 (NA Registry): per-tx doc_not_required overrides and account-level
    doc_required = 0 exemptions with activity, each with its latest audit-log
    justification (``audit`` dict with username/created_at/reason, or None).

    Denied to the read-only 'fiscaliste' role, like the page.
    """
    wb = Workbook()

    # Sheet 1: TX-side gaps
    ws = wb.active
    ws.title = "TX Gaps"
    headers = [
        "Date",
        "Tx ID",
        "Bank Account",
        "Counterparty",
        "Amount",
        "Currency",
        "Account Code",
        "Account Label",
        "Status",
    ]
    _setup_sheet(ws, headers, money_cols=[5])
    for idx, tx in enumerate(tx_gaps, 2):
        ws.cell(row=idx, column=1, value=tx["tx_date"])
        ws.cell(row=idx, column=2, value=tx["id"])
        _write_text(ws, idx, 3, tx["bank_account"])
        ws.cell(row=idx, column=4, value=tx["counterparty_name"] or "")
        _write_money(ws, idx, 5, tx["amount"])
        ws.cell(row=idx, column=6, value=tx["currency"])
        target = tx["target_account"]
        _write_text(ws, idx, 7, target["code"] if target else "")
        ws.cell(row=idx, column=8, value=target["label"] if target else "")
        ws.cell(row=idx, column=9, value=tx["doc_status"])
    for col_idx in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = max(
            len(headers[col_idx - 1]) + 4, 14
        )

    # Sheet 2: Doc-side gaps
    ws = wb.create_sheet("Doc Gaps")
    headers = [
        "Date",
        "Document ID",
        "Supplier / Customer",
        "Type",
        "Amount incl. VAT",
        "Allocated",
        "Remaining",
        "Currency",
        "Status",
    ]
    _setup_sheet(ws, headers, money_cols=[5, 6, 7])
    for idx, d in enumerate(doc_gaps, 2):
        ws.cell(row=idx, column=1, value=d["document_date"])
        _write_text(ws, idx, 2, d["id"])
        ws.cell(row=idx, column=3, value=d["supplier_or_customer"] or "")
        ws.cell(row=idx, column=4, value=d["document_type"] or "")
        _write_money(ws, idx, 5, d["amount_incl_vat"])
        _write_money(ws, idx, 6, d["allocated"])
        _write_money(ws, idx, 7, d["remaining"])
        ws.cell(row=idx, column=8, value=d["currency"])
        ws.cell(row=idx, column=9, value=d["status"])
    for col_idx in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = max(
            len(headers[col_idx - 1]) + 4, 14
        )

    # Sheet 3: N/A registry (per-tx overrides + account-level exemptions)
    ws = wb.create_sheet("NA Registry")
    headers = [
        "Kind",
        "Date",
        "Reference",
        "Counterparty / Label",
        "Account",
        "Amount",
        "Tx Count",
        "Flagged By",
        "Flagged At",
        "Reason",
    ]
    _setup_sheet(ws, headers, money_cols=[6])

    def _audit_cells(row_idx: int, audit: dict | None) -> None:
        ws.cell(row=row_idx, column=8, value=audit["username"] if audit else "")
        ws.cell(row=row_idx, column=9, value=audit["created_at"] if audit else "")
        ws.cell(row=row_idx, column=10, value=(audit["reason"] if audit else None) or "")

    row_idx = 2
    for tx in na_txs:
        ws.cell(row=row_idx, column=1, value="transaction")
        ws.cell(row=row_idx, column=2, value=tx["tx_date"])
        ws.cell(row=row_idx, column=3, value=tx["id"])
        ws.cell(row=row_idx, column=4, value=tx["counterparty_name"] or "")
        target = tx["target_account"]
        _write_text(ws, row_idx, 5, target["code"] if target else "")
        _write_money(ws, row_idx, 6, tx["amount"])
        ws.cell(row=row_idx, column=7, value=1)
        _audit_cells(row_idx, tx["audit"])
        row_idx += 1
    for acc in exempt_accounts:
        ws.cell(row=row_idx, column=1, value="account")
        _write_text(ws, row_idx, 3, acc["code"])
        ws.cell(row=row_idx, column=4, value=acc["label"] or "")
        _write_text(ws, row_idx, 5, acc["code"])
        _write_money(ws, row_idx, 6, acc["total_abs"])
        ws.cell(row=row_idx, column=7, value=acc["tx_count"])
        _audit_cells(row_idx, acc["audit"])
        row_idx += 1
    for col_idx in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = max(
            len(headers[col_idx - 1]) + 4, 14
        )

    _save_workbook(wb, output_path)


def write_releve_325_50_xlsx(result, output_path: Path) -> None:
    """Export the 325.50 relevé récap of the 281.50 fee fiches (one sheet).

    *result* is a :class:`komptine.fiches.FichesResult` whose ``fiches`` are all
    identity-complete (the API endpoint 409s on unresolved candidates before
    calling this). Mirrors the CLI candidate report: one row per fiche
    (n° = Belcotax volgnummer order: amount DESC, name), a TOTAL row, then the
    dispensed list with reasons and the below-threshold list.

    Beneficiary PII (home addresses, fiscal IDs) — served only by the
    role-gated ``/export/releve-325-50.xlsx`` endpoint, denied to the read-only
    'fiscaliste' role (allowlist in auth.py + in-route 403).
    """
    from komptine.fiches import CODE_COMMISSIONS, NIS_TO_ISO

    wb = Workbook()
    ws = wb.active
    ws.title = "Releve 325.50"

    headers = [
        "N°",
        "Bénéficiaire",
        "Nature",
        "Adresse",
        "Pays (NIS)",
        "N° fiscal",
        "2.060 Commissions",
        "2.061 Honoraires",
        "Total",
    ]
    _setup_sheet(ws, headers, money_cols=[7, 8, 9])

    fiches = sorted(result.fiches, key=lambda f: (-f.amount_eur, f.name.casefold()))
    total_2060 = Decimal("0.00")
    total_2061 = Decimal("0.00")
    row_idx = 2
    for i, fiche in enumerate(fiches, start=1):
        identity = fiche.identity
        if identity.is_individual and identity.first_name:
            beneficiary = f"{identity.last_name} {identity.first_name}"
        else:
            beneficiary = identity.last_name
        address_parts = [
            identity.address,
            " ".join(x for x in (identity.postcode, identity.city) if x),
        ]
        nis = identity.nis_country_code
        iso = NIS_TO_ISO.get(nis)
        amount_2060 = fiche.amount_eur if fiche.code == CODE_COMMISSIONS else Decimal("0.00")
        amount_2061 = fiche.amount_eur if fiche.code != CODE_COMMISSIONS else Decimal("0.00")
        total_2060 += amount_2060
        total_2061 += amount_2061
        ws.cell(row=row_idx, column=1, value=i)
        ws.cell(row=row_idx, column=2, value=beneficiary)
        ws.cell(
            row=row_idx,
            column=3,
            value="Personne physique" if identity.is_individual else "Société",
        )
        ws.cell(row=row_idx, column=4, value=", ".join(p for p in address_parts if p))
        _write_text(ws, row_idx, 5, f"{nis} ({iso})" if iso else str(nis))
        _write_text(ws, row_idx, 6, identity.fiscal_id or "")
        _write_money(ws, row_idx, 7, amount_2060)
        _write_money(ws, row_idx, 8, amount_2061)
        _write_money(ws, row_idx, 9, fiche.amount_eur)
        row_idx += 1

    bold = Font(bold=True)
    ws.cell(row=row_idx, column=2, value="TOTAL").font = bold
    for col_idx, total in ((7, total_2060), (8, total_2061), (9, total_2060 + total_2061)):
        _write_money(ws, row_idx, col_idx, total)
        ws.cell(row=row_idx, column=col_idx).font = bold
    row_idx += 2

    def _section(title: str, rows: list[tuple], columns: list[str]) -> None:
        nonlocal row_idx
        ws.cell(row=row_idx, column=1, value=title).font = bold
        row_idx += 1
        for col_idx, header in enumerate(columns, 2):
            ws.cell(row=row_idx, column=col_idx, value=header).font = bold
        row_idx += 1
        for row in rows:
            for col_idx, value in enumerate(row, 2):
                if isinstance(value, Decimal):
                    _write_money(ws, row_idx, col_idx, value)
                else:
                    ws.cell(row=row_idx, column=col_idx, value=value)
            row_idx += 1
        row_idx += 1

    _section(
        "Dispensés (art. 57 al. 3 CIR92)",
        [
            (d.name, d.amount_eur, d.country_code or "", d.invoice_count, d.reason)
            for d in result.dispensed
        ],
        ["Bénéficiaire", "Montant EUR", "Pays", "Factures", "Motif"],
    )
    _section(
        "Sous le seuil (250 € / net ≤ 0)",
        [(b.name, b.amount_eur, b.reason) for b in result.below_threshold],
        ["Bénéficiaire", "Montant EUR", "Motif"],
    )

    _auto_width(ws)
    _save_workbook(wb, output_path)


def write_form275f_xlsx(result, output_path: Path) -> None:
    """Export the form 275F declaration (tax-haven payments totalling ≥ €100k) to Excel.

    *result* is a :class:`komptine.form275f.Form275FResult`. One "Déclaration"
    sheet — one row per declarable beneficiary (name, jurisdiction, EUR total at
    payment-date FX, #payments, nature) with a TOTAL row and the
    below-threshold list — plus a "Paiements" detail sheet (one row per
    outgoing payment) and a "Base juridictions" sheet listing the tax-haven
    basis. Denied to the read-only fiscaliste role: served only by the
    role-gated dashboard export.
    """
    wb = Workbook()

    # --- Sheet 1: declaration ----------------------------------------------
    ws = wb.active
    ws.title = "Declaration"
    headers = [
        "Bénéficiaire",
        "Juridiction",
        "Nature",
        "Total EUR (FX date paiement)",
        "Paiements",
        "Méthode FX",
        "≥ Seuil",
    ]
    _setup_sheet(ws, headers, money_cols=[4])
    bold = Font(bold=True)
    threshold = result.threshold
    row_idx = 2
    for ln in result.declarable:
        ws.cell(row=row_idx, column=1, value=ln.name)
        _write_text(ws, row_idx, 2, f"{ln.jurisdiction_code} — {ln.jurisdiction_label}")
        ws.cell(row=row_idx, column=3, value=ln.nature or "")
        _write_money(ws, row_idx, 4, ln.amount_eur)
        ws.cell(row=row_idx, column=5, value=ln.payment_count)
        _write_text(ws, row_idx, 6, ln.fx_method)
        ws.cell(row=row_idx, column=7, value="OUI")
        row_idx += 1
    ws.cell(row=row_idx, column=1, value="TOTAL DÉCLARABLE").font = bold
    _write_money(ws, row_idx, 4, result.total_declarable_eur)
    ws.cell(row=row_idx, column=4).font = bold
    row_idx += 2

    ws.cell(row=row_idx, column=1, value=f"Sous le seuil (< {threshold} €)").font = bold
    row_idx += 1
    for ln in result.below_threshold:
        ws.cell(row=row_idx, column=1, value=ln.name)
        _write_text(ws, row_idx, 2, f"{ln.jurisdiction_code} — {ln.jurisdiction_label}")
        ws.cell(row=row_idx, column=3, value=ln.nature or "")
        _write_money(ws, row_idx, 4, ln.amount_eur)
        ws.cell(row=row_idx, column=5, value=ln.payment_count)
        _write_text(ws, row_idx, 6, ln.fx_method)
        ws.cell(row=row_idx, column=7, value="—")
        row_idx += 1
    row_idx += 1
    note = ws.cell(
        row=row_idx,
        column=1,
        value=(
            f"Art. 307 §1/2 + 198 §1 10° CIR92 — paiements > {threshold} € par "
            f"bénéficiaire vers une juridiction listée. Listes ANNUELLES — à "
            f"valider par le conseil fiscal pour l'exercice."
        ),
    )
    note.font = Font(italic=True)

    # --- Sheet 2: per-payment detail ---------------------------------------
    ws2 = wb.create_sheet("Paiements")
    headers2 = [
        "Bénéficiaire",
        "Juridiction",
        "Date",
        "Devise",
        "Montant (devise)",
        "Montant EUR",
        "Méthode FX",
    ]
    _setup_sheet(ws2, headers2, money_cols=[5, 6])
    r2 = 2
    for ln in [*result.declarable, *result.below_threshold]:
        for p in ln.payments:
            ws2.cell(row=r2, column=1, value=ln.name)
            _write_text(ws2, r2, 2, ln.jurisdiction_code)
            _write_text(ws2, r2, 3, p.tx_date)
            _write_text(ws2, r2, 4, p.currency)
            _write_money(ws2, r2, 5, p.amount_native)
            _write_money(ws2, r2, 6, p.amount_eur)
            _write_text(ws2, r2, 7, p.fx_method)
            r2 += 1

    # --- Sheet 3: jurisdiction basis ---------------------------------------
    ws3 = wb.create_sheet("Base juridictions")
    _setup_sheet(ws3, ["Code", "Base légale"])
    r3 = 2
    for j in result.jurisdictions:
        _write_text(ws3, r3, 1, j.code)
        ws3.cell(row=r3, column=2, value=j.description)
        r3 += 1

    for sheet in (ws, ws2, ws3):
        _auto_width(sheet)
    _save_workbook(wb, output_path)


def write_form275u_xlsx(
    result, output_path: Path, *, company: dict[str, str], base_url: str | None
) -> None:
    """Export the Relevé 275 U (déduction pour investissement) to Excel.

    *result* is a :class:`komptine.form275u.Form275UResult`. Three sheets: the
    "Relevé" (the grid of investment columns, then the official recap codes
    8310→8370), the per-asset "Annexe" — the detail to keep at the
    administration's disposal, retained and excluded acquisitions alike — and
    "Report", the carried-forward stock lot by lot with its expiry.

    Unlike :func:`komptine.form275u.write_form275u_pdf`, this **never refuses**.
    A blocked exercise is exactly when someone needs to read the figures, so
    the blockers are stamped on row 1 of every sheet instead: a spreadsheet is
    a working document, not the deposit. Denied to
    the read-only fiscaliste role, like the 275F: served only by the role-gated
    dashboard export and the CLI.

    ``base_url`` (e.g. ``https://compta.example.com``) hyperlinks each annex
    line to the dashboard page of its pièce; ``None`` writes no links.
    """
    from komptine.form275u import annex_assets, document_url, recap_rows

    wb = Workbook()
    bold = Font(bold=True)
    italic = Font(italic=True)
    warn = Font(bold=True, color="9C0006")

    def banner(ws) -> int:
        """Stamp the blockers (if any) and return the first free row."""
        if not result.blockers:
            return 1
        ws.cell(
            row=1, column=1, value="PROJET — NE PAS DÉPOSER : " + " ; ".join(result.blockers)
        ).font = warn
        return 3

    # --- Sheet 1: the relevé itself ----------------------------------------
    ws = wb.active
    ws.title = "Relevé"
    row = banner(ws)
    ws.cell(row=row, column=1, value="Relevé 275 U — Déduction pour investissement").font = bold
    row += 1
    for label, value in (
        ("Dénomination", company.get("name", "")),
        ("Adresse", company.get("address", "")),
        ("Numéro d'entreprise", company.get("enterprise_number", "")),
        ("Exercice d'imposition", str(result.assessment_year)),
        ("Exercice comptable", f"{result.period_from} → {result.period_to}"),
    ):
        ws.cell(row=row, column=1, value=label).font = bold
        _write_text(ws, row, 2, str(value))
        row += 1
    row += 1

    ws.cell(row=row, column=1, value="Déduction pour investissement en une fois").font = bold
    row += 1
    for col_idx, header in enumerate(
        ["Colonne", "Libellé", "Pourcent.", "Valeur d'investissement", "Déduction"], 1
    ):
        ws.cell(row=row, column=col_idx, value=header).font = bold
    row += 1
    for col in result.columns:
        _write_text(ws, row, 1, col.column)
        ws.cell(row=row, column=2, value=col.label)
        _write_money(ws, row, 3, col.rate)
        _write_money(ws, row, 4, col.investment_value)
        _write_money(ws, row, 5, col.deduction)
        row += 1
    if not result.columns:
        ws.cell(row=row, column=1, value="Aucun investissement ouvrant la déduction.").font = italic
        row += 1
    row += 1

    ws.cell(row=row, column=1, value="Récapitulation").font = bold
    row += 1
    for col_idx, header in enumerate(["", "Codes", "Période imposable"], 1):
        ws.cell(row=row, column=col_idx, value=header).font = bold
    row += 1
    for line, value in recap_rows(result):
        cell = ws.cell(
            row=row, column=1, value=("    " + line.label) if line.indent else line.label
        )
        if line.total:
            cell.font = bold
        _write_text(ws, row, 2, line.code)
        _write_money(ws, row, 3, value)
        if line.total:
            ws.cell(row=row, column=3).font = bold
        row += 1
    row += 1
    from komptine.form275u import SPREAD_NOTE

    ws.cell(
        row=row,
        column=1,
        value=(
            f"{SPREAD_NOTE}. Structure et codes repris du relevé 275 U officiel — à confronter "
            f"à l'onglet 275U de Biztax avant dépôt, c'est lui qui imprime les codes et le taux "
            f"qui font foi."
        ),
    ).font = italic

    # --- Sheet 2: the per-asset annex --------------------------------------
    ws2 = wb.create_sheet("Annexe")
    hrow = banner(ws2)
    _setup_sheet(
        ws2,
        [
            "#",
            "Date",
            "Nature de l'immobilisation",
            "Valeur HTVA",
            "Catégorie",
            "Colonne",
            "Quote-part art. 75",
            "Taux",
            "Déduction brute",
            "Déduction",
            "Motif d'exclusion",
        ],
        money_cols=[4, 9, 10],
        header_row=hrow,
    )
    r2 = hrow + 1
    for a in annex_assets(result):
        ws2.cell(row=r2, column=1, value=a.asset_id)
        _write_text(ws2, r2, 2, a.acquisition_date)
        nature = ws2.cell(row=r2, column=3, value=a.label)
        doc_id = result.asset_documents.get(a.asset_id)
        if base_url and doc_id:
            nature.hyperlink = document_url(base_url, doc_id)
            nature.style = "Hyperlink"
        _write_money(ws2, r2, 4, a.net_acquisition_cost)
        _write_text(ws2, r2, 5, a.deduction_category or "")
        _write_text(ws2, r2, 6, a.column or "—")
        _write_money(ws2, r2, 7, a.kept_fraction * Decimal("100"))
        _write_money(ws2, r2, 8, a.deduction_rate)
        _write_money(ws2, r2, 9, a.gross_deduction_amount)
        _write_money(ws2, r2, 10, a.deduction_amount)
        ws2.cell(row=r2, column=11, value=result.exclusion_reasons.get(a.asset_id, ""))
        r2 += 1
    r2 += 1
    ws2.cell(
        row=r2,
        column=1,
        value=(
            "La quote-part traduit l'art. 75, 3° CIR92 : un bien dont le droit d'usage est cédé "
            "à un tiers n'ouvre pas la déduction, un bien mixte l'ouvre sur sa propre part. Les "
            "actifs à quote-part nulle sont repris ici avec un montant nul — ils ne sont jamais "
            "retirés du relevé."
        ),
    ).font = italic

    # --- Sheet 3: the carried-forward stock, lot by lot --------------------
    ws3 = wb.create_sheet("Report")
    hrow3 = banner(ws3)
    _setup_sheet(
        ws3,
        ["Mouvement", "Origine", "Colonne", "Régime", "Déductible jusqu'en", "Montant"],
        money_cols=[6],
        header_row=hrow3,
    )
    r3 = hrow3 + 1
    stock = result.stock
    if stock is None:
        ws3.cell(
            row=r3, column=1, value=("Aucune chaîne de report disponible pour cet exercice.")
        ).font = italic
    else:
        for movement, lots in (
            ("Périmé à l'ouverture (art. 201 §1 al. 5)", stock.expired),
            ("Stock à l'ouverture (après péremption)", stock.lots_in),
            ("Absorbé par cet exercice", stock.consumed),
            ("Reporté sur les périodes ultérieures", stock.lots_out),
        ):
            for lot in lots:
                _write_text(ws3, r3, 1, movement)
                ws3.cell(row=r3, column=2, value=lot.origin_year)
                _write_text(ws3, r3, 3, lot.column)
                _write_text(ws3, r3, 4, lot.regime)
                _write_text(
                    ws3,
                    r3,
                    5,
                    str(lot.expires_after) if lot.expires_after else "sans limite de temps",
                )
                _write_money(ws3, r3, 6, lot.amount)
                r3 += 1
    r3 += 1
    ws3.cell(
        row=r3,
        column=1,
        value=(
            "La péremption est une propriété du couple (régime, date d'acquisition), jamais de "
            "la colonne du 275U : l'art. 201 §1 al. 5 ne vise que les taux majorés et est abrogé "
            "pour les acquisitions à partir du 01.01.2025. La consommation se fait par lot, le "
            "plus proche de la péremption d'abord."
        ),
    ).font = italic

    for sheet in (ws, ws2, ws3):
        _auto_width(sheet)
    _save_workbook(wb, output_path)


def write_entities_xlsx(entities: list[dict], output_path: Path) -> None:
    """Export entities with aliases, IBANs, and counts to Excel.

    Each dict must have keys: id, name, entity_type,
    vat_numbers, ibans, aliases, bank_tx_count, doc_count.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "Entities"

    headers = [
        "ID",
        "Name",
        "Type",
        "VAT Numbers",
        "IBANs",
        "Bank Txns",
        "Documents",
        "Aliases",
    ]
    _setup_sheet(ws, headers)

    for idx, e in enumerate(entities, 2):
        ws.cell(row=idx, column=1, value=e["id"])
        ws.cell(row=idx, column=2, value=e["name"])
        ws.cell(row=idx, column=3, value=e.get("entity_type") or "")
        _write_text(ws, idx, 4, ", ".join(e.get("vat_numbers") or []))
        _write_text(ws, idx, 5, ", ".join(e.get("ibans") or []))
        ws.cell(row=idx, column=6, value=e["bank_tx_count"])
        ws.cell(row=idx, column=7, value=e["doc_count"])
        ws.cell(row=idx, column=8, value=", ".join(e.get("aliases") or []))

    _auto_width(ws)
    _save_workbook(wb, output_path)
