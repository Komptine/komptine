"""Audit and consistency checks, plus audit trail for user modifications."""

from __future__ import annotations

import datetime
import functools
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from komptine.accounts import depreciable_asset_sql
from komptine.branding import display_name
from komptine.company import is_sole_proprietor
from komptine.db import Connection, OperationalError, sql_money_sum
from komptine.exercise import exercise_end, exercise_of, exercise_start, load_closing
from komptine.i18n import M_, join_messages


@dataclass
class AuditResult:
    """Result of all audit checks."""

    checks: list[AuditCheck]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def warnings(self) -> list[AuditCheck]:
        return [c for c in self.checks if not c.passed and c.severity == "warning"]

    @property
    def errors(self) -> list[AuditCheck]:
        return [c for c in self.checks if not c.passed and c.severity == "error"]


@dataclass
class AuditCheck:
    """A single audit check result."""

    name: str
    passed: bool
    severity: str  # "error" or "warning"
    details: str
    description: str = field(default="")
    scope: str = field(default="annual")  # "annual" or "global"
    # Calendar years the failure touches, ascending ("?" for an undated
    # offender).  A global check scans every year at once, so without this the
    # reader cannot tell whether a failure sits in a closed, filed year or in
    # the one being worked on.  Empty on a passing check, and on the few global
    # checks whose subject carries no date at all (an orphaned line has lost the
    # entry that dated it; a position/statement coverage gap is point-in-time).
    years: list[str] = field(default_factory=list)
    #: The name ``run_audit`` knows the check by (its ``skip_checks`` key), set by it.
    key: str = field(default="")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _years_from(conn: Connection, values) -> list[str]:
    """Distinct exercises, ascending, from ISO dates; a bare year is taken as it is.

    A missing or unparseable date yields ``"?"`` rather than being dropped: an
    undated offender must still be counted, otherwise a failure could report an
    empty year list while having real subjects.
    """
    closing = load_closing(conn)
    years: set[str] = set()
    for value in values:
        text = str(value or "")
        if not (len(text) >= 4 and text[:4].isdigit()):
            years.add("?")
        elif closing.is_calendar or not text[5:7].isdigit():
            years.add(text[:4])
        else:
            years.add(str(closing.year_of(text)))
    return sorted(years)


def _year_clause(conn: Connection, alias: str, col: str, year: int | None) -> tuple[str, list]:
    """Return a SQL AND-clause and params to filter by year, or empty if None."""
    if year is None:
        return "", []
    return (
        f" AND {alias}.{col} >= ? AND {alias}.{col} <= ?",
        list(load_closing(conn).bounds(year)),
    )


# ---------------------------------------------------------------------------
# Annual checks — scoped to a single fiscal year when year is provided
# ---------------------------------------------------------------------------


def _check_balanced_entries(conn: Connection, year: int | None = None) -> AuditCheck:
    """Verify every journal entry has balanced debits and credits."""
    desc = M_(
        "Checks that every journal entry has equal total debits and credits. "
        "An unbalanced entry indicates a data integrity problem. "
        "Cross-currency entries (lines with different original_currency values) "
        "are excluded because their debit/credit amounts are not comparable."
    )
    check = functools.partial(
        AuditCheck, M_("Balanced entries"), severity="error", description=desc
    )
    yc, yp = _year_clause(conn, "je", "entry_date", year)
    # Single query: aggregate per entry, filter unbalanced, exclude cross-currency.
    # Cross-currency = entry has >1 distinct currency, honouring the convention
    # that NULL original_currency means EUR (matches _validate_lines and
    # _check_bs_currency_mixing).  A debit in EUR offset by a credit in USD
    # carries non-comparable native amounts and must not be flagged.
    # Native amounts: a single-currency crypto entry balances in BTC to eight
    # decimals, so these sums are not sql_money_sum's whole cents.
    unbalanced = conn.execute(
        "SELECT jel.entry_id, "
        "  SUM(CAST(jel.debit AS REAL)) AS total_d, "
        "  SUM(CAST(jel.credit AS REAL)) AS total_c, "
        "  je.journal_code, je.entry_date "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        f"WHERE 1=1{yc} "
        "GROUP BY jel.entry_id "
        "HAVING ABS(total_d - total_c) > 0.001 "
        "AND jel.entry_id NOT IN ("
        "  SELECT entry_id FROM journal_entry_lines "
        "  GROUP BY entry_id "
        "  HAVING COUNT(DISTINCT COALESCE(original_currency, 'EUR')) > 1"
        ")",
        yp,
    ).fetchall()

    if unbalanced:
        entry_details = []
        for r in unbalanced:
            d = Decimal(str(r["total_d"]))
            c = Decimal(str(r["total_c"]))
            diff = abs(d - c)
            entry_details.append(
                f"entry {r['entry_id']} ({r['journal_code']} {r['entry_date']}"
                f" D={d} C={c} diff={diff})"
            )

        preview = "; ".join(entry_details[:5])
        suffix = M_(" (and {count} more)", count=len(unbalanced) - 5) if len(unbalanced) > 5 else ""
        return check(
            passed=False,
            details=M_(
                "{count} unbalanced entries: {preview}{suffix}",
                count=len(unbalanced),
                preview=preview,
                suffix=suffix,
            ),
        )
    return check(
        passed=True,
        details=M_("All entries balance"),
    )


def _check_unbooked_bank_txs(conn: Connection, year: int | None = None) -> AuditCheck:
    """Error when bank transactions in the year have no journal entry."""
    desc = M_(
        "Every bank transaction must have a journal entry (unless fully explained "
        "by bank-to-bank offsets). Unbooked transactions mean the general ledger is "
        "incomplete and bank account balances won't reconcile."
    )
    check = functools.partial(
        AuditCheck, M_("Unbooked bank transactions"), severity="error", description=desc
    )
    yc, yp = _year_clause(conn, "bt", "tx_date", year)
    unbooked = conn.execute(
        "SELECT bt.id, bt.amount, "
        "  COALESCE(off.offset_total, '0') AS offset_total "
        "FROM bank_transactions bt "
        "LEFT JOIN ("
        f"  SELECT bt_id, {sql_money_sum('amount')} AS offset_total FROM ("
        "    SELECT bank_transaction_id AS bt_id, amount "
        "    FROM bank_transaction_offsets "
        "    UNION ALL "
        "    SELECT offset_transaction_id AS bt_id, amount "
        "    FROM bank_transaction_offsets"
        "  ) GROUP BY bt_id"
        ") off ON off.bt_id = bt.id "
        "WHERE bt.id NOT IN ("
        "  SELECT bank_transaction_id FROM journal_entries"
        "  WHERE bank_transaction_id IS NOT NULL"
        f"){yc}",
        yp,
    ).fetchall()
    count = sum(1 for r in unbooked if Decimal(str(r["offset_total"])) < abs(Decimal(r["amount"])))
    if count > 0:
        return check(
            passed=False,
            details=M_("{count} bank transactions have no journal entry", count=count),
        )
    return check(
        passed=True,
        details=M_("All bank transactions are booked"),
    )


def _check_unallocated_in_closed_periods(conn: Connection, year: int | None = None) -> AuditCheck:
    """Warn about unallocated bank transactions in closed periods."""
    desc = M_(
        "Flags bank transactions in closed fiscal periods that still have "
        "no journal entry (and are not fully explained by offsets). "
        "These should have been booked before the period was closed."
    )
    check = functools.partial(
        AuditCheck, M_("Unbooked in closed periods"), severity="warning", description=desc
    )
    yc, yp = _year_clause(conn, "bt", "tx_date", year)
    year_sql = load_closing(conn).sql_year
    unbooked = conn.execute(
        "SELECT bt.id, bt.amount, "
        "  COALESCE(off.offset_total, '0') AS offset_total "
        "FROM bank_transactions bt "
        "LEFT JOIN ("
        f"  SELECT bt_id, {sql_money_sum('amount')} AS offset_total FROM ("
        "    SELECT bank_transaction_id AS bt_id, amount "
        "    FROM bank_transaction_offsets "
        "    UNION ALL "
        "    SELECT offset_transaction_id AS bt_id, amount "
        "    FROM bank_transaction_offsets"
        "  ) GROUP BY bt_id"
        ") off ON off.bt_id = bt.id "
        f"WHERE {year_sql('bt.tx_date')} IN "
        f"(SELECT year FROM year_snapshots WHERE superseded_at IS NULL){yc} "
        "AND bt.id NOT IN ("
        "  SELECT bank_transaction_id FROM journal_entries"
        "  WHERE bank_transaction_id IS NOT NULL"
        ")",
        yp,
    ).fetchall()
    count = sum(1 for r in unbooked if Decimal(str(r["offset_total"])) < abs(Decimal(r["amount"])))
    if count > 0:
        return check(
            passed=False,
            details=M_("{count} unbooked bank transactions in closed periods", count=count),
        )
    return check(
        passed=True,
        details=M_("All clear"),
    )


def _check_internal_transfers_balance(conn: Connection, year: int | None = None) -> AuditCheck:
    """Verify account 580 (virements internes) nets to zero."""
    desc = M_(
        "Verifies that account {account} (virements internes / internal transfers) "
        "nets to zero. A non-zero balance means an inter-bank transfer is only "
        "partially recorded.",
        account="580",
    )
    check = functools.partial(
        AuditCheck,
        M_("Internal transfers balance ({account})", account="580"),
        severity="error",
        description=desc,
    )
    yc, yp = _year_clause(conn, "je", "entry_date", year)
    rows = conn.execute(
        "SELECT jel.debit, jel.credit "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        f"WHERE jel.account_code LIKE '580%'{yc}",
        yp,
    ).fetchall()
    total_d = sum((Decimal(r["debit"] or "0") for r in rows), Decimal("0"))
    total_c = sum((Decimal(r["credit"] or "0") for r in rows), Decimal("0"))
    balance = total_d - total_c
    if abs(balance) > Decimal("0.001"):
        return check(
            passed=False,
            details=M_(
                "Account {account} has net balance {balance} EUR "
                "(debits={debits}, credits={credits})",
                account="580",
                balance=f"{balance:+.2f}",
                debits=f"{total_d:.2f}",
                credits=f"{total_c:.2f}",
            ),
        )
    return check(
        passed=True,
        details=M_("Account {account} nets to zero", account="580"),
    )


def _check_duplicate_bank_bookings(conn: Connection, year: int | None = None) -> AuditCheck:
    """Verify each bank transaction has at most one journal entry."""
    desc = M_(
        "Verifies that each bank transaction has at most one journal entry. "
        "Duplicates would double-count the transaction in the general ledger."
    )
    check = functools.partial(
        AuditCheck, M_("No duplicate bank bookings"), severity="error", description=desc
    )
    yc, yp = _year_clause(conn, "bt", "tx_date", year)
    rows = conn.execute(
        "SELECT je.bank_transaction_id, COUNT(*) AS n "
        "FROM journal_entries je "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        f"WHERE je.bank_transaction_id IS NOT NULL{yc} "
        "GROUP BY je.bank_transaction_id "
        "HAVING COUNT(*) > 1",
        yp,
    ).fetchall()

    if rows:
        ids = [str(r["bank_transaction_id"]) for r in rows]
        return check(
            passed=False,
            details=M_(
                "Bank transactions with multiple journal entries: {ids}", ids=", ".join(ids)
            ),
        )
    return check(
        passed=True,
        details=M_("Each bank transaction has at most one journal entry"),
    )


def _check_bank_document_amount_consistency(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Verify that bank amounts match the document gross for 1:1 pairs.

    Only considers true 1:1 pairs — the bank TX has exactly one allocation AND
    the document has exactly one allocation.  Split payments (one document paid
    across multiple bank TXs, or one bank TX covering multiple documents) are
    excluded and instead covered by the partial-allocation checks.

    The invariant is |bank amount| - offsets = |document gross|.  Cent
    differences are absorbed on the document side via WRITEOFF VAT lines,
    which adjust amount_incl_vat to the amount actually paid.

    Excludes foreign-currency documents (document currency != bank currency)
    with zero VAT, since the FX difference is expected and neutral.

    Also excludes ``not_invoice_or_assimilated`` documents, as
    :func:`_check_partially_allocated_documents` already does.  Such a document
    is not a pièce whose gross a single payment is meant to equal — it is a
    statement of a running account (an *avis de paiement*, a *vorderingsstaat*),
    which can be settled in several payments, and it is excluded from matching
    and from every VAT computation.  Holding it to "bank == gross" reports a
    partial settlement as a mismatch the check cannot describe: none of the
    payments equals it.
    """
    desc = M_(
        "For each true 1:1 bank→document pair (both sides have exactly one "
        "allocation), checks that |bank amount| - offsets equals |document gross|. "
        "Split payments are excluded — covered by partial-allocation checks. "
        "A mismatch suggests a wrong match or a missing document-level {grid} "
        "VAT line. Excludes foreign-currency pairs and documents flagged "
        "not_invoice_or_assimilated (statements of account, settled in tranches).",
        grid="WRITEOFF",
    )
    check = functools.partial(
        AuditCheck, M_("Bank↔document amount consistency"), severity="error", description=desc
    )
    yc, yp = _year_clause(conn, "bt", "tx_date", year)
    rows = conn.execute(
        "SELECT bt.id, bt.amount, d.amount_incl_vat, "
        "  d.currency, bt.currency AS bt_currency, "
        "  d.vat_amount, "
        "  COALESCE(("
        f"    SELECT {sql_money_sum('bo.amount')} FROM bank_transaction_offsets bo"
        "    WHERE bo.bank_transaction_id = bt.id"
        "       OR bo.offset_transaction_id = bt.id"
        "  ), '0') AS offset_total "
        "FROM allocations a "
        "JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        "  AND d.not_invoice_or_assimilated = 0 "
        "JOIN journal_entries je ON je.bank_transaction_id = a.bank_transaction_id "
        "WHERE a.bank_transaction_id IN ("
        "  SELECT bank_transaction_id FROM allocations"
        "  GROUP BY bank_transaction_id HAVING COUNT(*) = 1"
        ") "
        "AND a.document_id IN ("
        "  SELECT document_id FROM allocations"
        "  GROUP BY document_id HAVING COUNT(*) = 1"
        ") "
        f"AND COALESCE(d.currency, 'EUR') = COALESCE(bt.currency, 'EUR'){yc}",
        yp,
    ).fetchall()

    if not rows:
        return check(
            passed=True,
            details=M_("No fully-matched 1:1 pairs to check"),
        )

    mismatched: list[int] = []
    for r in rows:
        bank_amt = abs(Decimal(r["amount"]))
        offset_total = Decimal(str(r["offset_total"]))
        unexplained = bank_amt - offset_total
        doc_gross = abs(Decimal(r["amount_incl_vat"]))
        if abs(unexplained - doc_gross) > Decimal("0.01"):
            mismatched.append(r["id"])

    if mismatched:
        ids = ", ".join(str(i) for i in mismatched[:20])
        suffix = (
            M_(" (and {count} more)", count=len(mismatched) - 20) if len(mismatched) > 20 else ""
        )
        return check(
            passed=False,
            severity="warning",
            details=M_(
                "{count} of {total} pairs have bank≠doc gross: {ids}{suffix}",
                count=len(mismatched),
                total=len(rows),
                ids=ids,
                suffix=suffix,
            ),
        )
    return check(
        passed=True,
        details=M_("{count} fully-matched pairs verified", count=len(rows)),
    )


def _check_bank_entry_amount_consistency(conn: Connection, year: int | None = None) -> AuditCheck:
    """Verify each booked bank TX's own bank leg equals the statement amount.

    The bank statement is the only source independent of everything komptine
    derives, so this is the invariant that catches a mis-keyed booking at
    source — including the unit error a foreign-currency account invites,
    where the EUR translation is written onto a line the ledger tags as USD
    (such an entry leaves a phantom balance on the bank account). An entry
    without a line on that account books 0 there: the movement counts as
    booked, and the account does not move.
    """
    desc = M_(
        "Compares every booked bank transaction's amount against the journal "
        "line on its own bank GL account (bank_transactions.account_code), in "
        "the transaction's own currency; a booking without that line counts as 0. "
        "A divergence means the booking does "
        "not reproduce the statement — most often an amount keyed in EUR on a "
        "foreign-currency account, which no balance check can catch because "
        "cross-currency entries are legitimately unbalanced."
    )
    check = functools.partial(
        AuditCheck, M_("Bank booking matches statement"), severity="error", description=desc
    )
    yc, yp = _year_clause(conn, "bt", "tx_date", year)
    rows = conn.execute(
        "SELECT je.id AS entry_id, bt.id AS tx_id, bt.tx_date, bt.currency, "
        "  CAST(bt.amount AS REAL) AS amount, bt.account_code, "
        f"  COALESCE({sql_money_sum('jel.debit', minus='jel.credit')}, 0) AS leg "
        "FROM journal_entries je "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        "LEFT JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "  AND jel.account_code = bt.account_code "
        f"WHERE bt.account_code IS NOT NULL{yc} "
        "GROUP BY je.id "
        "HAVING ABS(leg - amount) > 0.01 "
        "ORDER BY ABS(leg - amount) DESC",
        yp,
    ).fetchall()

    if rows:
        parts = [
            f"entry {r['entry_id']} (tx {r['tx_id']} {r['tx_date']} "
            f"{r['account_code']}: statement {r['amount']:.2f} {r['currency']} "
            f"vs booked {r['leg']:.2f})"
            for r in rows[:5]
        ]
        suffix = M_(" (and {count} more)", count=len(rows) - 5) if len(rows) > 5 else ""
        return check(
            passed=False,
            details=M_(
                "{count} bank entries whose bank leg differs from the "
                "statement amount: {preview}{suffix}",
                count=len(rows),
                preview="; ".join(parts),
                suffix=suffix,
            ),
        )
    return check(
        passed=True,
        details=M_("Every booked bank transaction's bank leg equals its statement amount"),
    )


def _doc_exempt_bank_txs(conn: Connection, year: int | None = None) -> set[int]:
    """Bank transactions whose booked account needs no supporting document.

    Mirrors the dashboard status ladder, where N/A outranks Partial:
    ``doc_not_required`` on the transaction, or a booked account that is
    doc-exempt (``accounts.DocExemptInfo`` — ``doc_required = 0`` or a class-62
    staff-cost prefix).
    """
    from komptine.accounts import get_doc_exempt_info

    exempt = get_doc_exempt_info(conn)
    yc, yp = _year_clause(conn, "bt", "tx_date", year)
    rows = conn.execute(
        "SELECT bt.id, bt.doc_not_required, jel.account_code "
        "FROM bank_transactions bt "
        "LEFT JOIN journal_entries je ON je.bank_transaction_id = bt.id "
        "LEFT JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        f"WHERE 1=1{yc}",
        yp,
    ).fetchall()

    flagged: set[int] = set()
    booked: dict[int, list[str]] = defaultdict(list)
    for r in rows:
        if r["doc_not_required"]:
            flagged.add(r["id"])
        code = r["account_code"]
        if code and not code.startswith("55"):
            booked[r["id"]].append(code)

    # EVERY booked counterpart must be exempt, not merely one of them: a split
    # entry that puts part of the payment on an exempt account (a 4xx settlement
    # leg, say) and part on an ordinary expense still needs its expense side
    # documented.
    out = set(flagged)
    for tx_id, codes in booked.items():
        if codes and all(exempt.is_exempt(code, None) for code in codes):
            out.add(tx_id)
    return out


def _check_partially_allocated_bank_txs(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Flag bank transactions that have allocations but are not fully covered.

    Skips transactions linked to foreign-currency documents (allocated_amount
    may be in the document's currency, not comparable to the EUR bank amount).
    """
    desc = M_(
        "Bank transactions with at least one allocation where the total allocated "
        "amount + offsets does not equal the transaction amount. Over-allocation is an error; "
        "under-allocation is a warning (expected mid-workflow, should resolve at year-end). "
        "Excludes transactions linked to foreign-currency documents."
    )
    check = functools.partial(
        AuditCheck, M_("Bank transaction allocation coverage"), severity="warning", description=desc
    )
    yc, yp = _year_clause(conn, "bt", "tx_date", year)
    rows = conn.execute(
        "SELECT bt.id, bt.counterparty_name, bt.amount, "
        "a.allocated_amount, "
        "  COALESCE(("
        f"    SELECT {sql_money_sum('bo.amount')} FROM bank_transaction_offsets bo"
        "    WHERE bo.bank_transaction_id = bt.id"
        "       OR bo.offset_transaction_id = bt.id"
        "  ), '0') AS offset_total "
        "FROM bank_transactions bt "
        "JOIN allocations a ON a.bank_transaction_id = bt.id "
        f"WHERE 1=1{yc} "
        "AND bt.id NOT IN ("
        "  SELECT a2.bank_transaction_id FROM allocations a2 "
        "  JOIN documents d ON d.id = a2.document_id "
        "  WHERE COALESCE(d.currency, 'EUR') != 'EUR'"
        ")",
        yp,
    ).fetchall()

    exempt_txs = _doc_exempt_bank_txs(conn, year)

    tx_allocs: dict[int, tuple[str, str, Decimal, Decimal]] = {}
    for r in rows:
        tx_id = r["id"]
        if tx_id not in tx_allocs:
            tx_allocs[tx_id] = (
                r["counterparty_name"],
                r["amount"],
                Decimal("0"),
                Decimal(str(r["offset_total"])),
            )
        name, amount, total, offset = tx_allocs[tx_id]
        alloc = Decimal(r["allocated_amount"] or "0")
        tx_allocs[tx_id] = (
            name,
            amount,
            total + alloc,
            offset,
        )

    over: list[str] = []
    partial: list[str] = []
    for tx_id, (name, amount, alloc_total, offset_total) in tx_allocs.items():
        bank_abs = abs(Decimal(amount))
        remaining_raw = bank_abs - alloc_total - offset_total
        if abs(remaining_raw) <= Decimal("0.01"):
            continue
        label = f"tx {tx_id} ({name} {amount}, remaining {remaining_raw:+.2f})"
        if remaining_raw < Decimal("-0.01"):
            over.append(label)
        elif tx_id not in exempt_txs:
            # Under-allocation on a doc-exempt transaction is not a gap. A class-62
            # staff-cost payment is documented by the annual wage redistribution,
            # not per payment, so one social-secretariat invoice attached to a payment that
            # also carries wages/ONSS is the expected shape — and the dashboard
            # ladder already ranks N/A above Partial for exactly these. Over-
            # allocation stays an error: that is a data fault on any account.
            partial.append(label)

    if not over and not partial:
        return check(
            passed=True,
            details=M_("All allocated bank transactions are fully covered"),
        )

    parts: list[str] = []
    severity = "warning"
    if over:
        severity = "error"
        preview = "; ".join(over[:5])
        suffix = M_(" (and {count} more)", count=len(over) - 5) if len(over) > 5 else ""
        parts.append(
            M_(
                "{count} over-allocated: {preview}{suffix}",
                count=len(over),
                preview=preview,
                suffix=suffix,
            )
        )
    if partial:
        preview = "; ".join(partial[:5])
        suffix = M_(" (and {count} more)", count=len(partial) - 5) if len(partial) > 5 else ""
        parts.append(
            M_(
                "{count} partially allocated: {preview}{suffix}",
                count=len(partial),
                preview=preview,
                suffix=suffix,
            )
        )

    return check(
        passed=False,
        severity=severity,
        details=join_messages("; ", parts),
    )


def _check_partially_allocated_documents(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Flag documents that have allocations but are not fully covered.

    Skips foreign-currency documents (allocated_amount is in reporting
    currency, not comparable to the foreign-currency amount_incl_vat).
    """
    desc = M_(
        "Documents with at least one allocation where the total allocated "
        "amount does not equal the document gross. Over-allocation is an error; "
        "under-allocation is a warning. Foreign-currency documents are converted "
        "at the document's OWN date with a 20% tolerance to flag gross "
        "under-allocation (their over-allocation is covered separately); FX docs "
        "with no rate on or before that date are skipped (a native-currency "
        "comparison would falsely flag them)."
    )
    check = functools.partial(
        AuditCheck, M_("Document allocation coverage"), severity="warning", description=desc
    )
    yc, yp = _year_clause(conn, "d", "document_date", year)
    rows = conn.execute(
        "SELECT d.id, d.supplier_or_customer, d.document_number, "
        "d.amount_incl_vat, d.currency, d.document_date, a.allocated_amount "
        "FROM documents d "
        "JOIN allocations a ON a.document_id = d.id "
        f"WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0{yc}",
        yp,
    ).fetchall()

    doc_allocs: dict[str, tuple[str, str, str, str | None, str, Decimal]] = {}
    for r in rows:
        doc_id = r["id"]
        if doc_id not in doc_allocs:
            doc_allocs[doc_id] = (
                r["supplier_or_customer"],
                r["document_number"],
                r["amount_incl_vat"],
                r["currency"],
                r["document_date"],
                Decimal("0"),
            )
        sup, dnum, amt, ccy, ddate, total = doc_allocs[doc_id]
        doc_allocs[doc_id] = (
            sup,
            dnum,
            amt,
            ccy,
            ddate,
            total + Decimal(r["allocated_amount"] or "0"),
        )

    from komptine.fx import get_rate

    fx_tolerance = Decimal("0.20")
    over: list[str] = []
    partial: list[str] = []
    for doc_id, (sup, dnum, amt, ccy, ddate, alloc_total) in doc_allocs.items():
        doc_ccy = ccy or "EUR"
        doc_abs = abs(Decimal(amt))
        if doc_ccy != "EUR":
            # Allocations are in EUR while amount_incl_vat is in the document's
            # currency. Over-allocation of FX docs is covered by
            # _check_document_over_allocation; here we flag gross UNDER-allocation
            # by converting the invoice at the rate effective on ITS OWN DATE (20%
            # tolerance absorbs the bank-vs-reference-rate spread). No native
            # fallback: without a rate a native comparison would falsely flag every
            # FX doc, so skip instead.
            #
            # Not the year-end rate: an invoice is settled when it is issued, so a
            # currency that drifts over the year makes the December rate say the
            # payment was short by drift the payer never saw. E.g. a bill in a
            # foreign currency, paid in EUR, can read just over the tolerance short
            # at the year-end rate and just under it at its own date: the same
            # allocation, flagged or not purely by which day's rate the check
            # happens to pick.
            try:
                rate = get_rate(conn, doc_ccy, "EUR", ddate)
            except Exception:
                continue
            doc_eur = (doc_abs * rate).quantize(Decimal("0.01"))
            short = doc_eur - alloc_total
            if short > doc_eur * fx_tolerance + Decimal("0.01"):
                partial.append(
                    f"{doc_id[:12]} ({sup} {dnum}, {doc_ccy}≈EUR {doc_eur:.2f}, "
                    f"allocated {alloc_total:.2f}, short {short:.2f})"
                )
            continue
        remaining = doc_abs - alloc_total
        if abs(remaining) <= Decimal("0.01"):
            continue
        label = f"{doc_id[:12]} ({sup} {dnum}, remaining {remaining:+.2f})"
        if remaining < Decimal("-0.01"):
            over.append(label)
        else:
            partial.append(label)

    if not over and not partial:
        return check(
            passed=True,
            details=M_("All allocated documents are fully covered"),
        )

    parts: list[str] = []
    severity = "warning"
    if over:
        severity = "error"
        preview = "; ".join(over[:5])
        suffix = M_(" (and {count} more)", count=len(over) - 5) if len(over) > 5 else ""
        parts.append(
            M_(
                "{count} over-allocated: {preview}{suffix}",
                count=len(over),
                preview=preview,
                suffix=suffix,
            )
        )
    if partial:
        preview = "; ".join(partial[:5])
        suffix = M_(" (and {count} more)", count=len(partial) - 5) if len(partial) > 5 else ""
        parts.append(
            M_(
                "{count} partially allocated: {preview}{suffix}",
                count=len(partial),
                preview=preview,
                suffix=suffix,
            )
        )

    return check(
        passed=False,
        severity=severity,
        details=join_messages("; ", parts),
    )


def _check_allocations_to_voided_docs(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Check for allocations pointing to voided documents."""
    desc = M_(
        "Detects allocations that still point to a voided document. "
        "These should be cleaned up so the bank transaction can be re-matched."
    )
    check = functools.partial(
        AuditCheck, M_("Allocations to voided documents"), severity="error", description=desc
    )
    yc, yp = _year_clause(conn, "bt", "tx_date", year)
    rows = conn.execute(
        "SELECT a.id, a.bank_transaction_id, a.document_id, "
        "bt.counterparty_name, bt.amount "
        "FROM allocations a "
        "JOIN documents d ON d.id = a.document_id "
        "JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        f"WHERE d.is_void = 1{yc}",
        yp,
    ).fetchall()
    if rows:
        preview = ", ".join(
            f"tx {r['bank_transaction_id']} ({r['counterparty_name']} {r['amount']})"
            for r in rows[:5]
        )
        suffix = M_(" (and {count} more)", count=len(rows) - 5) if len(rows) > 5 else ""
        return check(
            passed=False,
            details=M_(
                "{count} allocations reference voided documents: {preview}{suffix}",
                count=len(rows),
                preview=preview,
                suffix=suffix,
            ),
        )
    return check(
        passed=True,
        details=M_("No allocations reference voided documents"),
    )


def _check_multi_doc_bank_entries(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Check for bank transactions linked to more than one document.

    Distinguishes balanced splits (total allocated == |bank amount|, e.g.
    invoice + deposit paid together) from unbalanced ones which likely
    indicate a matching error.
    """
    desc = M_(
        "Checks that each bank transaction is linked to at most one document. "
        "Multiple documents per transaction may be legitimate (e.g. invoice + "
        "deposit in a single payment) when allocations sum to the bank amount, "
        "but is an error when they don't."
    )
    check = functools.partial(
        AuditCheck, M_("Multiple documents per bank entry"), severity="warning", description=desc
    )
    yc, yp = _year_clause(conn, "bt", "tx_date", year)
    rows = conn.execute(
        "SELECT a.bank_transaction_id, COUNT(DISTINCT a.document_id) as cnt, "
        f"       {sql_money_sum('a.allocated_amount')} as total_alloc, "
        "       bt.counterparty_name, bt.amount "
        "FROM allocations a "
        "JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        f"WHERE 1=1{yc} "
        "GROUP BY a.bank_transaction_id "
        "HAVING cnt > 1",
        yp,
    ).fetchall()
    if not rows:
        return check(
            passed=True,
            details=M_("Each bank entry has at most one document"),
        )

    unbalanced = []
    balanced = []
    for r in rows:
        total_alloc = Decimal(str(r["total_alloc"]))
        bank_abs = abs(Decimal(str(r["amount"])))
        entry = (
            f"tx {r['bank_transaction_id']}"
            f" ({r['counterparty_name']} {r['amount']},"
            f" {r['cnt']} docs)"
        )
        if abs(total_alloc - bank_abs) > Decimal("0.01"):
            unbalanced.append(entry)
        else:
            balanced.append(entry)

    if unbalanced:
        preview = "; ".join(unbalanced[:5])
        suffix = M_(" (and {count} more)", count=len(unbalanced) - 5) if len(unbalanced) > 5 else ""
        bal_note = (
            M_(" ({count} other multi-doc entries are balanced splits)", count=len(balanced))
            if balanced
            else ""
        )
        return check(
            passed=False,
            severity="error",
            details=M_(
                "{count} bank entries have multiple documents with "
                "mismatched totals: {preview}{suffix}{balanced_note}",
                count=len(unbalanced),
                preview=preview,
                suffix=suffix,
                balanced_note=bal_note,
            ),
        )

    # All multi-doc entries are balanced — informational, not an error.
    preview = "; ".join(balanced[:5])
    suffix = M_(" (and {count} more)", count=len(balanced) - 5) if len(balanced) > 5 else ""
    return check(
        passed=True,
        details=M_(
            "{count} bank entries have multiple documents (all balanced splits): {preview}{suffix}",
            count=len(balanced),
            preview=preview,
            suffix=suffix,
        ),
    )


_FX_OVER_ALLOCATION_TOLERANCE = Decimal("0.10")
_FX_OVER_ALLOCATION_TOLERANCE_NO_RATE = Decimal("0.50")


def _fx_over_allocated_documents(conn: Connection, rows: list) -> list[dict]:
    """Group per-payment FX allocation rows by document and keep the over-paid.

    ``rows`` carry one allocation each (``document_id``, ``allocated``,
    ``tx_date``, ``tx_currency``, plus the document columns).  An allocation is
    denominated in its bank transaction's currency, so a payment made from an
    account in the document's own currency is compared as it stands, and one
    made in another currency is translated through the X->EUR rates published
    on or before its own payment date.  Valuing each payment at its own date is
    what lets the band be tight: a multi-instalment invoice paid across a
    moving rate is not penalised for the movement.
    """
    from komptine.exceptions import MissingRateError
    from komptine.fx import REPORTING_CURRENCY, get_rate

    by_doc: dict[str, dict] = {}
    for r in rows:
        doc = by_doc.setdefault(
            r["document_id"],
            {
                "document_id": r["document_id"],
                "amount_incl_vat": r["amount_incl_vat"],
                "currency": r["currency"],
                "document_date": r["document_date"],
                "supplier_or_customer": r["supplier_or_customer"],
                "document_number": r["document_number"],
                "total_allocated": Decimal("0"),
                "valued": Decimal("0"),
                "missing_rate": False,
            },
        )
        allocated = Decimal(str(r["allocated"]))
        doc["total_allocated"] += allocated
        tx_ccy = r["tx_currency"] or REPORTING_CURRENCY
        if tx_ccy == r["currency"]:
            # Same currency on both sides: nothing to translate.
            doc["valued"] += allocated
            continue
        try:
            in_eur = allocated * get_rate(conn, tx_ccy, REPORTING_CURRENCY, r["tx_date"])
            doc["valued"] += in_eur / get_rate(
                conn, r["currency"], REPORTING_CURRENCY, r["tx_date"]
            )
        except MissingRateError:
            # No published rate on or before that payment: face value, and the
            # document falls under the loose band rather than being judged on a
            # conversion that cannot be made.
            doc["missing_rate"] = True
            doc["valued"] += allocated

    over: list[dict] = []
    for doc in by_doc.values():
        doc_abs = abs(Decimal(doc["amount_incl_vat"]))
        tolerance = (
            _FX_OVER_ALLOCATION_TOLERANCE_NO_RATE
            if doc["missing_rate"]
            else _FX_OVER_ALLOCATION_TOLERANCE
        )
        valued = doc.pop("valued").quantize(Decimal("0.01"))
        doc["total_allocated"] = doc["total_allocated"].quantize(Decimal("0.01"))
        # Face value under the loose band is EUR, not the document's currency —
        # don't label it as a conversion in the preview.
        doc["valued_in_doc_currency"] = None if doc.pop("missing_rate") else valued
        if valued > doc_abs * (1 + tolerance) + Decimal("0.01"):
            over.append(doc)
    return over


def _check_document_over_allocation(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Check for documents where total allocated amount exceeds the document total.

    For foreign-currency documents, allocations are in EUR while
    ``amount_incl_vat`` is in the document's currency.  Each payment is valued
    back into the document's currency at **its own payment-date** rate (nearest
    published on or before the bank tx date — the ``find_fx_match_proposals``
    convention), so a multi-instalment invoice is compared date by date.  Only
    the bank's spread over the ECB reference then has to be absorbed, which a
    10 % band covers, and a band that tight keeps a wrong FX match visible.
    A payment whose date has no published rate falls back to face value under a
    deliberately loose 50 % band (it is a currency comparison that cannot be made).
    """
    desc = M_(
        "Checks that the total amount allocated against each document does not "
        "exceed the document's amount_incl_vat. A document may be split across "
        "multiple bank transactions (installment payments), but the sum of "
        "allocations must not exceed the invoice total. Foreign-currency "
        "documents have each payment valued back into the document's currency "
        "at the ECB rate of its own payment date, with a 10% tolerance for the "
        "bank's conversion spread. If this check fails on an FX document, "
        "verify the amounts manually: either the bank's rate differed from the "
        "reference by more than 10%, or the allocation is against the wrong "
        "document."
    )
    check = functools.partial(
        AuditCheck, M_("Document over-allocation"), severity="error", description=desc
    )
    yc, yp = _year_clause(conn, "bt", "tx_date", year)
    ccy = "COALESCE(NULLIF(d.currency, ''), 'EUR')"
    cols = (
        "d.amount_incl_vat, d.currency, d.document_date, d.supplier_or_customer, d.document_number "
    )
    joins = (
        "FROM allocations a "
        "JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        "JOIN documents d ON d.id = a.document_id "
    )
    # EUR documents: allocations and the invoice total share a currency.
    rows = conn.execute(
        f"SELECT a.document_id, SUM(ABS(a.allocated_amount)) AS total_allocated, {cols}"  # noqa: S608
        f"{joins}"
        f"WHERE {ccy} = 'EUR'{yc} "
        "GROUP BY a.document_id "
        "HAVING total_allocated > ABS(d.amount_incl_vat) + 0.01",
        yp,
    ).fetchall()
    over: list[dict] = [dict(r) for r in rows]

    # Foreign-currency documents: one row per payment, valued at its own date.
    # No HAVING pre-filter — in a currency worth less than the euro the EUR sum
    # can stay under the face value while genuinely over-paying the invoice.
    fx_rows = conn.execute(
        "SELECT a.document_id, ABS(a.allocated_amount) AS allocated, "  # noqa: S608
        f"bt.tx_date, bt.currency AS tx_currency, {cols}"
        f"{joins}"
        f"WHERE {ccy} <> 'EUR'{yc} "
        "ORDER BY a.document_id, bt.tx_date",
        yp,
    ).fetchall()
    over.extend(_fx_over_allocated_documents(conn, fx_rows))

    if over:
        previews = []
        for r in over[:5]:
            valued = r.get("valued_in_doc_currency")
            at_rate = f" = {valued} {r['currency']} at payment-date rates" if valued else ""
            previews.append(
                f"{r['document_id'][:12]}"
                f" ({r['supplier_or_customer']}"
                f" {r['document_number']}"
                f" allocated {r['total_allocated']}{at_rate}"
                f" vs doc {r['amount_incl_vat']}"
                f"{' ' + (r['currency'] or '') if r['currency'] else ''})"
            )
        preview = "; ".join(previews)
        suffix = M_(" (and {count} more)", count=len(over) - 5) if len(over) > 5 else ""
        return check(
            passed=False,
            details=M_(
                "{count} documents over-allocated: {preview}{suffix}",
                count=len(over),
                preview=preview,
                suffix=suffix,
            ),
        )
    return check(
        passed=True,
        details=M_("No documents are over-allocated"),
    )


def _recoverable_vat_on_asset_debits(
    conn: Connection, year: int | None = None
) -> dict[str, Decimal]:
    """Recoverable input VAT carried inside each asset account's gross debits.

    A bank entry is stored gross, so a debit to 220/221 includes VAT the company
    may reclaim — giving, per asset account, the most the register could
    legitimately sit *below* the GL.

    The split across a multi-line entry is NOT computed here: it is read from
    ``journal.split_entry_document_weights``, the same apportionment the VAT
    expansion and the ledger use. A local pro-rata looks equivalent and is not —
    it can spread VAT onto lines that carry none (e.g. interest) and leave an
    asset account short of its own share, enough to flag a register row that
    was exactly right.
    """
    from komptine.journal import split_entry_document_weights
    from komptine.vat import (
        NON_VAT_GRIDS,
        load_company_vat_policy,
        load_vat_deductibility_overrides,
        resolve_vat_deductibility,
    )

    yc, yp = _year_clause(conn, "je", "entry_date", year)
    rows = conn.execute(
        "SELECT jel.id AS line_id, jel.account_code, "
        "  dvl.vat_amount, dvl.vat_grid_code, d.id AS doc_id, d.document_date, "
        "  d.amount_incl_vat, a.allocated_amount "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "JOIN allocations a ON a.bank_transaction_id = je.bank_transaction_id "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        "JOIN document_vat_lines dvl ON dvl.document_id = d.id "
        f"WHERE je.bank_transaction_id IS NOT NULL AND jel.debit > '0'{yc} "
        "AND je.journal_code != 'OUV' "
        f"AND {depreciable_asset_sql('jel.account_code')}",
        yp,
    ).fetchall()
    if not rows:
        return {}

    weights = split_entry_document_weights(conn)
    overrides = load_vat_deductibility_overrides(conn)
    policy = load_company_vat_policy(conn)

    out: dict[str, Decimal] = defaultdict(Decimal)
    for r in rows:
        if r["vat_grid_code"] in NON_VAT_GRIDS:
            continue
        vat = Decimal(str(r["vat_amount"] or "0"))
        if vat <= 0:
            continue
        doc_abs = abs(Decimal(str(r["amount_incl_vat"])))
        alloc_abs = abs(Decimal(str(r["allocated_amount"])))
        proportion = alloc_abs / doc_abs if doc_abs else Decimal("1")
        weight = weights.get((r["line_id"], r["doc_id"]), Decimal("1"))
        deductibility = resolve_vat_deductibility(
            r["account_code"],
            overrides,
            on_date=r["document_date"],
            company_deductible=policy.deductible_on(r["document_date"]),
        )
        out[r["account_code"]] += (vat * proportion * weight * deductibility).quantize(
            Decimal("0.01")
        )
    return out


def _check_fixed_asset_register_coverage(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Warn when fixed-asset accounts carry debits not covered by the register."""
    desc = M_(
        "Compares debits posted to depreciable fixed-asset GL accounts (classes {classes}, "
        "excluding depreciation contra accounts) against the fixed-asset register. "
        "Class {financial_class} (financial fixed assets — participations, intercompany "
        "loans/receivables) "
        "is excluded: it is not depreciated and never enters the register. "
        "A mismatch means some asset purchases are not yet registered.",
        classes="20-27",
        financial_class="28",
    )
    check = functools.partial(
        AuditCheck, M_("Fixed-asset register coverage"), severity="warning", description=desc
    )
    yc_je, yp_je = _year_clause(conn, "je", "entry_date", year)
    yc_fa, yp_fa = _year_clause(conn, "fa", "acquisition_date", year)

    gl_rows = conn.execute(
        "SELECT jel.account_code, jel.debit, jel.credit "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        f"WHERE {depreciable_asset_sql('jel.account_code')}{yc_je} "
        "AND je.journal_code != 'OUV'",
        yp_je,
    ).fetchall()

    gl_debits: dict[str, Decimal] = defaultdict(Decimal)
    for r in gl_rows:
        gl_debits[r["account_code"]] += Decimal(r["debit"] or "0")

    recoverable = _recoverable_vat_on_asset_debits(conn, year)

    fa_rows = conn.execute(
        f"SELECT asset_account, acquisition_cost FROM fixed_assets fa WHERE is_void = 0{yc_fa}",
        yp_fa,
    ).fetchall()

    registered: dict[str, Decimal] = defaultdict(Decimal)
    for r in fa_rows:
        registered[r["asset_account"]] += Decimal(r["acquisition_cost"] or "0")

    # The GL debit is GROSS (entries are booked gross, VAT derived at read time);
    # a register row may legitimately hold either basis. A row linked to its bank
    # transaction stores the gross cost and nets the recoverable VAT at read time
    # (`FixedAsset.net_acquisition_cost`), while a row carved out of a partially
    # capitalised invoice — no bank link, so no read-time netting — must store the
    # VAT-exclusive cost or it would depreciate VAT it reclaimed. Both are correct,
    # so accept anything inside [gross - recoverable VAT, gross] and flag only a
    # register that reconciles on neither basis.
    mismatched = []
    for acct, d in sorted(gl_debits.items()):
        if d <= 0:
            continue
        reg = registered.get(acct, Decimal("0"))
        floor = d - recoverable.get(acct, Decimal("0"))
        if reg > d + Decimal("0.01") or reg < floor - Decimal("0.01"):
            mismatched.append((acct, d, reg))

    pending_count = conn.execute(
        "SELECT COUNT(*) AS n "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "WHERE jel.debit > '0' "
        f"  AND {depreciable_asset_sql('jel.account_code')}{yc_je} "
        "  AND je.journal_code != 'OUV' "
        "  AND je.bank_transaction_id IS NOT NULL "
        "  AND NOT EXISTS ("
        "    SELECT 1 FROM fixed_assets fa "
        "    WHERE fa.bank_transaction_id = je.bank_transaction_id "
        "    AND fa.is_void = 0)",
        yp_je,
    ).fetchone()["n"]

    if mismatched:
        parts = []
        for acct, d, reg in mismatched:
            parts.append(
                M_(
                    "{account}: GL debits={debits} EUR, register={registered} EUR (diff {diff})",
                    account=acct,
                    debits=f"{d:.2f}",
                    registered=f"{reg:.2f}",
                    diff=f"{d - reg:.2f}",
                )
            )
        if pending_count > 0:
            parts.append(M_("{count} pending entries awaiting registration", count=pending_count))
        return check(
            passed=False,
            details=join_messages("; ", parts),
        )
    return check(
        passed=True,
        details=M_(
            "All depreciable fixed-asset postings ({classes}) reconciled with the register",
            classes="20-27",
        ),
    )


def _fa_note_open_years(conn: Connection) -> list[int]:
    """Exercise-end years still open for BNB filing, ascending.

    The footing check re-derives what the deposit's legal assertions test, so
    it scans exactly the years a deposit can still change: every calendar year
    with journal activity that is not BNB-filed, collapsed onto exercise END
    years (a stub year of a merged first exercise is asserted on its end year,
    never on its own).
    """
    from komptine.biztax import exercise_for_year

    row = conn.execute(
        "SELECT MIN(entry_date) AS lo, MAX(entry_date) AS hi FROM journal_entries"
    ).fetchone()
    if not row or row["lo"] is None:
        return []
    filed = {
        int(r["year"])
        for r in conn.execute(
            "SELECT year FROM annual_filings WHERE bnb_filed_at IS NOT NULL"
        ).fetchall()
    }
    years: list[int] = []
    for y in load_closing(conn).exercises_touched(row["lo"], row["hi"]):
        if y in filed:
            continue
        end = exercise_for_year(conn, y)[-1]
        if end not in years and end not in filed:
            years.append(end)
    return sorted(years)


def _check_fa_note_ties_to_balance_sheet(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """The deposit's fixed-asset note must foot to the balance sheet, always.

    Re-derives the note movements exactly as the emitter does
    (``bnb.fa_note_movements`` — register costs netted by the balance sheet's
    own VAT atoms, depreciation finalised from the GL 2x9 accounts) and
    asserts the CBSO legal footings 21 = 8059 − 8129 and 22/27 = 8199 + 8259
    − 8329 against the computed balance sheet.  The BNB validator only runs
    these at deposit time — the latest possible moment; enforced continuously,
    a register cost that drifted from the ledger surfaces the day it appears,
    whatever the cause (e.g. a supplier refunds wrongly-charged VAT, the refund
    is credited to 221 and the register never learns of it — a small amount
    invisible to the coverage check, which is debit-only and carries a VAT-wide
    tolerance band).
    """
    from komptine.bnb import fa_note_movements
    from komptine.reports import balance_sheet

    name = M_("Fixed-asset note vs balance sheet")
    desc = M_(
        "Re-derives the annual accounts' fixed-asset note (bnb.fa_note_movements) and "
        "asserts the CBSO legal footings — intangibles {intangible_footing} and tangibles "
        "{tangible_footing} — against the computed balance sheet, for the "
        "audited year (or every exercise still open for BNB filing). The BNB validator "
        "only tests these at deposit time; a mismatch means the register, the ledger "
        "and the document VAT lines no longer tell one story (unregistered class-{asset_class} "
        "credit, stale register cost, dropped VAT atom).",
        intangible_footing="21 = 8059 − 8129",
        tangible_footing="22/27 = 8199 + 8259 − 8329",
        asset_class="2",
    )
    check = functools.partial(AuditCheck, name, severity="error", description=desc)

    if is_sole_proprietor(conn):
        return check(passed=True, details=M_("Not applicable"))
    if year is not None:
        from komptine.biztax import exercise_for_year

        exercise = exercise_for_year(conn, year)
        if exercise[-1] != year:
            return check(
                passed=True,
                details=M_(
                    "{year} is a stub year of the merged exercise "
                    "{first}–{last} — the note is asserted on {last}",
                    year=year,
                    first=exercise[0],
                    last=exercise[-1],
                ),
            )
        years = [year]
    else:
        years = _fa_note_open_years(conn)

    problems: list[str] = []
    failing_years: list[str] = []
    for y in years:
        try:
            fa = fa_note_movements(conn, y)
            bs = balance_sheet(conn, exercise_end(conn, y))
            iva_bs = Decimal("0")
            mva_bs = Decimal("0")
            for row in bs.assets:
                code = str(row.account_code)
                if code.startswith("21"):
                    iva_bs += Decimal(str(row.balance))
                elif code[:2] in ("22", "23", "24", "25", "26", "27"):
                    mva_bs += Decimal(str(row.balance))
        except Exception as exc:  # fail loud, but keep other years checked
            problems.append(M_("{year}: could not compute ({error})", year=y, error=str(exc)))
            failing_years.append(str(y))
            continue
        checks = (
            (
                M_(
                    "{footing} (intangible fixed assets)",
                    fr="{footing} (immobilisations incorporelles)",
                    footing="21 = 8059 − 8129",
                ),
                iva_bs,
                fa["iva"].nbv,
            ),
            (
                M_(
                    "{footing} (tangible fixed assets)",
                    fr="{footing} (immobilisations corporelles)",
                    footing="22/27 = 8199 + 8259 − 8329",
                ),
                mva_bs,
                fa["mva"].nbv,
            ),
        )
        for label, bs_val, note_val in checks:
            if abs(bs_val - note_val) > Decimal("0.01"):
                problems.append(
                    M_(
                        "{year}: {label}: balance sheet {balance_sheet} EUR vs note "
                        "{note} EUR (diff {diff})",
                        year=y,
                        label=label,
                        balance_sheet=f"{bs_val:.2f}",
                        note=f"{note_val:.2f}",
                        diff=f"{bs_val - note_val:.2f}",
                    )
                )
                if str(y) not in failing_years:
                    failing_years.append(str(y))

    if problems:
        return check(
            passed=False,
            details=join_messages("; ", problems),
            years=failing_years,
        )
    if year is not None:
        scope_txt = str(year)
    elif years:
        scope_txt = M_("open years {years}", years=", ".join(map(str, years)))
    else:
        scope_txt = M_("no open years")
    return check(
        passed=True,
        details=M_("Fixed-asset note foots to the balance sheet ({scope})", scope=scope_txt),
    )


def _register_vs_balance_sheet(conn: Connection, year: int) -> list[tuple[str, Decimal, Decimal]]:
    """``(account, balance sheet, register)`` for each account of the register they differ on.

    At the exercise's end an accumulated account holds the depreciation of the assets still
    held, prior and derived included, and an asset account their cost as the balance sheet
    carries it, net of the VAT it nets off. A sold asset holds nothing: the entry of the
    sale took its cost off at that value, and all of its depreciation. The cost is compared
    on the ledger, where that VAT is still in (it cancels out of both sides), with the note's
    own attribution of it (``bnb.fa_vat_by_asset``), and shown in the balance sheet's figures.
    """
    from komptine.bnb import fa_vat_by_asset
    from komptine.fixed_assets import accumulated_depreciation, list_assets
    from komptine.reports import balance_sheet

    assets = list_assets(conn)
    if not assets:
        return []
    end = exercise_end(conn, year)
    zero = Decimal("0")
    vat = fa_vat_by_asset(conn, year)
    #: Per asset account, what the ledger must hold; per accumulated account, minus the
    #: depreciation the balance sheet must show.
    cost: dict[str, Decimal] = {}
    depreciation: dict[str, Decimal] = {}
    for asset in assets:
        on_cost = cost.setdefault(asset.asset_account, zero)
        on_depreciation = depreciation.setdefault(asset.accumulated_account, zero)
        if asset.acquisition_date > end:
            continue
        if asset.disposal_date and asset.disposal_date <= end:
            # The sale credited the cost less the VAT netted off it: that VAT stays.
            cost[asset.asset_account] = on_cost + vat.get(asset.id, zero)
            continue
        booked = asset.acquisition_cost
        if not asset.bank_transaction_id:
            booked += vat.get(asset.id, zero)  # stored net of it, booked with it
        cost[asset.asset_account] = on_cost + booked
        depreciation[asset.accumulated_account] = on_depreciation - accumulated_depreciation(
            asset, year
        )

    ledger = dict.fromkeys(cost, zero)
    for r in conn.execute(
        f"SELECT jel.account_code, COALESCE({sql_money_sum('jel.debit')}, 0) AS debit, "
        f"COALESCE({sql_money_sum('jel.credit')}, 0) AS credit "
        "FROM journal_entry_lines jel JOIN journal_entries je ON je.id = jel.entry_id "
        f"WHERE jel.account_code IN ({','.join('?' for _ in cost)}) AND je.entry_date <= ? "
        "GROUP BY jel.account_code",
        [*cost, end],
    ).fetchall():
        ledger[r["account_code"]] = Decimal(str(r["debit"])) - Decimal(str(r["credit"]))
    shown = dict.fromkeys(cost.keys() | depreciation.keys(), zero)
    for row in balance_sheet(conn, end).assets:
        for part in row.subrows or (row,):
            if part.account_code in shown:
                shown[part.account_code] += Decimal(str(part.balance))

    differences = []
    for code in sorted(shown):
        # What the books hold beyond the register: the same on the ledger and on the sheet.
        excess = ledger[code] - cost[code] if code in cost else shown[code] - depreciation[code]
        if abs(excess) > Decimal("0.01"):
            differences.append((code, shown[code], shown[code] - excess))
    return differences


def _check_fixed_asset_register_vs_balance_sheet(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Each account of the register holds what the register says, at each exercise's end.

    The balance sheet balances whatever the register says, so only the register can tell
    that a sale date has no entry, that an entry took another amount off, or that one
    asset's depreciation sits on another's account. Per account, for a company and for a
    sole proprietor alike, and a failure stops the close (``year_close``).
    """
    name = M_("Fixed-asset register vs balance sheet")
    desc = M_(
        "Compares, account by account at the end of the audited exercise (or of every "
        "exercise still open for BNB filing), what the balance sheet holds on the register's "
        "asset and {contras} accounts with what the register says: the cost of the assets "
        "still held and their accumulated depreciation. A sold asset holds nothing: its "
        "entry takes its cost and all of its depreciation off, booked or left to the "
        "register. A difference means a sale without its entry, an entry with another "
        "amount, depreciation booked on another asset's account, or an asset on the account "
        "that the register does not hold (one of the opening balance, say): register it.",
        contras="2x9",
    )
    check = functools.partial(AuditCheck, name, severity="error", description=desc)
    years = [year] if year is not None else _fa_note_open_years(conn)
    problems: list[str] = []
    failing_years: list[str] = []
    for y in years:
        for code, shown, register in _register_vs_balance_sheet(conn, y):
            problems.append(
                M_(
                    "{year}: {account}: balance sheet {balance_sheet} EUR, register "
                    "{register} EUR (diff {diff})",
                    year=y,
                    account=code,
                    balance_sheet=f"{shown:.2f}",
                    register=f"{register:.2f}",
                    diff=f"{shown - register:.2f}",
                )
            )
            if str(y) not in failing_years:
                failing_years.append(str(y))
    if problems:
        return check(passed=False, details=join_messages("; ", problems), years=failing_years)
    return check(
        passed=True,
        details=M_("Every account of the fixed-asset register ties to the balance sheet"),
    )


def _class2_non_contra(alias: str) -> str:
    """SQL: ``alias.account_code`` is a depreciable asset account, not a contra."""
    return depreciable_asset_sql(f"{alias}.account_code")


def _check_class2_credits_without_register_event(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """A credit on a fixed-asset account is always an event the register must hear.

    A class-2 credit line (outside the 2x9 depreciation contras and the OUV
    opening) is a disposal, a transfer, or a cost adjustment — never routine.
    Each of those leaves a register trace: a disposal_date on an asset of that
    account, a class-2 debit in the same entry (transfer/activation), or a
    register asset on the credit's own bank transaction or on a transaction it
    is offset against (a supplier refund absorbed into the asset's cost; an
    unexplained small credit on 221 silently breaks the deposit's FA-note
    footing).  A credit with
    none of these is either an unrecorded register event or a mis-booking.
    """
    name = M_("Class-{asset_class} credits without register event", asset_class="2")
    desc = M_(
        "Lists credit lines on fixed-asset accounts (classes {classes}, excluding {contras} "
        "depreciation contras and {journal} openings) whose entry has no register "
        "explanation: no class-{asset_class} debit in the same entry (transfer), no register "
        "asset disposed that year on that account (disposal), and no register asset "
        "on the entry's own bank transaction or an offset-linked one (refund/"
        "adjustment absorbed into an asset's cost). Record the register event "
        "(disposal, cost adjustment + offset) or rebook the credit.",
        classes="20-27",
        contras="2x9",
        journal="OUV",
        asset_class="2",
    )
    check = functools.partial(AuditCheck, name, severity="warning", description=desc)
    yc_je, yp_je = _year_clause(conn, "je", "entry_date", year)
    jel = _class2_non_contra("jel")
    d = _class2_non_contra("d")
    year_sql = load_closing(conn).sql_year
    rows = conn.execute(
        "SELECT je.id AS entry_id, je.entry_date, je.description, "
        "       jel.account_code, jel.credit "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        f"WHERE CAST(jel.credit AS REAL) > 0 AND {jel} "
        f"AND je.journal_code != 'OUV'{yc_je} "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM journal_entry_lines d "
        f"  WHERE d.entry_id = je.id AND CAST(d.debit AS REAL) > 0 AND {d}"
        ") "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM fixed_assets fd "
        "  WHERE fd.is_void = 0 AND fd.asset_account = jel.account_code "
        f"  AND {year_sql('fd.disposal_date')} = {year_sql('je.entry_date')}"
        ") "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM fixed_assets fo "
        "  WHERE fo.is_void = 0 AND fo.bank_transaction_id = je.bank_transaction_id"
        ") "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM bank_transaction_offsets o "
        "  JOIN fixed_assets fp ON fp.is_void = 0 AND fp.bank_transaction_id = "
        "    CASE WHEN o.bank_transaction_id = je.bank_transaction_id "
        "         THEN o.offset_transaction_id ELSE o.bank_transaction_id END "
        "  WHERE je.bank_transaction_id IS NOT NULL "
        "  AND (o.bank_transaction_id = je.bank_transaction_id "
        "       OR o.offset_transaction_id = je.bank_transaction_id)"
        ") "
        "ORDER BY je.entry_date, je.id",
        yp_je,
    ).fetchall()

    if rows:
        parts = [
            f"entry {r['entry_id']} ({r['entry_date']}) {r['account_code']} "
            f"credit {Decimal(r['credit']):.2f} EUR — {(r['description'] or '')[:60]}"
            for r in rows
        ]
        return check(
            passed=False,
            details=M_(
                "{count} unexplained class-{asset_class} credits: {credits}",
                count=len(rows),
                asset_class="2",
                credits="; ".join(parts),
            ),
            years=_years_from(conn, (r["entry_date"] for r in rows)),
        )
    return check(
        passed=True,
        details=M_(
            "Every class-{asset_class} credit line is explained by a register event",
            asset_class="2",
        ),
    )


def _check_fixed_asset_depreciation_booked(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Flag depreciation bookings the read-time injection cannot reconcile.

    **The register is the plan; the journal is optional.** Reports inject
    ``max(0, expected − booked)`` per depreciation account
    (:func:`fixed_assets.depreciation_shortfall_by_account`), so a year with
    an empty journal still reports exactly the register's expectation. A
    routine year-end 63x OD is therefore *not required* and its absence is
    not a finding — booking one only displaces injection, changing no
    reported figure. In practice a manual 63x entry is exceptional, typically a
    disposal catch-up ("Amortissement <année> jusqu'à cession").

    "Expected but nothing booked" is not an error: that is how every
    correctly-run year looks. The check catches the two cases where the journal
    and the injection actually disagree, both of which misstate the P&L:

    - **Off-register account** (error): a dotation booked on a 630x account
      the register does not name. The injection tops up the register's own
      account in full — blind to the stray entry — so the charge is counted
      twice. Comparing totals over all 630x accounts would hide it, because
      the injection only ever looks at the register's own account.
    - **Over-booking** (warning): booked exceeds the register's expectation
      on its own account. The shortfall floors at zero rather than going
      negative, so the excess flows straight through to the P&L.

    Booked *below* the expectation is not a finding: the injection covers the
    difference exactly, which is how a disposal catch-up behaves.

    Only evaluated when ``year`` is given — the expectation is inherently
    annual.
    """
    name = M_("Fixed-asset depreciation booked")
    desc = M_(
        "Reports inject the register's depreciation as max(0, expected - booked) per "
        "depreciation account, so an empty journal still reports the full expectation "
        "and a routine year-end {charges} {journal} is not required — its absence is NOT a "
        "finding. "
        "Flagged instead: a dotation booked on a {dotations} account the register does not "
        "name (error — the injection tops up the register's account regardless, so the "
        "charge is counted twice), and booking more than the register expects on its "
        "own account (warning — the shortfall floors at zero, so the excess reaches the "
        "P&L). Booking less is fine: injection covers the rest, which is what a disposal "
        "catch-up looks like. An empty register with nonzero fixed-asset balances "
        "({classes}, gross) warns that a first-year import was not itemised.",
        charges="63x",
        journal="OD",
        dotations="630x",
        classes="20-27",
    )
    check = functools.partial(AuditCheck, name, severity="error", description=desc)
    if year is None:
        return check(
            passed=True,
            details=M_("Not evaluated without a year (annual expectation)"),
        )

    from komptine.fixed_assets import depreciation_for_year, list_assets

    assets = list_assets(conn)  # non-void only

    if not assets:
        # Empty register: fine unless the B/S carries gross fixed assets
        # (classes 20-27, excluding 2x9 contra and class-28 financial fixed
        # assets — same scoping as the register-coverage check).  Opening
        # (OUV) entries count: an un-itemised first-year import is exactly
        # what this catches.
        fa_rows = conn.execute(
            "SELECT jel.debit, jel.credit "
            "FROM journal_entry_lines jel "
            "JOIN journal_entries je ON je.id = jel.entry_id "
            f"WHERE {depreciable_asset_sql('jel.account_code')} "
            "AND je.entry_date <= ?",
            (exercise_end(conn, year),),
        ).fetchall()
        fa_balance = sum(
            (Decimal(r["debit"] or "0") - Decimal(r["credit"] or "0") for r in fa_rows),
            Decimal("0"),
        )
        if abs(fa_balance) > Decimal("0.01"):
            return check(
                passed=False,
                severity="warning",
                details=M_(
                    "B/S carries {amount} EUR of fixed assets ({classes}) at "
                    "{date} but the register is empty — first-year import "
                    "not itemised?",
                    amount=f"{fa_balance:.2f}",
                    classes="20-27",
                    date=exercise_end(conn, year),
                ),
            )
        return check(
            passed=True,
            details=M_("No fixed assets registered and no fixed-asset balances"),
        )

    # Per-account, matching the injection's own scope: it tops up
    # max(0, expected - booked) for each account the REGISTER names.
    expected_by_account: dict[str, Decimal] = defaultdict(Decimal)
    for a in assets:
        expected_by_account[a.depreciation_account] += depreciation_for_year(a, year)
    expected = sum(expected_by_account.values(), Decimal("0"))

    yc, yp = _year_clause(conn, "je", "entry_date", year)
    booked_by_account: dict[str, Decimal] = defaultdict(Decimal)
    for r in conn.execute(
        "SELECT jel.account_code, jel.debit, jel.credit "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        f"WHERE jel.account_code LIKE '630%'{yc} "
        "AND je.journal_code != 'OUV'",
        yp,
    ).fetchall():
        booked_by_account[r["account_code"]] += Decimal(r["debit"] or "0") - Decimal(
            r["credit"] or "0"
        )

    # What the reports will actually inject, per the register's own accounts.
    shortfall = sum(
        (
            max(Decimal("0"), exp - booked_by_account.get(acct, Decimal("0")))
            for acct, exp in expected_by_account.items()
        ),
        Decimal("0"),
    )

    # Booked on a 630x account the register does not name. Where the register
    # still has a shortfall to inject, that injection is blind to the stray
    # entry and the charge lands in the P&L twice — an error. With nothing left
    # to inject there is no double count, but the charge is still unexplained
    # by the register, so it warns instead.
    off_register = {
        acct: amount
        for acct, amount in booked_by_account.items()
        if acct not in expected_by_account and amount != 0
    }
    if off_register:
        detail = ", ".join(
            f"{acct} {amount:.2f} EUR" for acct, amount in sorted(off_register.items())
        )
        named = ", ".join(sorted(expected_by_account)) or M_("none")
        if shortfall > Decimal("0.01"):
            return check(
                passed=False,
                details=M_(
                    "Dotations booked on {dotations} account(s) the FA register does not name: "
                    "{detail} (register depreciates via {named}). Report-time injection "
                    "still tops up {shortfall} EUR on the register's own account and "
                    "is blind to these, so the charge is counted twice in the P&L — "
                    "rebook onto the register's account.",
                    dotations="630x",
                    detail=detail,
                    named=named,
                    shortfall=f"{shortfall:.2f}",
                ),
            )
        return check(
            passed=False,
            severity="warning",
            details=M_(
                "Dotations booked on {dotations} account(s) the FA register does not name: "
                "{detail} (register depreciates via {named}). Nothing is being injected, "
                "so this is not double-counted — but the register does not explain it.",
                dotations="630x",
                detail=detail,
                named=named,
            ),
        )

    # Over-booked on the register's own account: the shortfall floors at zero,
    # so the excess reaches the P&L. Only meaningful where the register has an
    # expectation to exceed — expected == 0 is the carry-over/fully-depreciated
    # case, where the journal is the only source and must be trusted.
    over = {
        acct: booked_by_account.get(acct, Decimal("0")) - exp
        for acct, exp in expected_by_account.items()
        if exp > 0 and booked_by_account.get(acct, Decimal("0")) - exp > Decimal("0.01")
    }
    if over:
        detail = join_messages(
            ", ",
            (
                M_(
                    "{account}: booked {booked} EUR vs register {expected} EUR (excess {excess})",
                    account=acct,
                    booked=f"{booked_by_account[acct]:.2f}",
                    expected=f"{expected_by_account[acct]:.2f}",
                    excess=f"{excess:.2f}",
                )
                for acct, excess in sorted(over.items())
            ),
        )
        return check(
            passed=False,
            severity="warning",
            details=M_(
                "More depreciation booked than the FA register expects for {year}: "
                "{detail}. The injected shortfall floors at zero, so the excess "
                "flows through to the P&L.",
                year=year,
                detail=detail,
            ),
        )

    booked = sum(booked_by_account.values(), Decimal("0"))
    if expected == 0:
        details = M_("Register expects no dotations for the year (fully depreciated or carry-over)")
    elif booked == 0:
        details = M_(
            "{expected} EUR expected per the FA register, none booked — "
            "injected in full at report time (no year-end {journal} required)",
            expected=f"{expected:.2f}",
            journal="OD",
        )
    else:
        details = M_(
            "{expected} EUR expected per the FA register, {booked} EUR booked, "
            "remainder injected at report time",
            expected=f"{expected:.2f}",
            booked=f"{booked:.2f}",
        )
    return check(
        passed=True,
        details=details,
    )


def _check_vat_expansion_consistency(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Verify VAT-expanded journal entries balance and base + VAT = gross.

    Uses bulk SQL queries instead of per-entry expand_entry_vat calls.
    The invariant: scaled (base+VAT) from document VAT lines must not
    exceed the entry's non-bank target line amount — otherwise expansion
    would inflate totals and break the balance.
    """
    desc = M_(
        "For journal entries linked to documents with VAT lines, verifies that "
        "the VAT-expanded entry still balances and that base + VAT equals the "
        "original gross amount."
    )
    check = functools.partial(
        AuditCheck, M_("VAT expansion consistency"), severity="error", description=desc
    )
    yc, yp = _year_clause(conn, "je", "entry_date", year)

    # 1. Per-entry documented total from VAT allocation chain,
    #    scaled by allocation proportion.  Excludes entries where all
    #    VAT amounts are zero (expand_entry_vat returns unchanged).
    vat_rows = conn.execute(
        "SELECT je.id AS entry_id, "
        "  SUM("
        "    (CAST(dvl.base_amount AS REAL)"
        "     + CAST(dvl.vat_amount AS REAL))"
        "    * ABS(CAST(a.allocated_amount AS REAL))"
        "    / MAX(ABS(CAST(d.amount_incl_vat AS REAL)), 0.001)"
        "  ) AS total_documented "
        "FROM journal_entries je "
        "JOIN allocations a ON a.bank_transaction_id = je.bank_transaction_id "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        "JOIN document_vat_lines dvl ON dvl.document_id = d.id "
        f"WHERE 1=1{yc} "
        "GROUP BY je.id "
        "HAVING MAX(ABS(CAST(dvl.vat_amount AS REAL))) > 0",
        yp,
    ).fetchall()
    if not vat_rows:
        return check(
            passed=True,
            details=M_("No entries with VAT expansion data to check"),
        )

    entry_ids = [r["entry_id"] for r in vat_rows]
    documented: dict[int, Decimal] = {
        r["entry_id"]: Decimal(str(r["total_documented"])).quantize(Decimal("0.01"))
        for r in vat_rows
    }
    placeholders = ",".join("?" * len(entry_ids))

    # 2. Per-entry target line total: non-bank lines' debit/credit sums.
    #    Bank account code comes from bank_transactions.account_code.
    target_rows = conn.execute(
        "SELECT jel.entry_id, "
        f"  {sql_money_sum('jel.debit')} AS target_d, "
        f"  {sql_money_sum('jel.credit')} AS target_c "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        f"WHERE jel.entry_id IN ({placeholders}) "
        "  AND jel.account_code != bt.account_code "
        "GROUP BY jel.entry_id",
        entry_ids,
    ).fetchall()
    targets: dict[int, Decimal] = {
        r["entry_id"]: max(
            Decimal(str(r["target_d"])),
            Decimal(str(r["target_c"])),
        )
        for r in target_rows
    }

    # 3. Check: total_documented must not exceed target line amount.
    mismatched: list[int] = []
    for eid in entry_ids:
        target = targets.get(eid)
        if target is None:
            continue
        doc_total = documented[eid]
        if doc_total > target + Decimal("0.01"):
            mismatched.append(eid)

    if mismatched:
        ids = ", ".join(str(i) for i in mismatched[:10])
        return check(
            passed=False,
            details=M_(
                "{count} entries with base+VAT exceeding gross: {ids}",
                count=len(mismatched),
                ids=ids,
            ),
        )
    return check(
        passed=True,
        details=M_("{count} entries with VAT expansion verified", count=len(entry_ids)),
    )


def _check_documents_missing_vat_lines(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Flag documents with non-zero VAT but no document_vat_lines rows."""
    desc = M_(
        "Flags documents that have a non-zero vat_amount but no rows in "
        "document_vat_lines. Without VAT lines, the VAT return cannot include "
        "these documents and journal entries won't expand correctly."
    )
    check = functools.partial(
        AuditCheck, M_("Documents with VAT but no VAT lines"), severity="warning", description=desc
    )
    yc, yp = _year_clause(conn, "d", "document_date", year)
    rows = conn.execute(
        "SELECT d.id, d.supplier_or_customer, d.document_number, d.vat_amount "
        "FROM documents d "
        "LEFT JOIN document_vat_lines dvl ON dvl.document_id = d.id "
        "WHERE d.is_void = 0 "
        "  AND d.vat_amount IS NOT NULL "
        f"  AND d.vat_amount != '0' AND d.vat_amount != '0.00'{yc} "
        "  AND dvl.id IS NULL",
        yp,
    ).fetchall()

    if rows:
        sample = ", ".join(
            f"{r['id'][:12]} ({r['supplier_or_customer']} {r['document_number']})"
            for r in rows[:10]
        )
        suffix = M_(" (and {count} more)", count=len(rows) - 10) if len(rows) > 10 else ""
        return check(
            passed=False,
            details=M_(
                "{count} documents have non-zero vat_amount but no "
                "document_vat_lines: {sample}{suffix}",
                count=len(rows),
                sample=sample,
                suffix=suffix,
            ),
        )
    return check(
        passed=True,
        details=M_("All documents with VAT have document_vat_lines"),
    )


def _check_vat_cap_inheritance(conn: Connection, year: int | None = None) -> AuditCheck:
    """Warn when active sub-accounts silently inherit a VAT-deductibility cap.

    ``DNA_VAT_DEDUCTIBILITY`` (vat.py) caps input-VAT deductibility by greedy
    prefix match, so any longer sub-account inherits its prefix's cap unless an
    explicit decision covers the relevant dates. Silent
    inheritance strands reclaimable input VAT (e.g. a six-digit fees account under
    6131 inheriting the 6131 events 0% cap), so every inherited cap on an
    account with journal activity in the year must be an explicit, auditable
    decision — nobody should have to remember to check.
    """
    command = (
        "komptine accounts set-vat-deductibility <code> <rate> "
        "--effective-from YYYY-MM-DD --basis <basis> --username <user>"
    )
    desc = M_(
        "A sub-account inherits the input VAT cap of its prefix (e.g. {account} events, 0%). "
        "This check flags activity without a decision covering its VAT date. "
        "Record the documented rate with '{command}' or rebook on the correct account.",
        account="6131",
        command=command,
    )
    check = functools.partial(
        AuditCheck,
        M_("VAT cap inherited without confirmation"),
        severity="warning",
        description=desc,
    )
    from komptine.vat import (
        DNA_VAT_DEDUCTIBILITY,
        load_company_vat_policy,
        load_vat_deductibility_overrides,
        vat_override_on,
    )

    policy = load_company_vat_policy(conn)
    no_deduction = (
        not policy.any_deductible_in(*load_closing(conn).bounds(year))
        if year is not None
        else policy.never_deductible
    )
    if no_deduction:
        return check(
            passed=True,
            details=M_(
                "Company has 0% input VAT deductibility (exempt/franchise/non-VAT-registered); "
                "per-account VAT caps do not apply"
            ),
        )

    yc, yp = _year_clause(conn, "je", "entry_date", year)
    rows = conn.execute(
        "SELECT jel.account_code, COUNT(DISTINCT jel.id) AS n_lines, MAX(acc.label) AS label, "
        "MIN(COALESCE(d.document_date, edl.vat_date, je.entry_date)) AS first_activity "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "LEFT JOIN accounts acc ON acc.code = jel.account_code "
        "LEFT JOIN allocations a ON a.bank_transaction_id = je.bank_transaction_id "
        "LEFT JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        "LEFT JOIN entry_document_links edl ON edl.entry_id = je.id "
        f"WHERE 1=1{yc} "
        "GROUP BY jel.account_code "
        "ORDER BY jel.account_code",
        yp,
    ).fetchall()

    # Tolerates the table being absent (older DBs) → {} → every active
    # capped sub-account is reported, exactly as if no decision was made.
    overrides = load_vat_deductibility_overrides(conn)

    flagged: list[str] = []
    for r in rows:
        code = r["account_code"]
        if vat_override_on(code, overrides, r["first_activity"]) is not None:
            continue
        for prefix, rate in DNA_VAT_DEDUCTIBILITY.items():
            if code.startswith(prefix):
                # The exact capped account itself is the cap, not an
                # inheritance — only longer sub-accounts are flagged.
                if len(code) > len(prefix):
                    flagged.append(
                        M_(
                            "{account} ({label}): inherits the "
                            "{rate}% cap from prefix {prefix}, "
                            "{lines} line(s)",
                            account=code,
                            label=r["label"] or "?",
                            rate=f"{rate * 100:.0f}",
                            prefix=prefix,
                            lines=r["n_lines"],
                        )
                    )
                # Greedy: first matching prefix wins (mirrors
                # vat.resolve_vat_deductibility).
                break

    if flagged:
        preview = join_messages("; ", flagged[:10])
        suffix = M_(" (and {count} more)", count=len(flagged) - 10) if len(flagged) > 10 else ""
        return check(
            passed=False,
            details=M_(
                "{count} sub-account(s) inherit a VAT-deductibility cap "
                "without an explicit decision: {preview}{suffix} — confirm with "
                "'{command}' (rate 0/0.35 "
                "to confirm the cap, 1.0 for full deduction) or rebook to the "
                "correct account",
                count=len(flagged),
                preview=preview,
                suffix=suffix,
                command=command,
            ),
        )
    return check(
        passed=True,
        details=M_("No active sub-account inherits a VAT-deductibility cap unconfirmed"),
    )


def _check_documents_without_entity(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Warn about non-void documents with no entity linked."""
    desc = M_(
        "Flags documents that have no entity_id set. Documents without an entity "
        "cannot participate in automatic matching and may indicate incomplete data entry."
    )
    check = functools.partial(
        AuditCheck, M_("Documents without entity"), severity="warning", description=desc
    )
    yc, yp = _year_clause(conn, "d", "document_date", year)
    rows = conn.execute(
        "SELECT COUNT(*) as cnt FROM documents d "
        f"WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0 AND d.entity_id IS NULL{yc}",
        yp,
    ).fetchall()
    count = rows[0]["cnt"] if rows else 0
    if count > 0:
        return check(
            passed=False,
            details=M_("{count} documents have no entity linked", count=count),
        )
    return check(
        passed=True,
        details=M_("All documents are linked to an entity"),
    )


def _check_allocated_docs_without_entity(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Error when allocated documents have no entity linked."""
    desc = M_(
        "Flags documents that are matched to bank transactions (via allocations) "
        "but have no entity_id set. This is a data integrity issue — the matching "
        "engine should not produce allocations for entity-less documents."
    )
    check = functools.partial(
        AuditCheck, M_("Allocated docs without entity"), severity="error", description=desc
    )
    yc, yp = _year_clause(conn, "d", "document_date", year)
    rows = conn.execute(
        "SELECT d.id, d.supplier_or_customer, d.document_number, d.document_date, "
        "       bt.id AS tx_id, bt.counterparty_name "
        "FROM allocations a "
        "JOIN documents d ON d.id = a.document_id "
        "JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        f"WHERE d.entity_id IS NULL AND d.is_void = 0{yc} "
        "ORDER BY d.document_date",
        yp,
    ).fetchall()
    if rows:
        samples = [
            f"{r['supplier_or_customer'] or '?'} #{r['document_number'] or '?'} "
            f"(doc {r['id'][:8]}… ↔ tx {r['tx_id']})"
            for r in rows[:10]
        ]
        suffix = M_(" (+{count} more)", count=len(rows) - 10) if len(rows) > 10 else ""
        return check(
            passed=False,
            details=M_(
                "{count} allocated documents have no entity: {samples}{suffix}",
                count=len(rows),
                samples="; ".join(samples),
                suffix=suffix,
            ),
        )
    return check(
        passed=True,
        details=M_("All allocated documents have an entity linked"),
    )


def _check_unmapped_supplier_names(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Warn about document supplier names not mapped to any entity."""
    desc = M_(
        "Flags document supplier/customer names that are not linked to any entity. "
        "Unmapped names prevent automatic matching of documents to bank transactions."
    )
    check = functools.partial(
        AuditCheck, M_("Unmapped supplier names"), severity="warning", description=desc
    )
    yc, yp = _year_clause(conn, "d", "document_date", year)
    rows = conn.execute(
        "SELECT DISTINCT d.supplier_or_customer "
        "FROM documents d "
        "LEFT JOIN entities e ON e.name = d.supplier_or_customer "
        "LEFT JOIN entity_aliases ea ON ea.alias = d.supplier_or_customer "
        "WHERE d.is_void = 0 "
        "  AND d.entity_id IS NULL "
        f"  AND d.supplier_or_customer != ''{yc} "
        "  AND e.id IS NULL "
        "  AND ea.id IS NULL "
        "ORDER BY d.supplier_or_customer",
        yp,
    ).fetchall()

    if rows:
        names = [r["supplier_or_customer"] for r in rows]
        preview = ", ".join(names[:20])
        suffix = M_(" (and {count} more)", count=len(names) - 20) if len(names) > 20 else ""
        return check(
            passed=False,
            details=M_(
                "{count} supplier names not mapped to an entity: {preview}{suffix}",
                count=len(names),
                preview=preview,
                suffix=suffix,
            ),
        )
    return check(
        passed=True,
        details=M_("All supplier names map to an entity"),
    )


#: A supplier's year is flagged from this many documents that nothing uses...
_UNLINKED_DOCS_MIN = 5
#: ...when they are also at least this many times its bank transactions that year.
_UNLINKED_DOCS_PER_TX = 3


def _check_unlinked_documents_outnumber_bank_txs(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Warn when a supplier's year holds far more unused documents than bank transactions.

    Per supplier and calendar year, the live purchase documents that no allocation
    and no entry link uses are set against the supplier's bank transactions that
    year.  Five or more, and three times the transactions or more, is rarely a
    matching backlog: it is documents that are not this company's purchases —
    copies, statements or reminders read as invoices, another company's invoices,
    invoices someone else paid.  A document a payment or an entry uses is
    left out, so several invoices settled by one transfer pass, and so is a copy
    already marked as a duplicate.  A year no bank transaction falls in is not
    compared: a document dated before the first statement has nothing to be set
    against.
    """
    name = M_("Unlinked supplier documents outnumber bank transactions")
    desc = M_(
        "Per supplier and calendar year, counts the live purchase documents (invoices, "
        "purchase credit notes, receipts) that no payment allocation and no entry link "
        "uses, copies marked as duplicates left out, and flags the year when there are "
        "at least {minimum} and at least {ratio} times the "
        "supplier's bank transactions that year: usually copies, statements or reminders "
        "read as invoices, another company's invoices, or invoices someone else paid. "
        "A year without any bank transaction is not compared.",
        minimum=_UNLINKED_DOCS_MIN,
        ratio=_UNLINKED_DOCS_PER_TX,
    )
    check = functools.partial(AuditCheck, name, severity="warning", description=desc)
    dc, dp = _year_clause(conn, "d", "document_date", year)
    tc, tp = _year_clause(conn, "bt", "tx_date", year)
    year_sql = load_closing(conn).sql_year
    rows = conn.execute(
        "WITH unlinked AS ("
        f"  SELECT d.entity_id, {year_sql('d.document_date')} AS yr, "
        "    COUNT(*) AS n_docs"
        "  FROM documents d"
        "  WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0"
        "    AND d.duplicate_of IS NULL AND d.entity_id IS NOT NULL"
        "    AND d.document_type IN"
        "      ('purchase_invoice', 'credit_note_purchase_reversal', 'receipt')"
        "    AND NOT EXISTS (SELECT 1 FROM allocations a WHERE a.document_id = d.id)"
        "    AND NOT EXISTS (SELECT 1 FROM entry_document_links l WHERE l.document_id = d.id)"
        f"{dc}"
        f"  GROUP BY d.entity_id, {year_sql('d.document_date')}"
        "), txs AS ("
        f"  SELECT bt.entity_id, {year_sql('bt.tx_date')} AS yr, "
        "    COUNT(*) AS n_txs"
        "  FROM bank_transactions bt"
        f"  WHERE bt.entity_id IS NOT NULL{tc}"
        f"  GROUP BY bt.entity_id, {year_sql('bt.tx_date')}"
        ") "
        "SELECT u.yr, e.name, u.n_docs, COALESCE(t.n_txs, 0) AS n_txs "
        "FROM unlinked u "
        "JOIN entities e ON e.id = u.entity_id "
        "LEFT JOIN txs t ON t.entity_id = u.entity_id AND t.yr = u.yr "
        "WHERE u.n_docs >= ? AND u.n_docs >= ? * COALESCE(t.n_txs, 0) "
        "  AND EXISTS (SELECT 1 FROM bank_transactions s "
        f"              WHERE {year_sql('s.tx_date')} = u.yr) "
        "ORDER BY u.yr, u.n_docs DESC, e.name",
        [*dp, *tp, _UNLINKED_DOCS_MIN, _UNLINKED_DOCS_PER_TX],
    ).fetchall()
    if not rows:
        return check(
            passed=True,
            details=M_(
                "No supplier has far more unlinked documents than bank transactions in a year"
            ),
        )
    shown = join_messages(
        "; ",
        (
            M_(
                "{year} {name}: {documents} unlinked document(s), "
                "{transactions} bank transaction(s)",
                year=r["yr"],
                name=r["name"],
                documents=r["n_docs"],
                transactions=r["n_txs"],
            )
            for r in rows[:20]
        ),
    )
    more = M_(" … and {count} more", count=len(rows) - 20) if len(rows) > 20 else ""
    return check(
        passed=False,
        details=M_(
            "{count} supplier-year(s) to look at: {shown}{more}",
            count=len(rows),
            shown=shown,
            more=more,
        ),
        years=_years_from(conn, (r["yr"] for r in rows)),
    )


def _check_wage_redistribution(
    conn: Connection,
    year: int | None = None,
    today: datetime.date | None = None,
) -> AuditCheck:
    """Check that a wage redistribution OD entry exists when account 62 has activity.

    Every year that moved cash through the lump account must end in one of three
    states: redistributed, still running, or declared payroll-free by the user.

    The exemption may never be derived from the ledger.  The redistribution is
    what writes the 620/621/623 lines, so "this year shows no remuneration" is
    just "this year has no redistribution" restated — a gate on it passes exactly
    the years the check exists to catch.  Nor can the books tell a
    company with staff from one without: both can show the same counterparty
    (the social secretariat) on the same account.  So the question is put to
    the user, and their answer is stored with a reason and a validator
    (:func:`komptine.year_close.declare_no_payroll_year`).
    """
    from komptine.year_close import class62_activity, load_no_payroll_declaration

    desc = M_(
        "When payroll costs are booked to the lump-sum account {account}, an annual "
        "redistribution {journal} entry must split it into sub-accounts "
        "(gross wages, employer ONSS, directors' fees, etc.). "
        "Entries booked directly to sub-accounts ({sub_accounts}) do not need "
        "redistribution. "
        "A year that paid no wages at all — e.g. transit payments to the social "
        "secretariat by a company without staff — has nothing to redistribute, "
        "but the books cannot tell that apart from real "
        "payroll: say so with `{command}` and the "
        "reason is kept with the year.",
        account="62",
        journal="OD",
        sub_accounts="621, 623, …",
        command="komptine wage no-payroll --year YYYY --reason ...",
    )
    check = functools.partial(
        AuditCheck, M_("Wage redistribution"), severity="warning", description=desc
    )
    current = exercise_of(conn, (today or datetime.date.today()).isoformat())
    activity = class62_activity(conn, year)

    if not activity:
        return check(
            passed=True,
            details=M_("No class {account_class} activity", account_class="62"),
        )

    resolved: list[str] = []
    missing: list[str] = []
    for activity_year in sorted(activity):
        total = activity[activity_year]
        if activity_year >= current:
            resolved.append(
                M_(
                    "{year}: {total} still running — the redistribution is a year-end entry",
                    year=activity_year,
                    total=total,
                )
            )
            continue
        redist = conn.execute(
            "SELECT entry_id FROM wage_redistributions WHERE year = ?",
            (activity_year,),
        ).fetchone()
        if redist:
            resolved.append(
                M_(
                    "{year}: {total} redistributed (entry {entry})",
                    year=activity_year,
                    total=total,
                    entry=redist["entry_id"],
                )
            )
            continue
        declaration = load_no_payroll_declaration(conn, activity_year)
        if declaration:
            resolved.append(
                M_(
                    "{year}: {total} declared payroll-free by {user} — {explanation}",
                    year=activity_year,
                    total=total,
                    user=declaration["validated_by"],
                    explanation=declaration["explanation"],
                )
            )
            continue
        missing.append(f"{activity_year}: {total}")

    if missing:
        return check(
            passed=False,
            details=M_(
                "Class {account_class} has activity but no wage redistribution entry — "
                "{missing}. Book the annual ventilation, or if the year "
                "paid no wages say so: {command}",
                account_class="62",
                missing="; ".join(missing),
                command="komptine wage no-payroll --year YYYY --reason ...",
            ),
        )

    return check(
        passed=True,
        details=join_messages("; ", resolved),
    )


def _check_accrual_drift(conn: Connection, year: int | None = None) -> AuditCheck:
    """Surface accruals whose frozen amount no longer matches the underlying tx."""
    desc = M_(
        "An accrual OD entry freezes net_base x percentage at creation time, while the "
        "bank entry's own P&L line is VAT-expanded at read time. Matching or unmatching a "
        "document on an accrued transaction — or rebooking it to another account — leaves "
        "the frozen amount stale, so the deferred cost no longer equals the cost it defers. "
        "Recreating the accrual clears the drift."
    )
    check = functools.partial(
        AuditCheck, M_("Accrual drift"), severity="warning", description=desc, scope="annual"
    )
    if year is None:
        return check(
            passed=True,
            details=M_("Not checked (no year scope)"),
        )

    from komptine.year_close import accrual_drift_audit

    drifted = accrual_drift_audit(conn, year)
    if not drifted:
        return check(
            passed=True,
            details=M_("All accruals touching {year} match their transaction", year=year),
        )

    lines = []
    for d in drifted:
        who = d["counterparty_name"] or f"TX #{d['bank_transaction_id']}"
        if d["error"]:
            lines.append(f"#{d['id']} {who}: {d['error']}")
        else:
            lines.append(
                M_(
                    "#{id} {who} ({account}): stored {stored} EUR "
                    "vs expected {expected} EUR (delta {delta})",
                    id=d["id"],
                    who=who,
                    account=d["pnl_account"],
                    stored=d["stored_amount"],
                    expected=d["expected_amount"],
                    delta=d["delta"],
                )
            )
    return check(
        passed=False,
        details=M_(
            "{count} accrual(s) drifted from their transaction: {lines}",
            count=len(drifted),
            lines=join_messages("; ", lines),
        ),
    )


# ---------------------------------------------------------------------------
# Global checks — always check all data regardless of year
# ---------------------------------------------------------------------------


def _check_orphaned_lines(conn: Connection) -> AuditCheck:
    """Check for journal entry lines referencing non-existent entries."""
    desc = M_(
        "Detects journal entry lines whose parent entry no longer exists. "
        "Orphaned lines suggest a failed or incomplete deletion."
    )
    check = functools.partial(
        AuditCheck, M_("Orphaned lines"), severity="error", description=desc, scope="global"
    )
    row = conn.execute(
        "SELECT COUNT(*) as cnt FROM journal_entry_lines jel "
        "LEFT JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE je.id IS NULL"
    ).fetchone()
    count = row["cnt"]
    if count > 0:
        # No year: the line lost the entry that dated it.
        return check(
            passed=False,
            details=M_(
                "{count} orphaned journal entry lines found "
                "(undatable — the parent entry that carried the date is gone)",
                count=count,
            ),
        )
    return check(
        passed=True,
        details=M_("No orphans"),
    )


def _check_orphaned_allocations(conn: Connection) -> AuditCheck:
    """Check for allocations referencing non-existent transactions or documents."""
    desc = M_(
        "Detects allocations that reference a bank transaction or document "
        "that no longer exists. Indicates broken links from deletions."
    )
    check = functools.partial(
        AuditCheck, M_("Orphaned allocations"), severity="error", description=desc, scope="global"
    )
    rows = conn.execute(
        "SELECT COALESCE(bt.tx_date, d.document_date) AS dt FROM allocations a "
        "LEFT JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        "LEFT JOIN documents d ON d.id = a.document_id "
        "WHERE bt.id IS NULL OR d.id IS NULL"
    ).fetchall()
    count = len(rows)
    if count > 0:
        # The year comes from whichever side survived; both gone ⇒ "?".
        years = _years_from(conn, (r["dt"] for r in rows))
        return check(
            passed=False,
            details=M_(
                "{count} orphaned allocations found (years: {years})",
                count=count,
                years=", ".join(years),
            ),
            years=years,
        )
    return check(
        passed=True,
        details=M_("No orphans"),
    )


def _check_attributed_but_unbooked(conn: Connection) -> AuditCheck:
    """Flag bank transactions that had a journal entry deleted but never recreated."""
    desc = M_(
        "Detects bank transactions that once had a journal entry (appear in "
        "entry_deletions) but currently have none — unless fully explained "
        "by offsets. A previously attributed transaction that lost its entry "
        "means the booking was incorrectly deleted."
    )
    check = functools.partial(
        AuditCheck,
        M_("Attributed but unbooked transactions"),
        severity="error",
        description=desc,
        scope="global",
    )
    rows = conn.execute(
        "SELECT DISTINCT bt.id, bt.amount, bt.tx_date, "
        "  COALESCE(off.offset_total, '0') AS offset_total "
        "FROM bank_transactions bt "
        "JOIN entry_deletions ed ON ed.bank_transaction_id = bt.id "
        "LEFT JOIN ("
        f"  SELECT bt_id, {sql_money_sum('amount')} AS offset_total FROM ("
        "    SELECT bank_transaction_id AS bt_id, amount "
        "    FROM bank_transaction_offsets "
        "    UNION ALL "
        "    SELECT offset_transaction_id AS bt_id, amount "
        "    FROM bank_transaction_offsets"
        "  ) GROUP BY bt_id"
        ") off ON off.bt_id = bt.id "
        "WHERE bt.id NOT IN ("
        "  SELECT bank_transaction_id FROM journal_entries "
        "  WHERE bank_transaction_id IS NOT NULL"
        ")"
    ).fetchall()
    flagged = [
        (r["id"], str(exercise_of(conn, r["tx_date"])) if r["tx_date"] else "????")
        for r in rows
        if Decimal(str(r["offset_total"])) < abs(Decimal(r["amount"]))
    ]
    if flagged:
        year_counts = Counter(year for _, year in flagged)
        year_summary = ", ".join(f"{year}: {cnt}" for year, cnt in sorted(year_counts.items()))
        ids = ", ".join(str(tid) for tid, _ in flagged[:20])
        suffix = M_(" (and {count} more)", count=len(flagged) - 20) if len(flagged) > 20 else ""
        return check(
            passed=False,
            details=M_(
                "{count} previously-booked bank transactions lost their "
                "journal entry (by year: {by_year}): {ids}{suffix}",
                count=len(flagged),
                by_year=year_summary,
                ids=ids,
                suffix=suffix,
            ),
            years=sorted(year_counts),
        )
    return check(
        passed=True,
        details=M_("No previously-booked transactions are missing entries"),
    )


def _check_implied_vat_on_offset_txs(conn: Connection) -> AuditCheck:
    """Flag implied-VAT targets that also have offsets (double explanation)."""
    desc = M_(
        "An implied-VAT link injects the source document's VAT (and grid bases) "
        "into the target transaction's period. If the target also has offsets, "
        "the payment is (partly) cancelled by another bank transaction and the "
        "VAT is double-counted — the real payment's own allocation already "
        "carries it. set_implied_vat/create_offset refuse this combination; "
        "rows flagged here need cleanup (clear the "
        "implied link or remove the offset)."
    )
    check = functools.partial(
        AuditCheck,
        M_("Implied VAT on offset transactions"),
        severity="warning",
        description=desc,
        scope="global",
    )
    rows = conn.execute(
        "SELECT iv.bank_transaction_id AS tx_id, bt.tx_date, bt.amount "
        "FROM bank_transaction_implied_vat iv "
        "JOIN bank_transactions bt ON bt.id = iv.bank_transaction_id "
        "WHERE EXISTS ("
        "  SELECT 1 FROM bank_transaction_offsets o "
        "  WHERE o.bank_transaction_id = iv.bank_transaction_id "
        "     OR o.offset_transaction_id = iv.bank_transaction_id"
        ") ORDER BY bt.tx_date"
    ).fetchall()
    if rows:
        ids = ", ".join(str(r["tx_id"]) for r in rows[:20])
        suffix = M_(" (and {count} more)", count=len(rows) - 20) if len(rows) > 20 else ""
        years = _years_from(conn, (r["tx_date"] for r in rows))
        return check(
            passed=False,
            details=M_(
                "{count} implied-VAT targets also have offsets "
                "(VAT counted for cancelled payments) in {years}: {ids}{suffix}",
                count=len(rows),
                years=", ".join(years),
                ids=ids,
                suffix=suffix,
            ),
            years=years,
        )
    return check(
        passed=True,
        details=M_("No implied-VAT target has offsets"),
    )


def _check_over_explained_offsets(conn: Connection) -> AuditCheck:
    """Flag offset-involved txs where allocations + offsets exceed the amount."""
    desc = M_(
        "A bank transaction's explanations (document allocations + offsets) "
        "must never exceed its amount. The domain functions enforce this "
        "natively (allocation ceilings count offsets; create_offset caps at "
        "the remaining capacity), so a violation means rows were written "
        "directly to the database. Fix by removing the redundant offset (when "
        "the allocations are the real explanation) or the wrong allocation."
    )
    check = functools.partial(
        AuditCheck,
        M_("Offset over-explanation"),
        severity="error",
        description=desc,
        scope="global",
    )
    rows = conn.execute(
        "SELECT bt.id, bt.amount, bt.tx_date, "
        f"  COALESCE((SELECT {sql_money_sum('a.allocated_amount')} FROM allocations a "
        "            WHERE a.bank_transaction_id = bt.id), '0') AS alloc_total, "
        f"  COALESCE((SELECT {sql_money_sum('o.amount')} FROM bank_transaction_offsets o "
        "            WHERE o.bank_transaction_id = bt.id "
        "               OR o.offset_transaction_id = bt.id), '0') AS offset_total "
        "FROM bank_transactions bt "
        "WHERE EXISTS (SELECT 1 FROM bank_transaction_offsets o "
        "              WHERE o.bank_transaction_id = bt.id "
        "                 OR o.offset_transaction_id = bt.id)"
    ).fetchall()
    tolerance = Decimal("0.01")
    flagged: list[str] = []
    flagged_dates: list[str] = []
    for r in rows:
        excess = (
            Decimal(str(r["alloc_total"]))
            + Decimal(str(r["offset_total"]))
            - abs(Decimal(r["amount"]))
        )
        if excess > tolerance:
            flagged.append(f"tx {r['id']} ({r['tx_date']}, over-explained by {excess:+.2f})")
            flagged_dates.append(r["tx_date"])
    if flagged:
        preview = "; ".join(flagged[:10])
        suffix = M_(" (and {count} more)", count=len(flagged) - 10) if len(flagged) > 10 else ""
        years = _years_from(conn, flagged_dates)
        return check(
            passed=False,
            details=M_(
                "{count} offset-involved txs over-explained in {years}: {preview}{suffix}",
                count=len(flagged),
                years=", ".join(years),
                preview=preview,
                suffix=suffix,
            ),
            years=years,
        )
    return check(
        passed=True,
        details=M_("No offset-involved tx exceeds its amount"),
    )


def _check_excluded_documents_still_linked(conn: Connection) -> AuditCheck:
    """Flag not-invoice documents that still fund a payment AND carry real VAT."""
    name = M_("Excluded documents still funding a payment")
    desc = M_(
        "A document flagged not_invoice_or_assimilated is excluded from every "
        "VAT computation, yet an allocation or an entry-document link keeps it "
        "attached to a payment as its pièce justificative. When the document "
        "carries real VAT-return grids that combination is a silent loss: the "
        "transaction reads as documented while its VAT leaves the return, and "
        "the coverage page stops listing the real invoice as missing. "
        "A VAT-NEUTRAL document (all lines vat 0, only {grids} grids "
        "or none) is deliberately fine here and not flagged — a tax demand or "
        "an avertissement-extrait de rôle is not an invoice yet is genuinely "
        "the pièce for its payment, and it moves no figure. "
        "documents.set_not_invoice_or_assimilated enforces exactly this rule; "
        "rows flagged here were written outside the guard (raw SQL). Fix by "
        "releasing the link (the payment then shows as undocumented, which it "
        "is), by re-gridding the document to {grids} at vat 0 if it "
        "really is not an invoice, or by clearing the flag when it is.",
        grids="TAX/OTHER/WRITEOFF",
    )
    check = functools.partial(
        AuditCheck, name, severity="warning", description=desc, scope="global"
    )
    rows = conn.execute(
        "SELECT d.id, d.supplier_or_customer, d.document_date, "
        "  (SELECT COUNT(*) FROM allocations a WHERE a.document_id = d.id) AS n_alloc, "
        "  (SELECT COUNT(*) FROM entry_document_links e WHERE e.document_id = d.id) AS n_edl "
        "FROM documents d "
        "WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 1 "
        "  AND (EXISTS (SELECT 1 FROM allocations a WHERE a.document_id = d.id) "
        "    OR EXISTS (SELECT 1 FROM entry_document_links e WHERE e.document_id = d.id)) "
        "ORDER BY d.document_date"
    ).fetchall()
    from komptine.vat import document_is_vat_neutral

    flagged = [r for r in rows if not document_is_vat_neutral(conn, r["id"])]
    if flagged:
        preview = "; ".join(
            f"{r['id'][:8]} {(r['supplier_or_customer'] or '?')[:24]} {r['document_date']} "
            f"({r['n_alloc']} alloc, {r['n_edl']} link)"
            for r in flagged[:10]
        )
        suffix = M_(" (and {count} more)", count=len(flagged) - 10) if len(flagged) > 10 else ""
        years = _years_from(conn, (r["document_date"] for r in flagged))
        return check(
            passed=False,
            details=M_(
                "{count} not_invoice_or_assimilated documents with VAT-return "
                "grids still fund a payment (document years: {years}): "
                "{preview}{suffix}",
                count=len(flagged),
                years=", ".join(years),
                preview=preview,
                suffix=suffix,
            ),
            years=years,
        )
    neutral = len(rows)
    return check(
        passed=True,
        details=M_(
            "No excluded document with VAT-return grids funds a payment{neutral}",
            neutral=(
                M_(" ({count} attached but VAT-neutral — fine)", count=neutral) if neutral else ""
            ),
        ),
    )


def _check_offset_account_divergence(conn: Connection) -> AuditCheck:
    """Flag offset pairs whose two sides are booked to different accounts."""
    desc = M_(
        "An offset is a wash: its two gross journal entries must net inside "
        "the same non-{bank_class} account. Diverging accounts gross up both P&L lines "
        "(and per-account DNA, fiche and BNB figures); if one side is a "
        "balance-sheet account the net result is wrong by the offset amount. "
        "create_offset refuses diverging booked pairs; rows flagged here "
        "were created while a side was unbooked — rebook "
        "one side or replace the offset with per-side document allocations.",
        bank_class="55",
    )
    check = functools.partial(
        AuditCheck,
        M_("Offset account symmetry"),
        severity="warning",
        description=desc,
        scope="global",
    )
    rows = conn.execute(
        "SELECT o.id, o.bank_transaction_id AS tx1, o.offset_transaction_id AS tx2, "
        "  bt1.tx_date AS date1, bt2.tx_date AS date2 "
        "FROM bank_transaction_offsets o "
        "LEFT JOIN bank_transactions bt1 ON bt1.id = o.bank_transaction_id "
        "LEFT JOIN bank_transactions bt2 ON bt2.id = o.offset_transaction_id "
        "ORDER BY o.id"
    ).fetchall()
    diverging: list[str] = []
    diverging_dates: list[str] = []
    for r in rows:
        sets = []
        for tx_id in (r["tx1"], r["tx2"]):
            acc_rows = conn.execute(
                "SELECT DISTINCT jel.account_code FROM journal_entries je "
                "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
                "WHERE je.bank_transaction_id = ? AND jel.account_code NOT LIKE '55%'",
                (tx_id,),
            ).fetchall()
            sets.append({a["account_code"] for a in acc_rows})
        if sets[0] and sets[1] and sets[0] != sets[1]:
            diverging.append(
                f"offset {r['id']} (tx {r['tx1']} {r['date1']} → {sorted(sets[0])} vs "
                f"tx {r['tx2']} {r['date2']} → {sorted(sets[1])})"
            )
            # Both legs count: a wash can straddle a year boundary, and the
            # later year is as affected as the earlier one.
            diverging_dates.extend([r["date1"], r["date2"]])
    if diverging:
        preview = "; ".join(diverging[:5])
        suffix = M_(" (and {count} more)", count=len(diverging) - 5) if len(diverging) > 5 else ""
        years = _years_from(conn, diverging_dates)
        return check(
            passed=False,
            details=M_(
                "{count} offset pairs booked to diverging accounts in {years}: {preview}{suffix}",
                count=len(diverging),
                years=", ".join(years),
                preview=preview,
                suffix=suffix,
            ),
            years=years,
        )
    return check(
        passed=True,
        details=M_("All booked offset pairs net inside the same account"),
    )


def _check_mangled_document_numbers(conn: Connection) -> AuditCheck:
    """Flag invoice numbers a spreadsheet wrecked into scientific notation.

    Excel renders any all-digit cell over 11 characters as ``2.02E+13``, and the
    true number cannot be read back out of it. Such a document no longer matches
    the accountant's journal, a search, or the paper in the file. It arrives
    through CSV/XLSX import paths, so it can recur silently — hence a check
    rather than a one-off clean-up.
    """
    from komptine.documents import find_mangled_document_numbers

    desc = M_(
        "Flags documents whose number is scientific-notation wreckage ({example}) "
        "left by a spreadsheet. Repair with `{command}`, "
        "which restores the number from the accountant's journal booking when it "
        "formats back to exactly the stored value.",
        example="2.02E+13",
        command="komptine doc repair-numbers --apply",
    )
    check = functools.partial(
        AuditCheck,
        M_("Mangled invoice numbers"),
        severity="warning",
        description=desc,
        scope="global",
    )
    found = find_mangled_document_numbers(conn)
    if not found:
        return check(
            passed=True,
            details=M_("No document number was wrecked by a spreadsheet"),
        )
    fixable = [f for f in found if f["recovered"]]
    preview = "; ".join(
        f"{(f['supplier'] or '?')[:22]} {f['document_date']} {f['mangled']}" for f in found[:5]
    )
    suffix = M_(" (and {count} more)", count=len(found) - 5) if len(found) > 5 else ""
    years = _years_from(conn, (f["document_date"] for f in found))
    return check(
        passed=False,
        details=M_(
            "{count} document(s) carry a spreadsheet-wrecked number, "
            "{fixable} recoverable from the journal archive "
            "(document years: {years}): {preview}{suffix}",
            count=len(found),
            fixable=len(fixable),
            years=", ".join(years),
            preview=preview,
            suffix=suffix,
        ),
        years=years,
    )


def _check_deducted_invoices_missing_from_komptine(
    conn: Connection, year: int | None = None
) -> AuditCheck:
    """Alarm: a journal booking carries deducted input VAT and matches no invoice held by komptine.

    This is the one thing the journal archive must shout about.  Every other
    comparison between komptine and the accountant's books is informational — this
    one concerns a condition of the deduction: deducting input VAT requires
    holding the invoice (art. 3 §1, 1° AR n°3).  It is also the only case where
    the missing data is komptine's to supply: the invoice exists somewhere (the
    accountant booked it from a copy), it simply is not in komptine.

    A booking counts as an alarm when it deducted VAT (a 411 line) and matching
    resolved it to no komptine document.  Bookings with no deduction are silent —
    a pièce not held for VAT that was never claimed costs nothing.

    Tolerates the archive being absent (no journals imported ⇒ nothing to say).
    """
    desc = M_(
        "Lists purchase-journal bookings that carry deducted input VAT and match "
        "no invoice held in {product}. Holding the invoice is a condition of the "
        "deduction (art. 3 §1, 1° AR n°3). Import the missing invoice, or correct "
        "the booking.",
        product=display_name(),
    )
    try:
        rows = conn.execute(
            "SELECT year, period, booking_no, document_number, supplier, deducted_vat "
            "FROM accountant_journal_bookings "
            "WHERE matched_document_id IS NULL "
            "  AND deducted_vat IS NOT NULL AND deducted_vat NOT IN ('0', '0.00') "
            + ("AND year = ? " if year else "")
            + "ORDER BY CAST(deducted_vat AS REAL) DESC",
            (year,) if year else (),
        ).fetchall()
    except OperationalError:
        rows = []  # archive table absent: no journals imported yet

    total = Decimal("0")
    for r in rows:
        try:
            total += Decimal(str(r["deducted_vat"]))
        except (ValueError, ArithmeticError):
            continue

    scope = "annual" if year else "global"
    check = functools.partial(
        AuditCheck,
        M_("Deducted invoices missing from {product}", product=display_name()),
        severity="error",
        description=desc,
        scope=scope,
    )
    if not rows:
        return check(
            passed=True,
            details=M_(
                "Every deduction in the accountant's journals matches an invoice held in {product}",
                product=display_name(),
            ),
        )
    preview = "; ".join(
        f"{r['year']}-{r['period'] or '?'} n°{r['document_number'] or '?'} "
        f"{(r['supplier'] or 'unknown supplier')[:28]} {r['deducted_vat']}"
        for r in rows[:5]
    )
    suffix = M_(" (and {count} more)", count=len(rows) - 5) if len(rows) > 5 else ""
    # The archive's `year` is the RETURN period the deduction was declared in,
    # not the invoice date — that is the year whose VAT position is exposed.
    years = _years_from(conn, (r["year"] for r in rows))
    return check(
        passed=False,
        details=M_(
            "{count} journal bookings carry {total} EUR of deducted input VAT and match "
            "no invoice held in {product} (declaration years: {years}): {preview}{suffix}",
            count=len(rows),
            total=total,
            product=display_name(),
            years=", ".join(years),
            preview=preview,
            suffix=suffix,
        ),
        years=years,
    )


def _check_valid_account_references(conn: Connection) -> AuditCheck:
    """Check all journal entry lines reference existing accounts."""
    desc = M_(
        "Checks that every account code used in journal entry lines exists "
        "in the Chart of Accounts. Missing accounts indicate a misconfiguration."
    )
    check = functools.partial(
        AuditCheck,
        M_("Valid account references"),
        severity="error",
        description=desc,
        scope="global",
    )
    rows = conn.execute(
        "SELECT je.entry_date AS dt, jel.account_code AS code "
        "FROM journal_entry_lines jel "
        "LEFT JOIN accounts acc ON acc.code = jel.account_code "
        "LEFT JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE acc.code IS NULL"
    ).fetchall()
    count = len(rows)
    if count > 0:
        years = _years_from(conn, (r["dt"] for r in rows))
        codes = sorted({r["code"] for r in rows if r["code"]})
        suffix = M_(" (and {count} more)", count=len(codes) - 10) if len(codes) > 10 else ""
        return check(
            passed=False,
            details=M_(
                "{count} lines reference non-existent accounts in {years}: {preview}{suffix}",
                count=count,
                years=", ".join(years),
                preview=", ".join(codes[:10]),
                suffix=suffix,
            ),
            years=years,
        )
    return check(
        passed=True,
        details=M_("All accounts valid"),
    )


_DEPRECIATION_LABEL = ("amort", "afschrijv", "depreciation")


def _check_seeded_chart_labels(conn: Connection) -> AuditCheck:
    """Accounts that carry a label an earlier bundled chart gave a code whose meaning differs.

    Seeding inserts missing codes and never touches an existing one, so a
    database seeded with an earlier chart keeps, for instance, 691 «Dotation à la
    réserve légale» (the PCMN 691 is the dotation à l'apport, and that is the
    rubric komptine files it on) or 2800 «Amort. frais d'établissement (-)» (class
    28 is financial fixed assets). A label is not a figure, so a stale one is a
    warning; an amount sitting on such an account may be in the wrong rubric.

    A class-28 account labelled as depreciation that carries a balance at a
    year-end is an error: rubric 28 and note 6.1.3 file it as a negative
    financial fixed asset (depreciation belongs on the ``<asset>9`` contra).
    """
    from komptine.accounts import describe_stale_seed_label, superseded_seed_labels

    name = M_("Seeded chart labels")
    desc = M_(
        "Names the accounts that keep a label an earlier bundled chart ({command}) gave "
        "them, for a code whose PCMN meaning — and the rubric {product}"
        " files "
        "it on — differs (accounts.SUPERSEDED_SEED_LABELS): relabel them, and rebook "
        "what was posted by the earlier meaning. A class-{rubric} account labelled as depreciation "
        "with a year-end balance is an error: rubric {rubric} files it as a negative financial "
        "fixed asset.",
        command="komptine accounts seed",
        product=display_name(),
        rubric="28",
    )
    check = functools.partial(
        AuditCheck, name, severity="warning", description=desc, scope="global"
    )
    stale = superseded_seed_labels(conn)

    dep_28 = [
        r["code"]
        for r in conn.execute(
            "SELECT code, label FROM accounts WHERE code LIKE '28%' ORDER BY code"
        ).fetchall()
        if any(word in (r["label"] or "").lower() for word in _DEPRECIATION_LABEL)
    ]
    codes = sorted({s.code for s in stale} | set(dep_28))
    lines_by_code: dict[str, list] = defaultdict(list)
    if codes:
        ph = ",".join("?" for _ in codes)
        for r in conn.execute(
            "SELECT jel.account_code, je.entry_date, jel.debit, jel.credit "
            "FROM journal_entry_lines jel "
            "JOIN journal_entries je ON je.id = jel.entry_id "
            f"WHERE jel.account_code IN ({ph}) "
            "ORDER BY je.entry_date",
            codes,
        ).fetchall():
            lines_by_code[r["account_code"]].append(r)

    def _years_with_balance(code: str) -> list[str]:
        """Year-ends at which the account's cumulative balance is not zero."""
        balance = Decimal("0")
        by_year: dict[int, Decimal] = {}
        for r in lines_by_code.get(code, []):
            balance += Decimal(r["debit"] or "0") - Decimal(r["credit"] or "0")
            by_year[exercise_of(conn, r["entry_date"])] = balance
        if not by_year:
            return []
        out: list[str] = []
        running = Decimal("0")
        for y in range(min(by_year), max(by_year) + 1):
            running = by_year.get(y, running)
            if abs(running) >= Decimal("0.01"):
                out.append(str(y))
        return out

    misfiled = {code: _years_with_balance(code) for code in dep_28}
    misfiled = {code: years for code, years in misfiled.items() if years}
    if not stale and not misfiled:
        return check(
            passed=True,
            details=M_("No account keeps a superseded seed label"),
        )

    parts: list[str] = []
    years: set[str] = set()
    for code, ys in sorted(misfiled.items()):
        parts.append(
            M_(
                "{account} is labelled as depreciation and carries a balance at the end of "
                "{years}: rubric {rubric} files it as a negative financial fixed asset",
                account=code,
                years=", ".join(ys),
                rubric="28",
            )
        )
        years.update(ys)
    for s in stale:
        posted = _years_from(conn, (r["entry_date"] for r in lines_by_code.get(s.code, [])))
        tail = M_(", posted in {years}", years=", ".join(posted)) if posted else M_(", no posting")
        parts.append(
            M_(
                "superseded seed label {label}{tail}",
                label=describe_stale_seed_label(s),
                tail=tail,
            )
        )
        years.update(posted)
    return check(
        passed=False,
        severity="error" if misfiled else "warning",
        details=join_messages("; ", parts),
        years=sorted(years),
    )


def _check_balance_sheet_equation(conn: Connection, max_year: int | None = None) -> AuditCheck:
    """Verify assets = liabilities + equity for each fiscal year.

    When ``max_year`` is given, only years up to and including that year are
    checked — a future-year imbalance should not block closing an earlier year.
    """
    desc = M_(
        "Computes the balance sheet for each year with journal activity and "
        "verifies that total assets equals total liabilities plus equity. "
        "A mismatch indicates a bug in VAT expansion, depreciation, or "
        "other derived adjustments."
    )
    check = functools.partial(
        AuditCheck, M_("Balance sheet equation"), severity="error", description=desc, scope="global"
    )

    from komptine.reports import balance_sheet

    year_sql = load_closing(conn).sql_year("entry_date")
    if max_year is not None:
        years = conn.execute(
            f"SELECT DISTINCT {year_sql} AS yr FROM journal_entries "
            "WHERE entry_date <= ? ORDER BY yr",
            (exercise_end(conn, max_year),),
        ).fetchall()
    else:
        years = conn.execute(
            f"SELECT DISTINCT {year_sql} AS yr FROM journal_entries ORDER BY yr"
        ).fetchall()

    if not years:
        return check(
            passed=True,
            details=M_("No journal entries to check"),
        )

    threshold = Decimal("0.01")
    failures: list[str] = []
    failed_years: list[str] = []
    for row in years:
        yr = row["yr"]
        bs = balance_sheet(conn, exercise_end(conn, yr))
        # Round to cents before comparing: balance_sheet sums via CAST(... AS
        # REAL), so sub-cent float noise (e.g. 0.010000000002) can otherwise tip
        # a true <=1-cent rounding just past the threshold and flag a phantom
        # imbalance.  Annual accounts are presented to the cent.
        diff = (bs.total_assets - bs.total_liabilities_equity).quantize(Decimal("0.01"))
        if abs(diff) > threshold:
            failures.append(f"{yr}: diff={diff}")
            failed_years.append(str(yr))

    if failures:
        return check(
            passed=False,
            details=M_("Assets ≠ Liabilities+Equity: {failures}", failures="; ".join(failures)),
            years=_years_from(conn, failed_years),
        )
    return check(
        passed=True,
        details=M_("Balance sheet balances for {count} year(s)", count=len(years)),
    )


def derived_component_residuals(
    conn: Connection,
    year: int,
) -> dict[str, Decimal]:
    """Per-component symmetry residuals for one calendar year.

    komptine never posts depreciation or non-EUR revaluation to the journal: it
    derives the balance-sheet effect and the P&L charge **separately** at read
    time.  A posted double entry cannot disagree with itself, but two derived
    halves can — and did (a sold asset kept accumulating
    depreciation while its charge was zero).  Every such component must satisfy

        Δ(balance-sheet contribution) == P&L flow for the year

    and each value below is that identity's residual, so **zero is correct**.
    A non-zero residual names the component responsible for a balance-sheet
    imbalance instead of leaving an unattributed aggregate to hunt by hand.

    Returns ``{component: residual}``.  Components whose inputs are unavailable
    (no position register, no fixed assets) are simply absent.
    """
    residuals: dict[str, Decimal] = {}
    prev_end, end = exercise_end(conn, year - 1), exercise_end(conn, year)

    # --- Sub-cent GL amounts ----------------------------------------------
    # The balance sheet quantizes each account's balance to the cent while the
    # P&L carries full precision into the result, so a line that is not a whole
    # number of cents lands on one side only.  E.g. a line written with crypto
    # precision (three or six decimals) leaves the account a fraction of a cent off.
    rows = conn.execute(
        "SELECT jel.debit AS deb, jel.credit AS cred "
        "FROM journal_entry_lines jel JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE je.entry_date >= ? AND je.entry_date <= ? "
        "AND (jel.original_currency IS NULL OR jel.original_currency = 'EUR')",
        load_closing(conn).bounds(year),
    ).fetchall()
    lost = Decimal("0")
    for r in rows:
        for raw in (r["deb"], r["cred"]):
            value = Decimal(str(raw or "0"))
            lost += value.quantize(Decimal("0.01")) - value
    residuals["gl_sub_cent"] = lost

    # --- Fixed-asset depreciation -----------------------------------------
    try:
        from komptine.fixed_assets import (
            accumulated_by_account,
            depreciation_shortfall_by_account,
        )

        opening = sum(accumulated_by_account(conn, prev_end).values(), Decimal("0"))
        closing = sum(accumulated_by_account(conn, end).values(), Decimal("0"))
        charge = sum(
            depreciation_shortfall_by_account(conn, exercise_start(conn, year), end).values(),
            Decimal("0"),
        )
        residuals["depreciation"] = (closing - opening) - charge
    except Exception:  # noqa: BLE001 - a missing register is not a discrepancy
        pass

    # --- Non-EUR positions -------------------------------------------------
    # Two identities, because the balance sheet and the P&L read the position
    # register through *different* entry points: the B/S sums
    # all_position_carrying (which filters on closed_date) while the P&L is
    # driven by net_position_carrying (which does not, relying on a closed
    # position carrying zero remaining quantity).  Both must agree.
    try:
        from komptine.positions import (
            all_position_carrying,
            funding_into_positions,
            net_position_carrying,
            position_pnl_breakdown,
        )
        from komptine.reports import _signed_position_carrying

        totals, _ = all_position_carrying(conn, end)
        bs_side = sum(_signed_position_carrying(conn, totals, end).values(), Decimal("0"))
        residuals["positions_basis"] = bs_side - net_position_carrying(conn, end)

        flow = position_pnl_breakdown(conn, exercise_start(conn, year), end)
        signed_flow = Decimal("0")
        for code, amount in flow.items():
            row = conn.execute(
                "SELECT account_type FROM accounts WHERE code = ?", (code,)
            ).fetchone()
            # Income adds to the result, expense subtracts.
            signed_flow += amount if (row and row["account_type"] == "income") else -amount
        expected = (
            net_position_carrying(conn, end)
            - net_position_carrying(conn, prev_end)
            - funding_into_positions(conn, exercise_start(conn, year), end)
        )
        residuals["positions_flow"] = signed_flow - expected
    except Exception:  # noqa: BLE001 - no position register is not a discrepancy
        pass

    return residuals


#: Art. 7:229 CSA: an NV whose net assets fall below the legal minimum capital
#: may be dissolved by the court at the request of any interested party.
_NV_MINIMUM_CAPITAL = Decimal("61500")


_EQUITY_RUBRICS = ("10", "11", "12", "13", "14", "15")


def net_assets(
    liabilities_equity: list[tuple[str, Decimal]], assets: list[tuple[str, Decimal]]
) -> Decimal:
    """Net assets in the sense of art. 7:212 / 5:142 CSA, from balance-sheet rows.

    Rows are ``(account_code, balance)`` pairs of a raw balance sheet. Equity
    (rubrics 10–15, the year's result included) less the unamortised formation
    expenses (20) and research & development (210), which the Code excludes
    from the net assets the alarm-bell tests measure.
    """
    equity = sum((b for code, b in liabilities_equity if code[:2] in _EQUITY_RUBRICS), Decimal("0"))
    excluded = sum((b for code, b in assets if code.startswith(("20", "210"))), Decimal("0"))
    return (equity - excluded).quantize(Decimal("0.01"))


def _year_end_rows(conn: Connection, year: int, snapshots: dict[int, str]):
    """``(liabilities_equity, assets)`` rows of the balance sheet at ``year``-12-31.

    A closed year reads its CURRENT snapshot — the frozen figures its accounts
    were filed on, and no recomputation (a remote balance sheet costs tens of
    seconds per year); an open year is computed live.
    """
    if year in snapshots:
        bs = json.loads(snapshots[year])
        return (
            [(r["account_code"], Decimal(str(r["balance"]))) for r in bs["liabilities_equity"]],
            [(r["account_code"], Decimal(str(r["balance"]))) for r in bs["assets"]],
        )
    from komptine.reports import balance_sheet

    live = balance_sheet(conn, exercise_end(conn, year))
    return (
        [(r.account_code, r.balance) for r in live.liabilities_equity],
        [(r.account_code, r.balance) for r in live.assets],
    )


def _check_net_assets_alarm(conn: Connection, max_year: int | None = None) -> AuditCheck:
    """Flag every fiscal year-end at which net assets trip an alarm-bell procedure.

    NV (``legal_form`` ``kap``): below ½ of capital (art. 7:228 al. 1 — general
    meeting within two months, special report of the board), below ¼ (al. 4 —
    dissolution by a quarter of the votes), below €61.500 (art. 7:229 —
    judicial dissolution). SRL (``app``): negative net assets (art. 5:153).
    An SNC/VOF or SComm/CommV (``company.is_partnership``) is given neither:
    both procedures sit in the books of the SA and of the SRL, and Book 4 of the
    code, which governs a partnership, has none.
    A warning, and deliberately not a year-close gate: the books are not
    wrong, but each flagged year owes a documented procedure — and a company
    that trips it every year would only learn to override the gate.
    """
    from komptine.biztax import fiscal_exercises_through

    name = M_("Net assets alarm bell (art. 7:228 / 7:229 / 5:153 CSA)")
    desc = M_(
        "At each fiscal year-end, compares net assets (equity less unamortised "
        "formation and R&D costs, art. 7:212 CSA) with the alarm-bell thresholds: "
        "NV below ½ or ¼ of capital or below {minimum}; SRL negative. Each flagged "
        "year needs its general meeting and special report. Closed years are read "
        "from their snapshot.",
        minimum="€61.500",
    )
    check = functools.partial(
        AuditCheck, name, severity="warning", description=desc, scope="global"
    )
    if is_sole_proprietor(conn):
        return check(passed=True, details=M_("Not applicable"))
    last = conn.execute("SELECT MAX(entry_date) AS d FROM journal_entries").fetchone()
    if last is None or last["d"] is None:
        return check(
            passed=True,
            details=M_("No journal entries to check"),
        )
    row = conn.execute("SELECT value FROM company_info WHERE key = 'legal_form'").fetchone()
    legal_form = row["value"] if row else None
    if legal_form not in ("kap", "app"):
        return check(
            passed=False,
            details=M_(
                "company_info.legal_form is {value} — expected {nv} (NV) or {srl} "
                "(SRL); the applicable alarm-bell rule cannot be chosen",
                value=repr(legal_form),
                nv="'kap'",
                srl="'app'",
            ),
            years=["?"],
        )
    from komptine.company import is_partnership

    if is_partnership(conn):
        return check(
            passed=True,
            details=M_(
                "An SNC/VOF or SComm/CommV: the alarm-bell procedures of the SA/NV "
                "(art. 7:228, 7:229 CSA) and of the SRL/BV (art. 5:153 CSA) are not "
                "applied to it"
            ),
        )
    through = exercise_of(conn, last["d"])
    if max_year is not None:
        through = min(through, max_year)
    snapshots = {
        r["year"]: r["balance_sheet_json"]
        for r in conn.execute(
            "SELECT year, balance_sheet_json FROM year_snapshots WHERE superseded_at IS NULL"
        ).fetchall()
    }

    failures: list[str] = []
    failed_years: list[str] = []
    for exercise in fiscal_exercises_through(conn, through):
        year = exercise[-1]
        liabilities_equity, assets = _year_end_rows(conn, year, snapshots)
        net = net_assets(liabilities_equity, assets)
        tripped: list[str] = []
        if legal_form == "app":
            if net < 0:
                tripped.append(
                    M_("negative net assets → art. 5:153", fr="actif net négatif → art. 5:153")
                )
        else:
            capital = sum(
                (b for code, b in liabilities_equity if code.startswith("10")), Decimal("0")
            )
            if net < capital / 2:
                tripped.append(
                    M_("< ½ capital ({amount}) → art. 7:228 al. 1", amount=f"{capital / 2:.2f}")
                )
            if net < capital / 4:
                tripped.append(
                    M_("< ¼ capital ({amount}) → art. 7:228 al. 4", amount=f"{capital / 4:.2f}")
                )
            if net < _NV_MINIMUM_CAPITAL:
                tripped.append(M_("< {minimum} → art. 7:229", minimum=str(_NV_MINIMUM_CAPITAL)))
        if tripped:
            failures.append(
                M_(
                    "{year}: net assets {net} — {tripped}",
                    fr="{year}: actif net {net} — {tripped}",
                    year=year,
                    net=net,
                    tripped=join_messages(", ", tripped),
                )
            )
            failed_years.append(str(year))

    if failures:
        return check(
            passed=False,
            details=join_messages("; ", failures),
            years=_years_from(conn, failed_years),
        )
    return check(
        passed=True,
        details=M_("Net assets above every threshold"),
    )


def _check_debt_maturity_reassessed(conn: Connection, max_year: int | None = None) -> AuditCheck:
    """Every balance-sheet date that carries debt owes a recorded maturity decision.

    Rubric 17 (> 1 year), 42 (the part of it falling due within the year) and
    42/48 (<= 1 year) split debts by REMAINING maturity at the balance-sheet
    date; komptine holds no loan terms, so the split can only be a recorded human
    answer (`bnb.save_debt_maturity`), never a derivation.  Without
    a recorded decision, rubric 42 prints 0.00 whatever the long-term debts
    hold.  A WARNING while the question is unanswered (the books are not
    wrong, a decision is owed — and a filed year owes a restatement decision);
    an ERROR once a recorded decision no longer foots to rubrics 17 / 42 (the
    books moved under it, or a within-the-year part was never reclassified to
    42x).  Closed years are read from their snapshot.
    """
    from komptine.biztax import fiscal_exercises_through
    from komptine.bnb import debt_maturity_status, debt_rubrics_from_rows, load_filing_data

    name = M_("Debt maturity reassessed (rubrics {rubrics})", rubrics="17 / 42 / 42-48")
    desc = M_(
        "At each fiscal year-end that carries debt (rubric {long_term} or {short_term} "
        "non-zero), "
        "requires the recorded debt-maturity decision (bnb.save_debt_maturity: the "
        "1–5 / > 5-year split of rubric {long_term}, the part falling due within the year on "
        "{current_part}, the reassessed current accounts, with a basis) and checks that it "
        "still "
        "foots to the books. No row = the maturity was never reassessed at that date.",
        long_term="17",
        short_term="42/48",
        current_part="42",
    )
    check = functools.partial(
        AuditCheck, name, severity="warning", description=desc, scope="global"
    )
    if is_sole_proprietor(conn):
        return check(passed=True, details=M_("Not applicable"))
    last = conn.execute("SELECT MAX(entry_date) AS d FROM journal_entries").fetchone()
    if last is None or last["d"] is None:
        return check(
            passed=True,
            details=M_("No journal entries to check"),
        )
    through = exercise_of(conn, last["d"])
    if max_year is not None:
        through = min(through, max_year)
    snapshots = {
        r["year"]: r["balance_sheet_json"]
        for r in conn.execute(
            "SELECT year, balance_sheet_json FROM year_snapshots WHERE superseded_at IS NULL"
        ).fetchall()
    }
    unanswered: list[str] = []
    inconsistent: list[str] = []
    failed_years: list[str] = []
    for exercise in fiscal_exercises_through(conn, through):
        year = exercise[-1]
        try:
            liabilities_equity, _assets = _year_end_rows(conn, year, snapshots)
        except Exception as exc:  # fail loud, but keep the other years checked
            inconsistent.append(
                M_(
                    "{year}: could not compute the balance sheet ({error})",
                    year=year,
                    error=str(exc),
                )
            )
            failed_years.append(str(year))
            continue
        rubrics = debt_rubrics_from_rows(liabilities_equity)
        status = debt_maturity_status(
            conn,
            year,
            passiva=rubrics,
            debts_note=load_filing_data(conn, year, "debts"),
        )
        if not status.missing:
            continue
        failed_years.append(str(year))
        if status.decision is None:
            unanswered.append(
                M_(
                    "{year}: {rubrics} — no recorded decision",
                    year=year,
                    rubrics=(
                        f"17 = {status.rubric_17:.2f}, 42 = {status.rubric_42:.2f}, "
                        f"42/48 = {status.rubric_42_48:.2f}"
                    ),
                )
            )
        else:
            inconsistent.extend(status.missing)

    if unanswered or inconsistent:
        return check(
            passed=False,
            severity="error" if inconsistent else "warning",
            details=join_messages("; ", inconsistent + unanswered),
            years=_years_from(conn, failed_years),
        )
    return check(
        passed=True,
        details=M_("Every year-end with debt carries a footing maturity decision"),
    )


def _check_document_dates_plausible(conn: Connection) -> AuditCheck:
    """A live document dated in the future, before 1990 or unparseably is a parse error.

    The document date drives VAT recognition (accrual basis), the filed-year
    guard and the coverage pages; an LLM-parsed "2052-03-01" or "0025-01-31"
    silently lands the invoice in a year that does not exist yet or is long
    time-barred.
    Voided and excluded documents are ignored — they feed nothing.
    """
    name = M_("Document dates plausible")
    desc = M_(
        "Flags live documents (not void, not excluded) whose document_date is after "
        "today, before {date} or not an ISO date — a parse defect that misplaces "
        "the document's VAT period and filed-year status.",
        date="1990-01-01",
    )
    check = functools.partial(
        AuditCheck, name, severity="warning", description=desc, scope="global"
    )
    rows = conn.execute(
        "SELECT id, document_number, supplier_or_customer, document_date FROM documents "
        "WHERE is_void = 0 AND not_invoice_or_assimilated = 0 AND ("
        "  document_date IS NULL"
        "  OR document_date NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'"
        "  OR date(substr(document_date, 1, 10)) IS NULL"
        "  OR substr(document_date, 1, 10) > date('now')"
        "  OR substr(document_date, 1, 10) < '1990-01-01')"
        "ORDER BY document_date, id"
    ).fetchall()
    if not rows:
        return check(
            passed=True,
            details=M_("Every live document carries a plausible date"),
        )
    shown = "; ".join(
        f"{r['document_date']!s} — {r['supplier_or_customer'] or '?'} {r['document_number'] or ''} "
        f"({str(r['id'])[:8]})"
        for r in rows[:20]
    )
    more = M_(" … and {count} more", count=len(rows) - 20) if len(rows) > 20 else ""
    return check(
        passed=False,
        details=M_(
            "{count} document(s) with an implausible date: {shown}{more}",
            count=len(rows),
            shown=shown,
            more=more,
        ),
        years=_years_from(conn, (r["document_date"] for r in rows)),
    )


def _check_sub_cent_journal_amounts(conn: Connection) -> AuditCheck:
    """Every EUR journal amount must be a whole number of cents.

    Money is cents.  A line carrying more precision than that cannot be
    represented on a balance sheet, which quantizes each account to the cent —
    while the P&L carries the full value into the result.  The excess therefore
    lands on one side only and the sheet stops balancing, by an amount too small
    to notice and too small to attribute.

    E.g. a line written with crypto precision — three or six decimals — leaves
    the account a fraction of a cent off and the sheet a cent short, year after
    year.  Non-EUR lines are exempt: their
    debit/credit columns legitimately hold original-currency quantities (BTC to
    8 decimals), and their EUR value comes from the position register.
    """
    desc = M_(
        "Lists EUR (or untagged) journal lines whose debit/credit is not a "
        "whole number of cents. The balance sheet rounds each account to the "
        "cent but the P&L carries full precision into the result, so such a "
        "line unbalances the sheet by its own fraction. Non-EUR lines are "
        "exempt — those columns hold original-currency quantities by design."
    )
    check = functools.partial(
        AuditCheck,
        M_("Sub-cent journal amounts"),
        severity="error",
        description=desc,
        scope="global",
    )
    rows = conn.execute(
        "SELECT je.id AS eid, je.entry_date AS d, jel.account_code AS ac, "
        "jel.debit AS deb, jel.credit AS cred "
        "FROM journal_entry_lines jel JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE (jel.original_currency IS NULL OR jel.original_currency = 'EUR') "
        "ORDER BY je.entry_date, je.id"
    ).fetchall()

    offenders: list[str] = []
    offender_dates: list[str] = []
    total_lost = Decimal("0")
    for r in rows:
        for side, raw in (("debit", r["deb"]), ("credit", r["cred"])):
            value = Decimal(str(raw or "0"))
            rounded = value.quantize(Decimal("0.01"))
            if rounded != value:
                total_lost += rounded - value
                offenders.append(f"entry {r['eid']} ({r['d']}) {r['ac']} {side}={value}")
                offender_dates.append(r["d"])

    if offenders:
        preview = "; ".join(offenders[:5])
        suffix = M_(" (and {count} more)", count=len(offenders) - 5) if len(offenders) > 5 else ""
        years = _years_from(conn, offender_dates)
        return check(
            passed=False,
            details=M_(
                "{count} EUR line(s) in {years} carry more precision "
                "than a cent, unbalancing the balance sheet by "
                "{lost}: {preview}{suffix}",
                count=len(offenders),
                years=", ".join(years),
                lost=total_lost.quantize(Decimal("0.000001")),
                preview=preview,
                suffix=suffix,
            ),
            years=years,
        )
    return check(
        passed=True,
        details=M_("All EUR journal amounts are whole cents"),
    )


def _check_derived_component_symmetry(
    conn: Connection,
    max_year: int | None = None,
) -> AuditCheck:
    """Verify every read-time-derived component moves both sides equally.

    See :func:`derived_component_residuals`.  This is the attribution layer
    under "Balance sheet equation": that check reports *that* the sheet is out,
    this one reports *which* derived component put it out and in which year.
    """
    desc = M_(
        "Depreciation and non-EUR position value are never posted to the "
        "journal — {product} derives the balance-sheet effect and the P&L charge "
        "separately, so nothing structurally forces them to agree. For each "
        "year this recomputes both halves of each component and reports the "
        "residual; anything other than zero means assets moved without an "
        "equal movement in the result, i.e. a balance-sheet imbalance whose "
        "cause is this component.",
        product=display_name(),
    )
    check = functools.partial(
        AuditCheck,
        M_("Derived component symmetry"),
        severity="error",
        description=desc,
        scope="global",
    )

    # Span every year from the first entry onward, not only years that carry
    # journal activity: a derived component moves on its own schedule — a
    # depreciation charge lands in years where nothing was booked at all — so
    # skipping quiet years would skip exactly the drift this check exists for.
    bounds = conn.execute(
        "SELECT MIN(entry_date) AS lo, MAX(entry_date) AS hi FROM journal_entries"
    ).fetchone()
    closing = load_closing(conn)
    lo = closing.year_of(bounds["lo"]) if bounds["lo"] else None
    hi = closing.year_of(bounds["hi"]) if bounds["hi"] else None
    last = hi if max_year is None else max_year
    years = list(range(lo, last + 1)) if lo is not None and last is not None and last >= lo else []
    if not years:
        return check(
            passed=True,
            details=M_("No journal entries to check"),
        )

    failures: list[str] = []
    failed_years: list[str] = []
    for yr in years:
        for component, residual in sorted(derived_component_residuals(conn, yr).items()):
            if residual.quantize(Decimal("0.01")) != Decimal("0"):
                failures.append(f"{yr} {component}: {residual.quantize(Decimal('0.01'))}")
                failed_years.append(str(yr))

    if failures:
        preview = "; ".join(failures[:6])
        suffix = M_(" (and {count} more)", count=len(failures) - 6) if len(failures) > 6 else ""
        return check(
            passed=False,
            details=M_(
                "{count} derived component(s) moved the balance sheet "
                "without an equal P&L movement: {preview}{suffix}",
                count=len(failures),
                preview=preview,
                suffix=suffix,
            ),
            years=_years_from(conn, failed_years),
        )
    return check(
        passed=True,
        details=M_(
            "Derived components move both sides equally across {count} year(s)",
            count=len(years),
        ),
    )


def _check_ledger_trial_balance_consistency(
    conn: Connection,
    year: int | None = None,
) -> AuditCheck:
    """Every account's ledger closing balance equals its trial balance.

    Two independent code paths over the same postings.
    Compared cumulatively through 31/12 (``from_date=None``), so intra-period
    accrual skew nets out.  Restricted to accounts the derived layers touch —
    VAT expansion atoms, the position overlay, 411/451 — because for any other
    account both paths are the same raw SQL sum and the comparison would be
    vacuous.  Position-carried B/S accounts are excluded: their ledger is
    deliberately native (BTC/USD) while the TB carries the EUR carrying; the
    bridge is ``ledger_position_reconciliation``, checked by the
    balance-sheet/coverage machinery.
    """
    from komptine.journal import vat_expansion_atoms
    from komptine.reports import account_ledger, position_ledger_overlay, trial_balance

    desc = M_(
        "The per-account ledger and the trial balance are two independent "
        "computations over the same postings; on every account touched by a "
        "read-time layer (VAT expansion, position register) their cumulative "
        "closing balances must agree to the cent. A divergence means the "
        "drill-down page shows a different figure from the balance it was "
        "reached through: the books would contradict themselves."
    )
    check = functools.partial(
        AuditCheck, M_("Ledger vs trial balance"), severity="error", description=desc
    )

    if year is None:
        bounds = conn.execute("SELECT MAX(entry_date) AS hi FROM journal_entries").fetchone()
        year = exercise_of(conn, bounds["hi"]) if bounds["hi"] else None
    if year is None:
        return check(
            passed=True,
            details=M_("No journal entries to check"),
        )

    to_date = exercise_end(conn, year)
    tb = {
        r.account_code: r.closing_debit - r.closing_credit
        for r in trial_balance(conn, from_date=None, to_date=to_date)
    }
    overlay = position_ledger_overlay(conn, None, to_date)
    candidates = {a.account_code for a in vat_expansion_atoms(conn, None, to_date)}
    candidates |= {code for code, ov in overlay.items() if ov["carry_close_signed"] is None}
    candidates.add("411")
    candidates.discard("451")  # unified into the 411 ledger

    zero = Decimal("0")
    mismatches: list[str] = []
    ledger_cache: dict = {}
    for code in sorted(candidates):
        rows = account_ledger(conn, code, from_date=None, to_date=to_date, _cache=ledger_cache)
        ledger_close = rows[-1].balance if rows else zero
        target = tb.get("411", zero) + tb.get("451", zero) if code == "411" else tb.get(code, zero)
        delta = (ledger_close - target).quantize(Decimal("0.01"))
        if abs(delta) > Decimal("0.01"):
            mismatches.append(
                M_(
                    "{account}: ledger {ledger} vs TB {trial_balance} (Δ {delta})",
                    account=code,
                    ledger=ledger_close,
                    trial_balance=target,
                    delta=delta,
                )
            )

    if mismatches:
        preview = join_messages("; ", mismatches[:6])
        suffix = M_(" (and {count} more)", count=len(mismatches) - 6) if len(mismatches) > 6 else ""
        return check(
            passed=False,
            details=M_(
                "{count} account(s) whose ledger does not close on "
                "the trial balance through {date}: {preview}{suffix}",
                count=len(mismatches),
                date=to_date,
                preview=preview,
                suffix=suffix,
            ),
        )
    return check(
        passed=True,
        details=M_(
            "{count} derived-layer account(s) close on the trial balance through {date}",
            count=len(candidates),
            date=to_date,
        ),
    )


def _check_entity_backfill_needed(conn: Connection) -> AuditCheck:
    """Detect bank txs / documents that could be linked to entities but aren't."""
    desc = M_(
        "Finds bank transactions with NULL entity_id whose counterparty IBAN "
        "is registered in entity_ibans, or whose counterparty name matches an "
        "entity alias. Also finds documents with NULL entity_id whose "
        "supplier_or_customer matches an alias. Non-zero counts mean "
        "'{command}' should be run.",
        command="komptine entity backfill",
    )
    check = functools.partial(
        AuditCheck,
        M_("Entity backfill needed"),
        severity="warning",
        description=desc,
        scope="global",
    )
    # Counted per year, so the reader sees whether the unlinked records sit in a
    # filed year or in the one being worked on.
    year_sql = load_closing(conn).sql_year
    iban_rows = conn.execute(
        f"SELECT {year_sql('bt.tx_date')} AS yr, COUNT(*) AS n "
        "FROM bank_transactions bt "
        "JOIN entity_ibans ei ON ei.iban = bt.counterparty_account "
        "WHERE bt.entity_id IS NULL GROUP BY yr"
    ).fetchall()

    alias_tx_rows = conn.execute(
        f"SELECT {year_sql('bt.tx_date')} AS yr, COUNT(*) AS n "
        "FROM bank_transactions bt "
        "JOIN entity_aliases ea ON ea.alias = bt.counterparty_name COLLATE NOCASE "
        "WHERE bt.entity_id IS NULL GROUP BY yr"
    ).fetchall()

    alias_doc_rows = conn.execute(
        f"SELECT {year_sql('d.document_date')} AS yr, COUNT(*) AS n "
        "FROM documents d "
        "JOIN entity_aliases ea ON ea.alias = d.supplier_or_customer COLLATE NOCASE "
        "WHERE d.entity_id IS NULL AND d.is_void = 0 GROUP BY yr"
    ).fetchall()

    iban_txs = sum(r["n"] for r in iban_rows)
    alias_txs = sum(r["n"] for r in alias_tx_rows)
    alias_docs = sum(r["n"] for r in alias_doc_rows)

    total = iban_txs + alias_txs + alias_docs
    if total:
        parts = []
        if iban_txs:
            parts.append(M_("{count} bank txs by IBAN", count=iban_txs))
        if alias_txs:
            parts.append(M_("{count} bank txs by alias", count=alias_txs))
        if alias_docs:
            parts.append(M_("{count} docs by alias", count=alias_docs))
        per_year: Counter[str] = Counter()
        for group in (iban_rows, alias_tx_rows, alias_doc_rows):
            for r in group:
                per_year[_years_from(conn, [r["yr"]])[0]] += r["n"]
        years = sorted(per_year)
        by_year = ", ".join(f"{yr}: {cnt}" for yr, cnt in sorted(per_year.items()))
        return check(
            passed=False,
            details=M_(
                "{count} linkable: {parts} (by year: {by_year}) — run '{command}'",
                count=total,
                parts=join_messages(", ", parts),
                by_year=by_year,
                command="komptine entity backfill",
            ),
            years=years,
        )
    return check(
        passed=True,
        details=M_("All resolvable records are linked"),
    )


_GRID_FAMILY: dict[str, str] = {
    "81": "goods",
    "83": "goods",
    "86": "goods",
    "82": "services",
    "45": "services",
    "87": "services",
    "88": "services",
    "46": "exports",
    "47": "exports",
    "01": "sales",
    "02": "sales",
    "03": "sales",
}
_ANCILLARY_GRIDS = frozenset({"TAX", "OTHER", "WRITEOFF"})


def _check_entity_vat_consistency(conn: Connection) -> AuditCheck:
    """Flag entities where a minority of documents use a different grid family.

    Only documents that fund a payment (``allocations`` or
    ``entry_document_links``) are counted — the same "no tallies from unmatched
    documents" rule as the VAT time-bar: documents that fund no
    payment do not drive a sanity finding.
    """
    desc = M_(
        "Groups VAT grids into nature families "
        "(goods: {goods}, services: {services}, exports: {exports}, sales: {sales}) "
        "and flags entities with cross-family outliers. "
        "Only documents linked to a payment (allocations or entry_document_links) "
        "are counted — unallocated presence-only rows are ignored. "
        "Ancillary grids ({ancillary}) are excluded. "
        "Requires at least 4 outlier documents in the minority family to flag.",
        goods="81/83/86",
        services="82/45/87/88",
        exports="46/47",
        sales="01/02/03",
        ancillary="TAX, OTHER, WRITEOFF",
    )
    check = functools.partial(
        AuditCheck,
        M_("Entity VAT grid consistency"),
        severity="warning",
        description=desc,
        scope="global",
    )
    # Grouped by year as well as by grid, so the outlier documents can be dated:
    # the per-entity aggregation below sums the years back together, and the
    # years kept are those of the OUTLIER families — the documents to review.
    year_sql = load_closing(conn).sql_year
    rows = conn.execute(
        "SELECT e.id AS entity_id, e.name, dvl.vat_grid_code AS grid, "
        f"       {year_sql('d.document_date')} AS yr, COUNT(*) AS cnt "
        "FROM entities e "
        "JOIN documents d ON d.entity_id = e.id "
        "  AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        "JOIN document_vat_lines dvl ON dvl.document_id = d.id "
        "WHERE dvl.vat_grid_code IS NOT NULL "
        "  AND ("
        "    EXISTS (SELECT 1 FROM allocations a "
        "            WHERE a.document_id = d.id) "
        "    OR EXISTS (SELECT 1 FROM entry_document_links edl "
        "               WHERE edl.document_id = d.id)"
        "  ) "
        "GROUP BY e.id, dvl.vat_grid_code, yr "
        "ORDER BY e.id, cnt DESC"
    ).fetchall()

    from itertools import groupby

    flagged: list[str] = []
    flagged_years: set[str] = set()
    for eid, group in groupby(rows, key=lambda r: r["entity_id"]):
        entries = list(group)
        family_totals: dict[str, int] = {}
        family_grids: dict[str, dict[str, int]] = {}
        family_years: dict[str, set[str]] = {}
        for e in entries:
            grid = e["grid"]
            if grid in _ANCILLARY_GRIDS:
                continue
            family = _GRID_FAMILY.get(grid, grid)
            family_totals[family] = family_totals.get(family, 0) + e["cnt"]
            grids = family_grids.setdefault(family, {})
            grids[grid] = grids.get(grid, 0) + e["cnt"]
            family_years.setdefault(family, set()).update(_years_from(conn, [e["yr"]]))

        if len(family_totals) < 2:
            continue

        sorted_families = sorted(family_totals.items(), key=lambda x: -x[1])
        dominant_family, dominant_cnt = sorted_families[0]
        total = sum(c for _, c in sorted_families)
        outlier_cnt = total - dominant_cnt

        if outlier_cnt / total >= 0.30:
            continue
        if outlier_cnt < 4:
            continue

        name = entries[0]["name"]
        dom_detail = "+".join(
            f"{g}:{c}"
            for g, c in sorted(family_grids[dominant_family].items(), key=lambda x: -x[1])
        )
        outlier_parts = []
        outlier_years: set[str] = set()
        for fam, cnt in sorted_families[1:]:
            if cnt >= dominant_cnt:
                continue
            grids_str = "+".join(
                f"{g}:{c}" for g, c in sorted(family_grids[fam].items(), key=lambda x: -x[1])
            )
            outlier_parts.append(f"{fam}({grids_str})")
            outlier_years |= family_years[fam]
        if not outlier_parts:
            continue

        flagged_years |= outlier_years
        flagged.append(
            f"{name} (entity {eid}): dominant {dominant_family}({dom_detail}), "
            f"outliers {', '.join(outlier_parts)} in {', '.join(sorted(outlier_years))}"
        )

    if flagged:
        sample = "; ".join(flagged[:10])
        suffix = M_(" (and {count} more)", count=len(flagged) - 10) if len(flagged) > 10 else ""
        years = sorted(flagged_years)
        return check(
            passed=False,
            details=M_(
                "{count} entities have VAT grid outliers "
                "(outlier document years: {years}): {sample}{suffix}",
                count=len(flagged),
                years=", ".join(years),
                sample=sample,
                suffix=suffix,
            ),
            years=years,
        )
    return check(
        passed=True,
        details=M_("No entities have VAT grid outliers"),
    )


def _check_bs_currency_mixing(conn: Connection) -> AuditCheck:
    """Detect B/S accounts with journal lines in more than one currency."""
    desc = M_(
        "Each balance sheet account (class {classes}) must carry a single currency. "
        "NULL original_currency means EUR. Mixed currencies on one account "
        "corrupt FX conversion and balance sheet reporting.",
        classes="1-5",
    )
    check = functools.partial(
        AuditCheck, M_("B/S single-currency"), severity="error", description=desc, scope="global"
    )
    year_sql = load_closing(conn).sql_year
    rows = conn.execute(
        "SELECT jel.account_code, "
        "  COUNT(DISTINCT COALESCE(jel.original_currency, 'EUR')) AS n_ccy, "
        "  GROUP_CONCAT(DISTINCT COALESCE(jel.original_currency, 'EUR')) AS ccys, "
        f"  GROUP_CONCAT(DISTINCT {year_sql('je.entry_date')}) AS yrs "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE SUBSTR(jel.account_code, 1, 1) IN ('1','2','3','4','5') "
        "GROUP BY jel.account_code "
        "HAVING n_ccy > 1"
    ).fetchall()
    if rows:
        # Every year the account carries lines in: the mixing corrupts the
        # account as a whole, not one dated row.
        years = _years_from(conn, (y for r in rows for y in (r["yrs"] or "").split(",")))
        parts = [f"{r['account_code']} ({r['ccys']}; {r['yrs']})" for r in rows[:10]]
        suffix = M_(" (and {count} more)", count=len(rows) - 10) if len(rows) > 10 else ""
        return check(
            passed=False,
            details=M_(
                "{count} B/S accounts have mixed currencies across {years}: {accounts}{suffix}",
                count=len(rows),
                years=", ".join(years),
                accounts=", ".join(parts),
                suffix=suffix,
            ),
            years=years,
        )
    return check(
        passed=True,
        details=M_("All B/S accounts use a single currency"),
    )


def _check_fx_bank_position_coverage(conn: Connection) -> AuditCheck:
    """Reconcile each non-EUR bank account's position balance to its statements.

    ``positions.coverage_check`` validates positions against the *journal*, so
    a ledger that is wrong in units validates against itself.  The statements
    are the independent source: for a foreign-currency bank account the open
    positions must hold exactly the currency the bank says is there.
    """
    desc = M_(
        "For every non-EUR bank account, the sum of its imported bank lines "
        "(the statement balance, in the account's own currency) must equal the "
        "remaining quantity of the open positions on its GL account. Positions "
        "are the sole source of non-EUR value on the balance sheet, so a "
        "position holding currency the bank does not hold is a phantom asset. "
        "Complements positions.coverage_check, which compares positions to the "
        "journal rather than to the bank."
    )
    check = functools.partial(
        AuditCheck,
        M_("FX bank position coverage"),
        severity="error",
        description=desc,
        scope="global",
    )
    bank_rows = conn.execute(
        "SELECT ba.account_code, ba.currency, "
        "  (SELECT COALESCE(SUM(CAST(bt.amount AS REAL)), 0) "
        "   FROM bank_transactions bt "
        "   WHERE bt.bank_account = ba.iban AND bt.currency = ba.currency) AS bank_qty "
        "FROM bank_accounts ba "
        "WHERE ba.currency != 'EUR' AND ba.account_code IS NOT NULL"
    ).fetchall()

    mismatches = []
    for r in bank_rows:
        pos_row = conn.execute(
            "SELECT COALESCE(SUM(CAST(remaining_quantity AS REAL)), 0) AS qty "
            "FROM positions "
            "WHERE account_code = ? AND currency = ? "
            "  AND is_void = 0 AND closed_date IS NULL",
            (r["account_code"], r["currency"]),
        ).fetchone()
        delta = pos_row["qty"] - r["bank_qty"]
        if abs(delta) > 0.01:
            mismatches.append(
                M_(
                    "{account} ({currency}): bank {bank} vs positions {positions} (delta {delta})",
                    account=r["account_code"],
                    currency=r["currency"],
                    bank=f"{r['bank_qty']:.2f}",
                    positions=f"{pos_row['qty']:.2f}",
                    delta=f"{delta:+.2f}",
                )
            )

    if mismatches:
        # No year: both sides are cumulative balances as of today, so the
        # gap belongs to no single exercise.
        return check(
            passed=False,
            details=M_(
                "{count} non-EUR bank accounts whose positions do not "
                "match the statements (cumulative to date, not year-attributable): "
                "{mismatches}",
                count=len(mismatches),
                mismatches=join_messages("; ", mismatches[:5]),
            ),
        )
    return check(
        passed=True,
        details=M_("Every non-EUR bank account's positions match its statement balance"),
    )


def _check_allocation_sign_mismatches(conn: Connection) -> AuditCheck:
    """Flag allocations where bank TX sign contradicts the document type."""
    desc = M_(
        "Detects allocations where the bank transaction direction (positive = "
        "money in, negative = money out) contradicts the document type. "
        "For example, a purchase invoice allocated to a positive bank TX, or "
        "a sale invoice on a negative payment. Usually means the document_type "
        "is wrong and needs correction."
    )
    check = functools.partial(
        AuditCheck,
        M_("Allocation sign mismatches"),
        severity="error",
        description=desc,
        scope="global",
    )
    rows = conn.execute(
        "SELECT a.id AS alloc_id, bt.id AS tx_id, bt.amount AS bank_amount, "
        "  bt.tx_date, bt.counterparty_name, "
        "  d.id AS doc_id, d.document_type, d.supplier_or_customer, "
        "  d.document_number "
        "FROM allocations a "
        "JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        "JOIN documents d ON d.id = a.document_id "
        "WHERE d.is_void = 0 "
        "  AND d.document_type IN ("
        "    'purchase_invoice', 'credit_note_sale_reversal', "
        "    'sale_invoice', 'credit_note_purchase_reversal'"
        "  ) "
        "  AND ("
        "    (d.document_type IN ('purchase_invoice', 'credit_note_sale_reversal') "
        "     AND CAST(bt.amount AS REAL) >= 0) "
        "    OR "
        "    (d.document_type IN ('sale_invoice', 'credit_note_purchase_reversal') "
        "     AND CAST(bt.amount AS REAL) <= 0)"
        "  )"
    ).fetchall()

    if rows:
        details_parts = []
        for r in rows:
            sign = "positive" if float(r["bank_amount"]) > 0 else "zero"
            if float(r["bank_amount"]) < 0:
                sign = "negative"
            details_parts.append(
                f"TX {r['tx_id']} ({r['tx_date']}, {sign} {r['bank_amount']}) "
                f"↔ doc {r['doc_id'][:12]}… ({r['document_type']}, "
                f"{r['supplier_or_customer'] or '?'})"
            )
        sample = "; ".join(details_parts[:10])
        suffix = M_(" (and {count} more)", count=len(rows) - 10) if len(rows) > 10 else ""
        years = _years_from(conn, (r["tx_date"] for r in rows))
        return check(
            passed=False,
            details=M_(
                "{count} sign mismatches in {years}: {sample}{suffix}",
                count=len(rows),
                years=", ".join(years),
                sample=sample,
                suffix=suffix,
            ),
            years=years,
        )
    return check(
        passed=True,
        details=M_("No sign mismatches"),
    )


def _check_na_docs_with_vat_expansion(conn: Connection, year: int | None = None) -> AuditCheck:
    """Warn when a doc-exempt (N/A) bank tx still carries VAT effects.

    A bank transaction whose documentation status is "N/A" asserts that no
    supporting document is required — either because its booked account has
    ``doc_required = 0``, or because the per-transaction ``doc_not_required``
    override was toggled on the bank detail page. But if that same transaction
    is still part of the VAT expansion — its journal entry derives input/output
    VAT from a linked document (via ``allocations``) or from an implied-VAT
    source — the two facts contradict each other: VAT is being reclaimed/owed
    off a transaction whose documentation is declared unnecessary. These should
    be reviewed; usually the N/A flag is set in error.

    Payroll-entity documents are excluded: the VAT expansion itself excludes
    them (their input VAT is claimed solely through ``wage_redistribution_vat``),
    so a class-62 social-secretariat payment with an attached invoice is documented AND
    exempt without contradiction — it is not part of the expansion.
    """
    desc = M_(
        "Flags bank transactions whose documentation status is N/A (no document "
        "required — the booked account has doc_required = 0, or the "
        "per-transaction override is set) but whose journal entry still has VAT "
        "effects through the VAT expansion (a linked document with non-zero VAT, "
        "or an implied-VAT source). A transaction that drives input/output VAT "
        "normally requires its supporting document, so the N/A flag likely needs "
        "to be cleared. Payroll-entity documents are excluded — the VAT "
        "expansion excludes them (their VAT flows through the wage "
        "redistribution), so they carry no VAT effect here."
    )
    check = functools.partial(
        AuditCheck, M_("N/A transactions with VAT effects"), severity="warning", description=desc
    )
    from komptine.journal import _payroll_entity_id

    payroll_eid = _payroll_entity_id(conn)
    payroll_clause = ""
    payroll_params: list = []
    if payroll_eid is not None:
        payroll_clause = " AND (d.entity_id IS NULL OR d.entity_id != ?)"
        payroll_params = [payroll_eid]
    yc, yp = _year_clause(conn, "bt", "tx_date", year)
    rows = conn.execute(
        "SELECT bt.id, bt.amount "
        "FROM bank_transactions bt "
        "JOIN journal_entries je ON je.bank_transaction_id = bt.id "
        "LEFT JOIN ("
        "  SELECT je2.bank_transaction_id, a2.doc_required "
        "  FROM journal_entries je2 "
        "  JOIN journal_entry_lines jel2 ON jel2.entry_id = je2.id "
        "    AND jel2.account_code NOT LIKE '55%' "
        "  JOIN accounts a2 ON a2.code = jel2.account_code "
        "  WHERE jel2.id = ("
        "    SELECT MIN(jel3.id) FROM journal_entry_lines jel3 "
        "    WHERE jel3.entry_id = je2.id AND jel3.account_code NOT LIKE '55%'"
        "  )"
        ") tgt ON tgt.bank_transaction_id = bt.id "
        "WHERE (bt.doc_not_required = 1 OR COALESCE(tgt.doc_required, 1) = 0) "
        "AND ("
        "  EXISTS ("
        "    SELECT 1 FROM allocations a "
        "    JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        "    JOIN document_vat_lines dvl ON dvl.document_id = d.id "
        "    WHERE a.bank_transaction_id = bt.id "
        "    AND CAST(dvl.vat_amount AS REAL) != 0"
        f"{payroll_clause}"
        "  ) OR EXISTS ("
        "    SELECT 1 FROM bank_transaction_implied_vat iv "
        "    JOIN allocations a ON a.bank_transaction_id = iv.source_bank_transaction_id "
        "    JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        "    JOIN document_vat_lines dvl ON dvl.document_id = d.id "
        "    WHERE iv.bank_transaction_id = bt.id "
        "    AND CAST(dvl.vat_amount AS REAL) != 0"
        f"{payroll_clause}"
        "  )"
        f"){yc}",
        [*payroll_params, *payroll_params, *yp] if payroll_params else yp,
    ).fetchall()

    if rows:
        preview = "; ".join(f"tx {r['id']} (amount={Decimal(str(r['amount']))})" for r in rows[:5])
        suffix = M_(" (and {count} more)", count=len(rows) - 5) if len(rows) > 5 else ""
        return check(
            passed=False,
            details=M_(
                "{count} bank transaction(s) marked N/A for documents but "
                "part of the VAT expansion: {preview}{suffix}",
                count=len(rows),
                preview=preview,
                suffix=suffix,
            ),
        )
    return check(
        passed=True,
        details=M_("No N/A transactions carry VAT effects"),
    )


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def _check_open_items(conn: Connection) -> AuditCheck:
    """An invoice booked unpaid at a closing date is paid on its trade account, once.

    The closing entry put it in the result; its payment must settle it on 400 / 440.
    A payment of that invoice booked on the result counts it twice.
    """
    from komptine.open_items import inconsistencies

    name = M_("Invoices booked unpaid and their payments")
    desc = M_(
        "An invoice booked at a closing date on 400 / 440 is settled by its payment on that"
        " account. Flags a settlement that no longer ties to its entries, and a movement"
        " booked on the result that has the amount and the counterparty of an invoice still"
        " open: the same income or cost counted twice."
    )
    found = inconsistencies(conn)
    severity = "error" if any(kind == "error" for _, _, kind in found) else "warning"
    check = functools.partial(AuditCheck, name, severity=severity, description=desc, scope="global")
    if not found:
        return check(passed=True, details=M_("Every invoice booked unpaid ties to its payments"))
    shown = "; ".join(text for _, text, _ in found[:10])
    more = M_(" … and {count} more", count=len(found) - 10) if len(found) > 10 else ""
    return check(
        passed=False,
        details=M_(
            "{count} point(s) on invoices booked unpaid: {shown}{more}",
            count=len(found),
            shown=shown,
            more=more,
        ),
        years=_years_from(conn, (day for day, _, _ in found)),
    )


def run_audit(
    conn: Connection,
    year: int | None = None,
    skip_checks: set[str] | None = None,
) -> AuditResult:
    """Run all audit checks and return the result.

    Annual checks are scoped to ``year`` when provided.  Global checks
    always scan all data.  Pass ``skip_checks`` with check names to omit
    expensive checks that the caller already performs (e.g. the /sanity
    page computes the balance sheet directly).
    """
    _skip = skip_checks or set()

    all_checks: list[tuple[str, object]] = [
        # --- annual ---
        ("unbooked_bank_txs", lambda: _check_unbooked_bank_txs(conn, year)),
        ("balanced_entries", lambda: _check_balanced_entries(conn, year)),
        ("duplicate_bank_bookings", lambda: _check_duplicate_bank_bookings(conn, year)),
        ("internal_transfers", lambda: _check_internal_transfers_balance(conn, year)),
        ("unallocated_closed", lambda: _check_unallocated_in_closed_periods(conn, year)),
        ("voided_doc_allocs", lambda: _check_allocations_to_voided_docs(conn, year)),
        ("multi_doc_bank", lambda: _check_multi_doc_bank_entries(conn, year)),
        ("doc_over_allocation", lambda: _check_document_over_allocation(conn, year)),
        ("bank_doc_consistency", lambda: _check_bank_document_amount_consistency(conn, year)),
        ("bank_entry_amount", lambda: _check_bank_entry_amount_consistency(conn, year)),
        ("partial_bank_txs", lambda: _check_partially_allocated_bank_txs(conn, year)),
        ("partial_documents", lambda: _check_partially_allocated_documents(conn, year)),
        ("fixed_asset_coverage", lambda: _check_fixed_asset_register_coverage(conn, year)),
        ("fa_note_bs_footing", lambda: _check_fa_note_ties_to_balance_sheet(conn, year)),
        (
            "fa_register_accounts",
            lambda: _check_fixed_asset_register_vs_balance_sheet(conn, year),
        ),
        (
            "class2_credits_unregistered",
            lambda: _check_class2_credits_without_register_event(conn, year),
        ),
        ("fa_depreciation_booked", lambda: _check_fixed_asset_depreciation_booked(conn, year)),
        ("vat_expansion_consistency", lambda: _check_vat_expansion_consistency(conn, year)),
        ("na_docs_with_vat", lambda: _check_na_docs_with_vat_expansion(conn, year)),
        ("docs_missing_vat", lambda: _check_documents_missing_vat_lines(conn, year)),
        ("vat_cap_inheritance", lambda: _check_vat_cap_inheritance(conn, year)),
        (
            "deducted_docs_missing",
            lambda: _check_deducted_invoices_missing_from_komptine(conn, year),
        ),
        ("docs_without_entity", lambda: _check_documents_without_entity(conn, year)),
        ("allocated_docs_without_entity", lambda: _check_allocated_docs_without_entity(conn, year)),
        ("unmapped_suppliers", lambda: _check_unmapped_supplier_names(conn, year)),
        (
            "docs_outnumber_bank_txs",
            lambda: _check_unlinked_documents_outnumber_bank_txs(conn, year),
        ),
        ("wage_redistribution", lambda: _check_wage_redistribution(conn, year)),
        ("accrual_drift", lambda: _check_accrual_drift(conn, year)),
        ("ledger_tb_consistency", lambda: _check_ledger_trial_balance_consistency(conn, year)),
        # --- global ---
        ("orphaned_lines", lambda: _check_orphaned_lines(conn)),
        ("orphaned_allocations", lambda: _check_orphaned_allocations(conn)),
        ("attributed_not_booked", lambda: _check_attributed_but_unbooked(conn)),
        ("valid_accounts", lambda: _check_valid_account_references(conn)),
        ("seeded_chart_labels", lambda: _check_seeded_chart_labels(conn)),
        ("mangled_doc_numbers", lambda: _check_mangled_document_numbers(conn)),
        ("balance_sheet_equation", lambda: _check_balance_sheet_equation(conn, max_year=year)),
        ("net_assets_alarm", lambda: _check_net_assets_alarm(conn, max_year=year)),
        ("debt_maturity", lambda: _check_debt_maturity_reassessed(conn, max_year=year)),
        ("document_dates", lambda: _check_document_dates_plausible(conn)),
        ("derived_symmetry", lambda: _check_derived_component_symmetry(conn, max_year=year)),
        ("sub_cent_amounts", lambda: _check_sub_cent_journal_amounts(conn)),
        ("entity_backfill", lambda: _check_entity_backfill_needed(conn)),
        ("entity_vat_consistency", lambda: _check_entity_vat_consistency(conn)),
        ("bs_currency_mixing", lambda: _check_bs_currency_mixing(conn)),
        ("fx_bank_position_coverage", lambda: _check_fx_bank_position_coverage(conn)),
        ("allocation_sign_mismatches", lambda: _check_allocation_sign_mismatches(conn)),
        ("implied_vat_on_offsets", lambda: _check_implied_vat_on_offset_txs(conn)),
        ("offset_account_divergence", lambda: _check_offset_account_divergence(conn)),
        ("offset_over_explanation", lambda: _check_over_explained_offsets(conn)),
        ("excluded_docs_linked", lambda: _check_excluded_documents_still_linked(conn)),
        ("open_items", lambda: _check_open_items(conn)),
    ]
    checks = []
    for name, fn in all_checks:
        if name not in _skip:
            check = fn()
            check.key = name
            checks.append(check)
    return AuditResult(checks=checks)


# ---------------------------------------------------------------------------
# Audit trail — user modification tracking
# ---------------------------------------------------------------------------


def require_audit_identity(
    operation: str, *, username: str | None, reason: str | None
) -> tuple[str, str]:
    """Validate the ``(username, reason)`` pair every audited writer requires.

    A flag that changes what the books compute is a *decision*, and a decision
    without a stated author and justification is indistinguishable from an
    accident: the coverage page's N/A registry and the document audit trail both
    read `changes.reason` back to the user. So each writer of such a flag
    demands both, fail-loud, and this is the one place that rule is spelled out
    — the four writers that grew it independently (`documents.void_document`,
    `documents.unvoid_document`, `documents.mark_duplicate`,
    `documents.set_not_invoice_or_assimilated`, `bank.set_doc_not_required`)
    each phrased their own check slightly differently.

    Args:
        operation: Name of the calling operation, quoted in the error message.
        username: Who is making the decision.
        reason: Why — free text, stored in the audit entry.

    Returns:
        The stripped ``(username, reason)`` pair to record.

    Raises:
        ValidationError: If either is missing or blank.
    """
    from komptine.exceptions import ValidationError

    clean_user = (username or "").strip()
    if not clean_user:
        raise ValidationError(f"{operation} requires a username for the audit trail")
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValidationError(f"{operation} requires a reason for the audit trail")
    return clean_user, clean_reason


def log_audit(
    conn: Connection,
    username: str,
    action: str,
    entity_type: str,
    entity_id: str | int,
    changes: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Record an audit log entry.

    Args:
        conn: Database connection.
        username: Who performed the action.
        action: What was done (e.g. 'update', 'create', 'delete', 'void', 'rebook').
        entity_type: Type of record (e.g. 'bank_transaction', 'document', 'entity').
        entity_id: Identifier of the record.
        changes: Dict of field_name -> {"old": ..., "new": ...} for updates.
    """
    changes_json = json.dumps(changes, default=str) if changes else None
    conn.execute(
        "INSERT INTO audit_log (username, action, entity_type, entity_id, changes) "
        "VALUES (?, ?, ?, ?, ?)",
        (username, action, entity_type, str(entity_id), changes_json),
    )


def get_audit_log(
    conn: Connection,
    entity_type: str,
    entity_id: str | int,
    limit: int = 50,
) -> list[dict]:
    """Retrieve audit log entries for a specific entity."""
    rows = conn.execute(
        "SELECT id, created_at, username, action, changes "
        "FROM audit_log "
        "WHERE entity_type = ? AND entity_id = ? "
        "ORDER BY id DESC LIMIT ?",
        (entity_type, str(entity_id), limit),
    ).fetchall()
    results = []
    for row in rows:
        entry = dict(row)
        if entry["changes"]:
            entry["changes"] = json.loads(entry["changes"])
        results.append(entry)
    return results
