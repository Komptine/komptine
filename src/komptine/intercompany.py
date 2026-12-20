"""Intercompany reconciliation between two komptine databases.

Connects to both companies' databases and verifies that intercompany
transactions, documents, allocations, accruals, and VAT are symmetric.

Requires environment variables:
  INTERCOMPANY_DB_URL   — Turso URL for the other company
  INTERCOMPANY_AUTH_TOKEN — auth token (read-only recommended)
"""

from __future__ import annotations

import os
from collections import defaultdict
from datetime import date
from decimal import Decimal

from komptine.db import Connection, get_direct_connection
from komptine.i18n import M_

# ---------------------------------------------------------------------------
# Connection helper
# ---------------------------------------------------------------------------


def get_intercompany_connection() -> Connection:
    """Open a read-only connection to the intercompany database.

    Caller must call ``conn._close_real()`` when done.
    """
    url = os.environ.get("INTERCOMPANY_DB_URL")
    if not url:
        raise RuntimeError(
            "INTERCOMPANY_DB_URL is not set. "
            "Set INTERCOMPANY_DB_URL and INTERCOMPANY_AUTH_TOKEN "
            "to enable intercompany reconciliation."
        )
    token = os.environ.get("INTERCOMPANY_AUTH_TOKEN", "")
    return get_direct_connection(url, token)


# ---------------------------------------------------------------------------
# Entity auto-discovery
# ---------------------------------------------------------------------------

_TYPE_FLIP = {
    "sale_invoice": "purchase_invoice",
    "purchase_invoice": "sale_invoice",
    "sale_credit_note": "credit_note_purchase_reversal",
    "credit_note_purchase_reversal": "sale_credit_note",
}

_SALE_GRIDS = frozenset(("01", "02", "03"))
_PURCHASE_GRIDS = frozenset(("81", "82", "83"))


def _company_info(conn: Connection) -> dict:
    """Return company name, own entity ID, and VAT numbers."""
    rows = conn.execute(
        "SELECT key AS k, value AS v FROM company_info WHERE key IN ('name', 'own_entity_id')"
    ).fetchall()
    info = {r["k"]: r["v"] for r in rows}
    name = info.get("name", "Unknown")
    own_id = int(info["own_entity_id"]) if "own_entity_id" in info else None
    vat_numbers: list[str] = []
    if own_id is not None:
        vats = conn.execute(
            "SELECT vat_number FROM entity_vat_numbers WHERE entity_id = ?",
            (own_id,),
        ).fetchall()
        vat_numbers = [r["vat_number"] for r in vats]
    return {"name": name, "own_entity_id": own_id, "vat_numbers": vat_numbers}


def _canonical_flag(conn: Connection) -> str | None:
    """Return the ``intercompany_canonical`` flag for this database.

    ``'1'`` marks the canonical source of truth for intercompany account
    mappings, ``'0'`` marks a non-canonical replica (mappings must not live
    there), and ``None`` means the flag is unset (single-company / fresh /
    test databases — treated as canonical for backward compatibility).
    """
    row = conn.execute(
        "SELECT value FROM company_info WHERE key = 'intercompany_canonical'"
    ).fetchone()
    return row["value"] if row else None


def _entity_name(conn: Connection, entity_id: int) -> str:
    """Return the name of an entity by ID."""
    row = conn.execute("SELECT name FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not row:
        raise RuntimeError(f"Entity {entity_id} not found")
    return row["name"]


def _find_entity_by_vat(conn: Connection, vat_numbers: list[str]) -> int | None:
    """Find an entity in *conn* that has any of the given VAT numbers."""
    for vn in vat_numbers:
        row = conn.execute(
            "SELECT entity_id FROM entity_vat_numbers WHERE vat_number = ?", (vn,)
        ).fetchone()
        if row:
            return row["entity_id"]
    return None


# ---------------------------------------------------------------------------
# Data fetching
# ---------------------------------------------------------------------------


def _fetch_transactions(conn: Connection, entity_id: int) -> list[dict]:
    """Fetch all bank transactions with the given entity."""
    sql = """
        SELECT bt.id, bt.tx_date, bt.amount, bt.currency, bt.bank_account,
               bt.counterparty_name, bt.structured_comm, bt.free_comm,
               bt.account_code
        FROM bank_transactions bt
        WHERE bt.entity_id = ?
        ORDER BY bt.tx_date, bt.id
    """
    return [dict(r) for r in conn.execute(sql, [entity_id]).fetchall()]


def _fetch_documents(conn: Connection, entity_id: int) -> list[dict]:
    """Fetch all documents with the given entity."""
    sql = """
        SELECT d.id, d.document_type, d.supplier_or_customer,
               d.amount_incl_vat, d.document_number, d.document_date
        FROM documents d
        WHERE d.entity_id = ? AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0
        ORDER BY d.document_date, d.id
    """
    return [dict(r) for r in conn.execute(sql, [entity_id]).fetchall()]


def _fetch_vat_lines(conn: Connection, doc_ids: list[str]) -> dict[str, list[dict]]:
    """Fetch VAT lines for a set of document IDs, grouped by document."""
    if not doc_ids:
        return {}
    result: dict[str, list[dict]] = defaultdict(list)
    placeholders = ",".join("?" for _ in doc_ids)
    rows = conn.execute(
        f"""SELECT document_id, vat_rate, base_amount, vat_amount, vat_grid_code
            FROM document_vat_lines
            WHERE document_id IN ({placeholders})""",
        doc_ids,
    ).fetchall()
    for r in rows:
        result[r["document_id"]].append(dict(r))
    return dict(result)


def _fetch_allocations(conn: Connection, entity_id: int) -> dict[int, list[dict]]:
    """Fetch allocations for intercompany bank transactions, grouped by TX ID."""
    sql = """
        SELECT a.bank_transaction_id, a.document_id, a.allocated_amount,
               d.document_type, d.amount_incl_vat, d.document_number,
               d.composite_hash
        FROM allocations a
        JOIN documents d ON a.document_id = d.id
        JOIN bank_transactions bt ON a.bank_transaction_id = bt.id
        WHERE bt.entity_id = ?
    """
    result: dict[int, list[dict]] = defaultdict(list)
    for r in conn.execute(sql, [entity_id]).fetchall():
        result[r["bank_transaction_id"]].append(dict(r))
    return dict(result)


def _fetch_accruals(conn: Connection, entity_id: int) -> dict[int, dict]:
    """Fetch accruals on intercompany transactions, keyed by bank TX ID."""
    sql = """
        SELECT ac.id, ac.bank_transaction_id, ac.direction,
               ac.percentage, ac.amount, ac.accrual_account, ac.pnl_account
        FROM accruals ac
        JOIN bank_transactions bt ON ac.bank_transaction_id = bt.id
        WHERE bt.entity_id = ?
    """
    result = {}
    for r in conn.execute(sql, [entity_id]).fetchall():
        result[r["bank_transaction_id"]] = dict(r)
    return result


# ---------------------------------------------------------------------------
# Account mapping CRUD
# ---------------------------------------------------------------------------


VALID_MAPPING_TYPES = frozenset(("cc", "interest", "balance", "pnl"))

_NON_CANONICAL_WRITE_ERROR = (
    "This database is not the intercompany canonical source; "
    "manage account mappings in the canonical database."
)


def _require_canonical(conn: Connection) -> None:
    """Raise if *conn* is an explicitly non-canonical database.

    Mappings are single-sourced in the canonical database. An unset flag is
    permitted (single-company / test databases); only an explicit ``'0'``
    blocks writes.
    """
    if _canonical_flag(conn) == "0":
        raise ValueError(_NON_CANONICAL_WRITE_ERROR)


def list_account_mappings(conn: Connection) -> list[dict]:
    """Return all intercompany account mappings."""
    rows = conn.execute(
        "SELECT local_account_code, remote_account_code, label, mapping_type "
        "FROM intercompany_account_mappings "
        "ORDER BY mapping_type, local_account_code, remote_account_code"
    ).fetchall()
    return [dict(r) for r in rows]


def add_account_mapping(
    conn: Connection,
    local_code: str,
    remote_code: str,
    label: str | None = None,
    mapping_type: str = "cc",
) -> dict:
    """Add an intercompany account mapping."""
    _require_canonical(conn)
    if mapping_type not in VALID_MAPPING_TYPES:
        valid = sorted(VALID_MAPPING_TYPES)
        raise ValueError(f"Invalid mapping_type {mapping_type!r}; must be one of {valid}")
    conn.execute(
        "INSERT INTO intercompany_account_mappings "
        "(local_account_code, remote_account_code, label, mapping_type) VALUES (?, ?, ?, ?)",
        (local_code, remote_code, label, mapping_type),
    )
    conn.commit()
    return {
        "local_account_code": local_code,
        "remote_account_code": remote_code,
        "label": label,
        "mapping_type": mapping_type,
    }


def delete_account_mapping(
    conn: Connection,
    local_code: str,
    remote_code: str,
    mapping_type: str | None = None,
) -> None:
    """Delete an intercompany account mapping.

    When *mapping_type* is given, only that specific (local, remote, type) row
    is removed.  Without it, all types for the (local, remote) pair are removed.
    """
    _require_canonical(conn)
    if mapping_type:
        conn.execute(
            "DELETE FROM intercompany_account_mappings "
            "WHERE local_account_code = ? AND remote_account_code = ? AND mapping_type = ?",
            (local_code, remote_code, mapping_type),
        )
    else:
        conn.execute(
            "DELETE FROM intercompany_account_mappings "
            "WHERE local_account_code = ? AND remote_account_code = ?",
            (local_code, remote_code),
        )
    conn.commit()


# ---------------------------------------------------------------------------
# Current-account (C/C) fetching
# ---------------------------------------------------------------------------


def _orient_mappings(rows: list[dict], canonical_is_local: bool) -> list[dict]:
    """Express canonical mappings in the local connection's perspective.

    Mappings are stored once, in the canonical database, with
    ``local_account_code`` belonging to the canonical company. When the page is
    viewed from the canonical side (``canonical_is_local``) they are used as-is;
    when viewed from the replica side they are flipped so ``local_account_code``
    refers to the (replica) ``local_conn`` and ``remote_account_code`` to the
    (canonical) ``remote_conn`` — the invariant the C/C, interest, and
    balance-sheet checks rely on.
    """
    if canonical_is_local:
        return [dict(r) for r in rows]
    return [
        {
            "local_account_code": r["remote_account_code"],
            "remote_account_code": r["local_account_code"],
            "label": r["label"],
            "mapping_type": r["mapping_type"],
        }
        for r in rows
    ]


def _resolve_canonical_mappings(
    local_conn: Connection,
    remote_conn: Connection,
) -> list[dict]:
    """Read account mappings from the canonical database, oriented to *local_conn*.

    The canonical side is the one whose ``intercompany_canonical`` flag is
    ``'1'``. If neither side is flagged (single-company / fresh databases) the
    local side is treated as canonical. If both are flagged, local wins.
    """
    local_canonical = _canonical_flag(local_conn) == "1"
    remote_canonical = _canonical_flag(remote_conn) == "1"

    canonical_is_local = local_canonical or not remote_canonical
    source_conn = local_conn if canonical_is_local else remote_conn
    return _orient_mappings(list_account_mappings(source_conn), canonical_is_local)


def _get_mappings_by_type(
    mappings: list[dict],
) -> dict[str, list[dict]]:
    """Group account mappings by mapping_type."""
    by_type: dict[str, list[dict]] = defaultdict(list)
    for m in mappings:
        by_type[m.get("mapping_type", "cc")].append(m)
    return dict(by_type)


def _fetch_account_info(conn: Connection, codes: list[str]) -> list[dict]:
    """Fetch account code, label, account_type for a list of codes."""
    if not codes:
        return []
    placeholders = ",".join("?" for _ in codes)
    rows = conn.execute(
        f"SELECT code, label, account_type FROM accounts WHERE code IN ({placeholders})",
        list(codes),
    ).fetchall()
    return [dict(r) for r in rows]


def _fetch_cc_entries(conn: Connection, cc_account_codes: list[str]) -> list[dict]:
    """Fetch all journal entry lines on C/C accounts with entry metadata."""
    if not cc_account_codes:
        return []
    placeholders = ",".join("?" for _ in cc_account_codes)
    sql = f"""
        SELECT jel.id AS line_id, jel.entry_id, jel.account_code,
               jel.debit, jel.credit, jel.description AS line_desc,
               je.entry_date, je.description AS entry_desc,
               je.journal_code, je.bank_transaction_id
        FROM journal_entry_lines jel
        JOIN journal_entries je ON je.id = jel.entry_id
        WHERE jel.account_code IN ({placeholders})
        ORDER BY je.entry_date, jel.entry_id, jel.id
    """
    return [dict(r) for r in conn.execute(sql, list(cc_account_codes)).fetchall()]


# ---------------------------------------------------------------------------
# C/C entry matching
# ---------------------------------------------------------------------------


def _match_cc_entries(
    local_entries: list[dict],
    remote_entries: list[dict],
) -> tuple[list[dict], list[dict], list[dict]]:
    """Match C/C entries between two companies.

    A local debit (receivable increase) should match a remote credit
    (payable increase) of the same amount and close date, and vice versa.
    Returns (matched_pairs, unmatched_local, unmatched_remote).
    """
    remote_available = list(range(len(remote_entries)))
    matched = []
    unmatched_local = []

    for le in local_entries:
        l_amount = Decimal(str(le["debit"])) - Decimal(str(le["credit"]))
        l_date = date.fromisoformat(le["entry_date"])

        best_idx = None
        best_score = -1

        for ri in remote_available:
            re_ = remote_entries[ri]
            r_amount = Decimal(str(re_["debit"])) - Decimal(str(re_["credit"]))

            # Mirror: local debit (+) should match remote credit (-) and vice versa
            if l_amount + r_amount != Decimal("0"):
                continue

            r_date = date.fromisoformat(re_["entry_date"])
            day_diff = abs((l_date - r_date).days)
            if day_diff > 7:
                continue

            score = 100 - day_diff * 10
            if score > best_score:
                best_score = score
                best_idx = ri

        if best_idx is not None:
            remote_available.remove(best_idx)
            matched.append({"local": le, "remote": remote_entries[best_idx]})
        else:
            unmatched_local.append(le)

    unmatched_remote = [remote_entries[i] for i in remote_available]
    return matched, unmatched_local, unmatched_remote


def _check_cc_symmetry(
    local_entries: list[dict],
    remote_entries: list[dict],
    local_cc_accounts: list[dict],
    remote_cc_accounts: list[dict],
) -> dict:
    """Check current-account symmetry between two companies.

    Returns structured dict with accounts, matched/unmatched entries, and balance.
    """
    matched, unmatched_local, unmatched_remote = _match_cc_entries(local_entries, remote_entries)

    # Compute C/C balance from each side
    local_balance = sum(Decimal(str(e["debit"])) - Decimal(str(e["credit"])) for e in local_entries)
    remote_balance = sum(
        Decimal(str(e["debit"])) - Decimal(str(e["credit"])) for e in remote_entries
    )
    # local_balance (positive = the counterparty owes the local company) should equal
    # -remote_balance (positive = the local company owes it)
    balance_diff = local_balance + remote_balance

    return {
        "local_cc_accounts": local_cc_accounts,
        "remote_cc_accounts": remote_cc_accounts,
        "matched": matched,
        "unmatched_local": unmatched_local,
        "unmatched_remote": unmatched_remote,
        "local_balance": str(local_balance),
        "remote_balance": str(remote_balance),
        "balance_difference": str(balance_diff),
        "is_balanced": abs(balance_diff) <= Decimal("0.02"),
    }


# ---------------------------------------------------------------------------
# Position symmetry
# ---------------------------------------------------------------------------


def _fetch_cc_positions(conn: Connection, cc_account_codes: list[str]) -> list[dict]:
    """Fetch positions on intercompany accounts."""
    if not cc_account_codes:
        return []
    placeholders = ",".join("?" for _ in cc_account_codes)
    sql = f"""
        SELECT id, account_code, currency, quantity, remaining_quantity,
               cost_eur, revaluation_rule, paired_position_id
        FROM positions
        WHERE account_code IN ({placeholders})
        ORDER BY account_code, id
    """
    return [dict(r) for r in conn.execute(sql, list(cc_account_codes)).fetchall()]


def _match_positions(
    local_positions: list[dict],
    remote_positions: list[dict],
) -> tuple[list[dict], list[dict], list[dict]]:
    """Match positions between two companies by (currency, quantity, cost_eur).

    Returns (matched_pairs, unmatched_local, unmatched_remote).
    Each matched pair is checked for rule and remaining_quantity consistency.
    """
    remote_available = list(range(len(remote_positions)))
    matched = []
    unmatched_local = []

    for lp in local_positions:
        l_qty = Decimal(str(lp["quantity"]))
        l_cost = Decimal(str(lp["cost_eur"]))
        l_ccy = lp["currency"]

        best_idx = None
        for ri in remote_available:
            rp = remote_positions[ri]
            if rp["currency"] != l_ccy:
                continue
            r_qty = Decimal(str(rp["quantity"]))
            r_cost = Decimal(str(rp["cost_eur"]))
            if l_qty == r_qty and abs(l_cost - r_cost) <= Decimal("0.02"):
                best_idx = ri
                break

        if best_idx is not None:
            remote_available.remove(best_idx)
            rp = remote_positions[best_idx]
            issues = []
            if lp["revaluation_rule"] != rp["revaluation_rule"]:
                issues.append(
                    M_(
                        "Revaluation rule mismatch: {local} vs {remote}",
                        local=lp["revaluation_rule"],
                        remote=rp["revaluation_rule"],
                    )
                )
            l_rem = Decimal(str(lp["remaining_quantity"]))
            r_rem = Decimal(str(rp["remaining_quantity"]))
            if l_rem != r_rem:
                issues.append(
                    M_(
                        "Remaining quantity mismatch: {local} vs {remote}",
                        local=l_rem,
                        remote=r_rem,
                    )
                )
            matched.append({"local": lp, "remote": rp, "issues": issues})
        else:
            unmatched_local.append(lp)

    unmatched_remote = [remote_positions[i] for i in remote_available]
    return matched, unmatched_local, unmatched_remote


def _check_position_symmetry(
    local_positions: list[dict],
    remote_positions: list[dict],
) -> dict:
    """Check position symmetry on intercompany accounts."""
    matched, unmatched_local, unmatched_remote = _match_positions(local_positions, remote_positions)
    inconsistent = [m for m in matched if m["issues"]]
    return {
        "matched": matched,
        "unmatched_local": unmatched_local,
        "unmatched_remote": unmatched_remote,
        "inconsistent": inconsistent,
    }


# ---------------------------------------------------------------------------
# Transaction matching
# ---------------------------------------------------------------------------


def _match_transactions(
    local_txs: list[dict], remote_txs: list[dict]
) -> tuple[list[dict], list[dict], list[dict]]:
    """Match bank transactions between two companies.

    Returns (matched_pairs, unmatched_local, unmatched_remote).
    Each matched pair is a dict with 'local' and 'remote' keys.
    """
    remote_available = list(range(len(remote_txs)))
    matched = []
    unmatched_local = []

    for ltx in local_txs:
        l_amount = abs(Decimal(str(ltx["amount"])))
        l_date = date.fromisoformat(ltx["tx_date"])
        l_comm = (ltx["free_comm"] or "").lower()

        best_idx = None
        best_score = -1

        for ri in remote_available:
            rtx = remote_txs[ri]
            r_amount = abs(Decimal(str(rtx["amount"])))
            if l_amount != r_amount:
                continue

            r_date = date.fromisoformat(rtx["tx_date"])
            day_diff = abs((l_date - r_date).days)
            if day_diff > 3:
                continue

            # Score: prefer exact date, then close date, then comm similarity
            score = 100 - day_diff * 10
            r_comm = (rtx["free_comm"] or "").lower()
            if l_comm and r_comm and l_comm == r_comm:
                score += 50

            if score > best_score:
                best_score = score
                best_idx = ri

        if best_idx is not None:
            remote_available.remove(best_idx)
            matched.append(
                {
                    "local": ltx,
                    "remote": remote_txs[best_idx],
                }
            )
        else:
            unmatched_local.append(ltx)

    unmatched_remote = [remote_txs[i] for i in remote_available]
    return matched, unmatched_local, unmatched_remote


# ---------------------------------------------------------------------------
# Document comparison
# ---------------------------------------------------------------------------


def _compare_documents(local_docs: list[dict], remote_docs: list[dict]) -> dict:
    """Compare documents between two companies.

    Returns dict with shared, local_only, remote_only, and issues lists.
    """
    local_by_hash = {d["id"]: d for d in local_docs}
    remote_by_hash = {d["id"]: d for d in remote_docs}

    shared_hashes = set(local_by_hash) & set(remote_by_hash)
    local_only_hashes = set(local_by_hash) - shared_hashes
    remote_only_hashes = set(remote_by_hash) - shared_hashes

    shared = []
    type_issues = []
    amount_issues = []
    date_issues = []

    for h in sorted(shared_hashes):
        ld = local_by_hash[h]
        rd = remote_by_hash[h]
        entry = {
            "hash": h,
            "local": ld,
            "remote": rd,
        }
        shared.append(entry)

        # Check type flip
        expected_remote_type = _TYPE_FLIP.get(ld["document_type"])
        if expected_remote_type and rd["document_type"] != expected_remote_type:
            type_issues.append(
                {
                    "hash": h,
                    "local_type": ld["document_type"],
                    "remote_type": rd["document_type"],
                    "expected_remote_type": expected_remote_type,
                    "document_number": ld["document_number"] or rd["document_number"],
                }
            )

        # Check amount consistency
        l_amt = Decimal(str(ld["amount_incl_vat"]))
        r_amt = Decimal(str(rd["amount_incl_vat"]))
        if abs(l_amt - r_amt) > Decimal("0.02"):
            amount_issues.append(
                {
                    "hash": h,
                    "local_amount": str(l_amt),
                    "remote_amount": str(r_amt),
                    "difference": str(abs(l_amt - r_amt)),
                    "document_number": ld["document_number"] or rd["document_number"],
                }
            )

        # Check date consistency
        l_date = ld["document_date"]
        r_date = rd["document_date"]
        if l_date != r_date:
            date_issues.append(
                {
                    "hash": h,
                    "local_date": l_date,
                    "remote_date": r_date,
                    "document_number": ld["document_number"] or rd["document_number"],
                }
            )

    return {
        "shared": shared,
        "local_only": [local_by_hash[h] for h in sorted(local_only_hashes)],
        "remote_only": [remote_by_hash[h] for h in sorted(remote_only_hashes)],
        "type_issues": type_issues,
        "amount_issues": amount_issues,
        "date_issues": date_issues,
    }


# ---------------------------------------------------------------------------
# Allocation symmetry
# ---------------------------------------------------------------------------


def _side_vat_totals(
    allocs: list[dict],
    vat_lines: dict[str, list[dict]],
) -> tuple[str, str]:
    """Sum base_amount and vat_amount across VAT lines for allocated documents."""
    total_base = Decimal(0)
    total_vat = Decimal(0)
    for a in allocs:
        for vl in vat_lines.get(a["document_id"], []):
            total_base += Decimal(str(vl["base_amount"]))
            total_vat += Decimal(str(vl["vat_amount"]))
    return str(total_base), str(total_vat)


def _fetch_na_tx_ids(conn: Connection, entity_id: int) -> set[int]:
    """Return bank-TX ids whose documentation status is N/A (no doc required).

    Mirrors the canonical N/A definition used on the bank pages: a transaction
    is N/A when its per-transaction ``doc_not_required`` override is set, or
    when the account its journal entry is booked to (the first non-55xx counter
    line) has ``doc_required = 0``. Such transactions intentionally carry no
    supporting document and must not be flagged as undocumented.
    """
    sql = """
        SELECT bt.id AS tx_id
        FROM bank_transactions bt
        LEFT JOIN (
            SELECT je.bank_transaction_id, a.doc_required
            FROM journal_entries je
            JOIN journal_entry_lines jel ON jel.entry_id = je.id
                AND jel.account_code NOT LIKE '55%'
            JOIN accounts a ON a.code = jel.account_code
            WHERE jel.id = (
                SELECT MIN(jel2.id) FROM journal_entry_lines jel2
                WHERE jel2.entry_id = je.id AND jel2.account_code NOT LIKE '55%'
            )
        ) tgt ON tgt.bank_transaction_id = bt.id
        WHERE bt.entity_id = ?
        AND (bt.doc_not_required = 1 OR COALESCE(tgt.doc_required, 1) = 0)
    """
    return {r["tx_id"] for r in conn.execute(sql, [entity_id]).fetchall()}


def _check_allocation_symmetry(
    matched_pairs: list[dict],
    local_allocs: dict[int, list[dict]],
    remote_allocs: dict[int, list[dict]],
    local_vat: dict[str, list[dict]],
    remote_vat: dict[str, list[dict]],
    local_na: set[int] = frozenset(),
    remote_na: set[int] = frozenset(),
) -> dict:
    """Check allocation symmetry for matched transaction pairs.

    Compares allocations by file hash (document_id) first. If file hashes
    differ, falls back to composite_hash (MD5 of supplier+number+date) to
    detect the same invoice imported as different files (e.g. seller's copy
    vs buyer's copy).

    Returns dict with symmetric, one_sided, mismatched, and undocumented
    lists. Each entry includes base/VAT totals from document_vat_lines.
    """
    symmetric = []
    one_sided = []
    mismatched = []
    undocumented = []

    for pair in matched_pairs:
        ltx = pair["local"]
        rtx = pair["remote"]
        l_allocs = local_allocs.get(ltx["id"], [])
        r_allocs = remote_allocs.get(rtx["id"], [])

        l_doc_hashes = {a["document_id"] for a in l_allocs}
        r_doc_hashes = {a["document_id"] for a in r_allocs}

        if not l_allocs and not r_allocs:
            # N/A transactions intentionally need no document — a pair where
            # either side is N/A is not an undocumented finding.
            if ltx["id"] in local_na or rtx["id"] in remote_na:
                continue
            undocumented.append(
                {
                    "local_tx": ltx,
                    "remote_tx": rtx,
                }
            )
            continue

        l_base, l_vat = _side_vat_totals(l_allocs, local_vat)
        r_base, r_vat = _side_vat_totals(r_allocs, remote_vat)

        # One side allocated, the other not
        if not l_allocs or not r_allocs:
            documented_side = "local" if l_allocs else "remote"
            doc_hashes = sorted(l_doc_hashes or r_doc_hashes)
            one_sided.append(
                {
                    "local_tx": ltx,
                    "remote_tx": rtx,
                    "documented_side": documented_side,
                    "doc_hashes": doc_hashes,
                    "base": l_base if l_allocs else r_base,
                    "vat": l_vat if l_allocs else r_vat,
                }
            )
            continue

        # Both sides allocated — check if docs match
        is_symmetric = False
        match_type = None

        if l_doc_hashes == r_doc_hashes:
            is_symmetric = True
            match_type = "file_hash"
        else:
            l_composite = {a["composite_hash"] for a in l_allocs if a.get("composite_hash")}
            r_composite = {a["composite_hash"] for a in r_allocs if a.get("composite_hash")}
            if l_composite and r_composite and l_composite & r_composite:
                is_symmetric = True
                match_type = "composite_hash"

        if is_symmetric:
            vat_ok = abs(Decimal(l_base) - Decimal(r_base)) <= Decimal("0.02") and abs(
                Decimal(l_vat) - Decimal(r_vat)
            ) <= Decimal("0.02")
            symmetric.append(
                {
                    "local_tx": ltx,
                    "remote_tx": rtx,
                    "doc_hashes": sorted(l_doc_hashes | r_doc_hashes),
                    "match_type": match_type,
                    "local_base": l_base,
                    "local_vat": l_vat,
                    "remote_base": r_base,
                    "remote_vat": r_vat,
                    "vat_ok": vat_ok,
                }
            )
        else:
            mismatched.append(
                {
                    "local_tx": ltx,
                    "remote_tx": rtx,
                    "local_doc_hashes": sorted(l_doc_hashes),
                    "remote_doc_hashes": sorted(r_doc_hashes),
                    "local_base": l_base,
                    "local_vat": l_vat,
                    "remote_base": r_base,
                    "remote_vat": r_vat,
                }
            )

    return {
        "symmetric": symmetric,
        "one_sided": one_sided,
        "mismatched": mismatched,
        "undocumented": undocumented,
    }


# ---------------------------------------------------------------------------
# Accrual symmetry
# ---------------------------------------------------------------------------


def _check_accrual_symmetry(
    matched_pairs: list[dict],
    local_accruals: dict[int, dict],
    remote_accruals: dict[int, dict],
) -> dict:
    """Check accrual symmetry for matched transaction pairs."""
    symmetric = []
    asymmetric = []

    for pair in matched_pairs:
        ltx = pair["local"]
        rtx = pair["remote"]
        l_acc = local_accruals.get(ltx["id"])
        r_acc = remote_accruals.get(rtx["id"])

        if l_acc and r_acc:
            symmetric.append(
                {
                    "local_tx": ltx,
                    "remote_tx": rtx,
                    "local_accrual": l_acc,
                    "remote_accrual": r_acc,
                }
            )
        elif l_acc or r_acc:
            asymmetric.append(
                {
                    "local_tx": ltx,
                    "remote_tx": rtx,
                    "local_accrual": l_acc,
                    "remote_accrual": r_acc,
                    "side_with_accrual": "local" if l_acc else "remote",
                }
            )

    return {"symmetric": symmetric, "asymmetric": asymmetric}


# ---------------------------------------------------------------------------
# Booking-account symmetry (which GL account each bank entry is booked to)
# ---------------------------------------------------------------------------


def _fetch_bank_entry_accounts(conn: Connection, entity_id: int) -> dict[int, list[str]]:
    """Return the counter (non-bank) GL account(s) each bank TX is booked to.

    A bank TX's journal entry is a 2-line gross posting (bank 55xx ↔ counter).
    The counter account(s) are every line whose ``account_code`` differs from
    the transaction's own bank GL account (``bt.account_code``). A 3-line entry
    with a small write-off contributes its write-off account too. Returns
    ``{tx_id: [account_code, ...]}`` for transactions that have a journal entry.
    """
    sql = """
        SELECT bt.id AS tx_id, jel.account_code
        FROM bank_transactions bt
        JOIN journal_entries je ON je.bank_transaction_id = bt.id
        JOIN journal_entry_lines jel ON jel.entry_id = je.id
        WHERE bt.entity_id = ? AND jel.account_code != bt.account_code
        ORDER BY bt.id, jel.account_code
    """
    result: dict[int, list[str]] = defaultdict(list)
    for r in conn.execute(sql, [entity_id]).fetchall():
        result[r["tx_id"]].append(r["account_code"])
    return dict(result)


def _check_booking_symmetry(
    matched_pairs: list[dict],
    local_accounts: dict[int, list[str]],
    remote_accounts: dict[int, list[str]],
    mappings: list[dict],
) -> dict:
    """Check that matched bank-transaction pairs are booked to mirror accounts.

    For each matched pair, the GL account each side books its journal entry to
    (the non-bank counter line) should form a recognized intercompany mapping
    pair — e.g. a sale booked to 70x on one side mirrors a purchase booked to
    61x on the other; a current-account movement on 41x mirrors 48x.

    *mappings* are oriented to the local connection's perspective (so
    ``local_account_code`` belongs to ``local_conn``). All mapping types count
    as valid booking pairs — ``pnl`` for revenue/expense mirrors, plus ``cc`` /
    ``interest`` / ``balance`` for movements booked straight to those accounts.

    A pair is *consistent* when at least one (local account, remote account)
    combination it was booked to is a recognized mapping pair, *inconsistent*
    when both sides are booked but no combination is recognized, and *unbooked*
    when one or both sides has no journal entry yet.

    Returns dict with consistent, inconsistent, and unbooked lists.
    """
    valid_pairs = {(m["local_account_code"], m["remote_account_code"]) for m in mappings}

    consistent = []
    inconsistent = []
    unbooked = []

    for pair in matched_pairs:
        ltx = pair["local"]
        rtx = pair["remote"]
        l_accts = local_accounts.get(ltx["id"], [])
        r_accts = remote_accounts.get(rtx["id"], [])

        if not l_accts or not r_accts:
            unbooked.append(
                {
                    "local_tx": ltx,
                    "remote_tx": rtx,
                    "local_accounts": l_accts,
                    "remote_accounts": r_accts,
                    "unbooked_side": "local" if not l_accts else "remote",
                }
            )
            continue

        recognized = [(lc, rc) for lc in l_accts for rc in r_accts if (lc, rc) in valid_pairs]
        item = {
            "local_tx": ltx,
            "remote_tx": rtx,
            "local_accounts": l_accts,
            "remote_accounts": r_accts,
            "recognized_pairs": recognized,
        }
        if recognized:
            consistent.append(item)
        else:
            inconsistent.append(item)

    return {
        "consistent": consistent,
        "inconsistent": inconsistent,
        "unbooked": unbooked,
    }


# ---------------------------------------------------------------------------
# VAT symmetry
# ---------------------------------------------------------------------------


def _check_vat_symmetry(
    shared_docs: list[dict],
    local_vat: dict[str, list[dict]],
    remote_vat: dict[str, list[dict]],
) -> dict:
    """Check VAT line symmetry for hash-shared documents."""
    consistent = []
    inconsistent = []

    for entry in shared_docs:
        h = entry["hash"]
        ld = entry["local"]
        rd = entry["remote"]
        l_lines = local_vat.get(h, [])
        r_lines = remote_vat.get(h, [])

        if not l_lines and not r_lines:
            continue

        issues = []

        # Determine which side is seller vs buyer based on document_type
        l_is_sale = ld["document_type"] in ("sale_invoice", "sale_credit_note")
        r_is_sale = rd["document_type"] in ("sale_invoice", "sale_credit_note")

        # Compare base amounts and VAT amounts
        l_total_base = sum(Decimal(str(v["base_amount"])) for v in l_lines)
        r_total_base = sum(Decimal(str(v["base_amount"])) for v in r_lines)
        l_total_vat = sum(Decimal(str(v["vat_amount"])) for v in l_lines)
        r_total_vat = sum(Decimal(str(v["vat_amount"])) for v in r_lines)

        if l_total_base != r_total_base:
            issues.append(
                M_(
                    "Base amount mismatch: local={local} vs remote={remote} (diff={diff})",
                    local=l_total_base,
                    remote=r_total_base,
                    diff=l_total_base - r_total_base,
                )
            )
        if l_total_vat != r_total_vat:
            issues.append(
                M_(
                    "VAT amount mismatch: local={local} vs remote={remote} (diff={diff})",
                    local=l_total_vat,
                    remote=r_total_vat,
                    diff=l_total_vat - r_total_vat,
                )
            )

        # Check grid code consistency (sale grids ↔ purchase grids at same rate)
        # Check grid families: sale side should use 01/02/03, purchase side 81/82/83
        if l_is_sale != r_is_sale:
            sale_lines = l_lines if l_is_sale else r_lines
            purchase_lines = r_lines if l_is_sale else l_lines
            local_side = M_("local", ctx="intercompany side")
            remote_side = M_("remote", ctx="intercompany side")
            sale_side = local_side if l_is_sale else remote_side
            purchase_side = remote_side if l_is_sale else local_side

            for sl in sale_lines:
                g = sl.get("vat_grid_code")
                if g and g not in _SALE_GRIDS and g not in ("TAX", "OTHER", "WRITEOFF"):
                    issues.append(
                        M_("Sale side ({side}) has unexpected grid {grid}", side=sale_side, grid=g)
                    )

            for pl in purchase_lines:
                g = pl.get("vat_grid_code")
                if g and g not in _PURCHASE_GRIDS and g not in ("TAX", "OTHER", "WRITEOFF"):
                    issues.append(
                        M_(
                            "Purchase side ({side}) has unexpected grid {grid}",
                            side=purchase_side,
                            grid=g,
                        )
                    )

        item = {
            "hash": h,
            "local_doc": ld,
            "remote_doc": rd,
            "local_vat_lines": l_lines,
            "remote_vat_lines": r_lines,
            "issues": issues,
        }
        if issues:
            inconsistent.append(item)
        else:
            consistent.append(item)

    return {"consistent": consistent, "inconsistent": inconsistent}


# ---------------------------------------------------------------------------
# Net balance check
# ---------------------------------------------------------------------------


def _tx_side(
    tx: dict,
    allocs: dict[int, list[dict]],
    na: set[int] = frozenset(),
) -> dict:
    """Build one side of a paired detail row.

    A transaction is *undocumented* only when it has no allocation AND is not
    N/A (no document required). N/A transactions intentionally carry no doc.
    """
    tx_id = tx["id"]
    tx_amount = Decimal(str(tx["amount"]))
    matched = allocs.get(tx_id, [])
    doc_total = sum(Decimal(str(a["allocated_amount"])) for a in matched)
    doc_labels = [
        f"{a['document_type']}: {a['document_number']} ({a['allocated_amount']})" for a in matched
    ]
    return {
        "tx_id": tx_id,
        "date": tx["tx_date"],
        "tx_amount": str(tx_amount),
        "doc_total": str(doc_total),
        "diff": str(abs(tx_amount) - doc_total),
        "docs": doc_labels,
        "undocumented": not matched and tx_id not in na,
    }


def _build_paired_detail(
    matched_pairs: list[dict],
    unmatched_local: list[dict],
    unmatched_remote: list[dict],
    local_allocs: dict[int, list[dict]],
    remote_allocs: dict[int, list[dict]],
    local_na: set[int] = frozenset(),
    remote_na: set[int] = frozenset(),
) -> list[dict]:
    """Build paired detail rows from matched TX pairs plus unmatched tails."""
    rows: list[dict] = []
    for pair in matched_pairs:
        rows.append(
            {
                "local": _tx_side(pair["local"], local_allocs, local_na),
                "remote": _tx_side(pair["remote"], remote_allocs, remote_na),
            }
        )
    for tx in unmatched_local:
        rows.append(
            {
                "local": _tx_side(tx, local_allocs, local_na),
                "remote": None,
            }
        )
    for tx in unmatched_remote:
        rows.append(
            {
                "local": None,
                "remote": _tx_side(tx, remote_allocs, remote_na),
            }
        )
    return rows


def _compute_net_balance(
    local_txs: list[dict],
    remote_txs: list[dict],
    local_allocs: dict[int, list[dict]],
    remote_allocs: dict[int, list[dict]],
    matched_pairs: list[dict],
    unmatched_local: list[dict],
    unmatched_remote: list[dict],
    local_na: set[int] = frozenset(),
    remote_na: set[int] = frozenset(),
) -> dict:
    """Compute intercompany net balance from bank transactions and matched documents.

    The balance is driven by bank transactions — only documents allocated to a
    bank TX count. Unmatched documents are ignored (they appear in other checks).
    """
    local_bank_total = sum(Decimal(str(tx["amount"])) for tx in local_txs)
    remote_bank_total = sum(Decimal(str(tx["amount"])) for tx in remote_txs)

    local_doc_total = sum(
        Decimal(str(a["allocated_amount"])) for docs in local_allocs.values() for a in docs
    )
    remote_doc_total = sum(
        Decimal(str(a["allocated_amount"])) for docs in remote_allocs.values() for a in docs
    )

    local_undocumented = sum(
        Decimal(str(tx["amount"]))
        for tx in local_txs
        if tx["id"] not in local_allocs and tx["id"] not in local_na
    )
    remote_undocumented = sum(
        Decimal(str(tx["amount"]))
        for tx in remote_txs
        if tx["id"] not in remote_allocs and tx["id"] not in remote_na
    )

    cross_difference = local_bank_total + remote_bank_total

    paired_detail = _build_paired_detail(
        matched_pairs,
        unmatched_local,
        unmatched_remote,
        local_allocs,
        remote_allocs,
        local_na,
        remote_na,
    )

    local_diff = abs(local_bank_total) - local_doc_total
    remote_diff = abs(remote_bank_total) - remote_doc_total

    return {
        "local_bank_total": str(local_bank_total),
        "local_doc_total": str(local_doc_total),
        "local_undocumented": str(local_undocumented),
        "local_diff": str(local_diff),
        "remote_bank_total": str(remote_bank_total),
        "remote_doc_total": str(remote_doc_total),
        "remote_undocumented": str(remote_undocumented),
        "remote_diff": str(remote_diff),
        "cross_difference": str(cross_difference),
        "is_balanced": abs(cross_difference) <= Decimal("0.02"),
        "paired_detail": paired_detail,
    }


# ---------------------------------------------------------------------------
# Interest income/expense symmetry
# ---------------------------------------------------------------------------


def _fetch_account_balances_by_year(
    conn: Connection,
    account_codes: list[str],
) -> dict[str, dict[str, Decimal]]:
    """Fetch aggregate debit-credit per account per year.

    Returns {year: {account_code: net_amount}} where net_amount = sum(debit) - sum(credit).
    """
    if not account_codes:
        return {}
    placeholders = ",".join("?" for _ in account_codes)
    sql = f"""
        SELECT strftime('%Y', je.entry_date) AS year,
               jel.account_code, jel.debit, jel.credit
        FROM journal_entry_lines jel
        JOIN journal_entries je ON je.id = jel.entry_id
        WHERE jel.account_code IN ({placeholders})
    """
    result: dict[str, dict[str, Decimal]] = defaultdict(dict)
    for r in conn.execute(sql, list(account_codes)).fetchall():
        net = Decimal(str(r["debit"])) - Decimal(str(r["credit"]))
        year = r["year"]
        acct = r["account_code"]
        result[year][acct] = result[year].get(acct, Decimal("0")) + net
    return dict(result)


def _check_interest_symmetry(
    local_conn: Connection,
    remote_conn: Connection,
    interest_mappings: list[dict],
) -> dict:
    """Check interest income/expense symmetry.

    For each (local_account, remote_account) interest mapping, compares the
    aggregate balance per year. Local interest income (credit balance → negative
    net) should mirror remote interest expense (debit balance → positive net),
    and vice versa: local_net + remote_net ≈ 0.
    """
    if not interest_mappings:
        return {"pairs": [], "has_issues": False}

    local_codes = [m["local_account_code"] for m in interest_mappings]
    remote_codes = [m["remote_account_code"] for m in interest_mappings]

    local_balances = _fetch_account_balances_by_year(local_conn, local_codes)
    remote_balances = _fetch_account_balances_by_year(remote_conn, remote_codes)

    local_acct_info = {a["code"]: a for a in _fetch_account_info(local_conn, local_codes)}
    remote_acct_info = {a["code"]: a for a in _fetch_account_info(remote_conn, remote_codes)}

    all_years = sorted(set(local_balances.keys()) | set(remote_balances.keys()))

    pairs = []
    has_issues = False
    for m in interest_mappings:
        lc = m["local_account_code"]
        rc = m["remote_account_code"]
        l_info = local_acct_info.get(lc, {})
        r_info = remote_acct_info.get(rc, {})

        year_details = []
        for year in all_years:
            l_net = local_balances.get(year, {}).get(lc, Decimal("0"))
            r_net = remote_balances.get(year, {}).get(rc, Decimal("0"))
            diff = l_net + r_net
            ok = abs(diff) <= Decimal("0.02")
            if not ok:
                has_issues = True
            if l_net != Decimal("0") or r_net != Decimal("0"):
                year_details.append(
                    {
                        "year": year,
                        "local_net": str(l_net),
                        "remote_net": str(r_net),
                        "difference": str(diff),
                        "ok": ok,
                    }
                )

        pairs.append(
            {
                "local_code": lc,
                "remote_code": rc,
                "local_label": l_info.get("label", ""),
                "remote_label": r_info.get("label", ""),
                "label": m.get("label", ""),
                "years": year_details,
            }
        )

    return {"pairs": pairs, "has_issues": has_issues}


# ---------------------------------------------------------------------------
# Balance-sheet (asset/liability) symmetry
# ---------------------------------------------------------------------------


def _fetch_cumulative_balance(
    conn: Connection,
    account_codes: list[str],
) -> dict[str, Decimal]:
    """Fetch cumulative net balance (debit - credit) per account across all time."""
    if not account_codes:
        return {}
    placeholders = ",".join("?" for _ in account_codes)
    sql = f"""
        SELECT jel.account_code, jel.debit, jel.credit
        FROM journal_entry_lines jel
        JOIN journal_entries je ON je.id = jel.entry_id
        WHERE jel.account_code IN ({placeholders})
    """
    result: dict[str, Decimal] = {}
    for r in conn.execute(sql, list(account_codes)).fetchall():
        acct = r["account_code"]
        net = Decimal(str(r["debit"])) - Decimal(str(r["credit"]))
        result[acct] = result.get(acct, Decimal("0")) + net
    return result


def _check_balance_sheet_symmetry(
    local_conn: Connection,
    remote_conn: Connection,
    balance_mappings: list[dict],
) -> dict:
    """Check asset/liability symmetry on mapped balance-sheet accounts.

    For each (local_account, remote_account) balance mapping, the local asset
    (debit balance → positive net) should mirror the remote liability (credit
    balance → negative net): local_net + remote_net ≈ 0.
    """
    if not balance_mappings:
        return {"pairs": [], "has_issues": False}

    local_codes = [m["local_account_code"] for m in balance_mappings]
    remote_codes = [m["remote_account_code"] for m in balance_mappings]

    local_cumulative = _fetch_cumulative_balance(local_conn, local_codes)
    remote_cumulative = _fetch_cumulative_balance(remote_conn, remote_codes)

    local_by_year = _fetch_account_balances_by_year(local_conn, local_codes)
    remote_by_year = _fetch_account_balances_by_year(remote_conn, remote_codes)

    local_acct_info = {a["code"]: a for a in _fetch_account_info(local_conn, local_codes)}
    remote_acct_info = {a["code"]: a for a in _fetch_account_info(remote_conn, remote_codes)}

    all_years = sorted(set(local_by_year.keys()) | set(remote_by_year.keys()))

    pairs = []
    has_issues = False
    for m in balance_mappings:
        lc = m["local_account_code"]
        rc = m["remote_account_code"]
        l_info = local_acct_info.get(lc, {})
        r_info = remote_acct_info.get(rc, {})

        l_total = local_cumulative.get(lc, Decimal("0"))
        r_total = remote_cumulative.get(rc, Decimal("0"))
        total_diff = l_total + r_total
        ok = abs(total_diff) <= Decimal("0.02")
        if not ok:
            has_issues = True

        year_details = []
        for year in all_years:
            l_net = local_by_year.get(year, {}).get(lc, Decimal("0"))
            r_net = remote_by_year.get(year, {}).get(rc, Decimal("0"))
            if l_net != Decimal("0") or r_net != Decimal("0"):
                year_details.append(
                    {
                        "year": year,
                        "local_net": str(l_net),
                        "remote_net": str(r_net),
                    }
                )

        pairs.append(
            {
                "local_code": lc,
                "remote_code": rc,
                "local_label": l_info.get("label", ""),
                "remote_label": r_info.get("label", ""),
                "label": m.get("label", ""),
                "local_balance": str(l_total),
                "remote_balance": str(r_total),
                "difference": str(total_diff),
                "ok": ok,
                "years": year_details,
            }
        )

    return {"pairs": pairs, "has_issues": has_issues}


# ---------------------------------------------------------------------------
# Main reconciliation
# ---------------------------------------------------------------------------


def reconcile(
    local_conn: Connection,
    remote_conn: Connection,
) -> dict:
    """Run the full intercompany reconciliation across all years.

    Auto-discovers entity cross-references via VAT numbers.
    Returns a structured dict with all check results.
    """
    local_info = _company_info(local_conn)
    remote_info = _company_info(remote_conn)

    remote_entity_in_local = _find_entity_by_vat(local_conn, remote_info["vat_numbers"])
    local_entity_in_remote = _find_entity_by_vat(remote_conn, local_info["vat_numbers"])

    if remote_entity_in_local is None:
        raise RuntimeError(
            f"Cannot find {remote_info['name']} as an entity in "
            f"{local_info['name']}'s database (no matching VAT number)"
        )
    if local_entity_in_remote is None:
        raise RuntimeError(
            f"Cannot find {local_info['name']} as an entity in "
            f"{remote_info['name']}'s database (no matching VAT number)"
        )

    # Entity names for the cross-references
    local_entity_name_in_local = _entity_name(local_conn, remote_entity_in_local)
    remote_entity_name_in_remote = _entity_name(remote_conn, local_entity_in_remote)

    # Fetch data from both sides (all years)
    local_txs = _fetch_transactions(local_conn, remote_entity_in_local)
    remote_txs = _fetch_transactions(remote_conn, local_entity_in_remote)

    local_docs = _fetch_documents(local_conn, remote_entity_in_local)
    remote_docs = _fetch_documents(remote_conn, local_entity_in_remote)

    local_allocs = _fetch_allocations(local_conn, remote_entity_in_local)
    remote_allocs = _fetch_allocations(remote_conn, local_entity_in_remote)

    # Bank TXs that need no document (N/A) — excluded from undocumented findings
    local_na = _fetch_na_tx_ids(local_conn, remote_entity_in_local)
    remote_na = _fetch_na_tx_ids(remote_conn, local_entity_in_remote)

    local_accruals = _fetch_accruals(local_conn, remote_entity_in_local)
    remote_accruals = _fetch_accruals(remote_conn, local_entity_in_remote)

    # Fetch VAT lines for all documents
    all_local_doc_ids = [d["id"] for d in local_docs]
    all_remote_doc_ids = [d["id"] for d in remote_docs]
    local_vat = _fetch_vat_lines(local_conn, all_local_doc_ids)
    remote_vat = _fetch_vat_lines(remote_conn, all_remote_doc_ids)

    # Check 1: Bank transaction pairing
    matched, unmatched_local, unmatched_remote = _match_transactions(local_txs, remote_txs)

    # Check 2-4: Document comparison (presence, types, amounts)
    doc_comparison = _compare_documents(local_docs, remote_docs)

    # Check 5: Allocation symmetry (with VAT details)
    alloc_check = _check_allocation_symmetry(
        matched, local_allocs, remote_allocs, local_vat, remote_vat, local_na, remote_na
    )

    # Check 6: Accrual symmetry
    accrual_check = _check_accrual_symmetry(matched, local_accruals, remote_accruals)

    # Check 7: VAT symmetry
    vat_check = _check_vat_symmetry(doc_comparison["shared"], local_vat, remote_vat)

    # Check 8: Net balance (bank-TX driven, only matched docs count)
    balance_check = _compute_net_balance(
        local_txs,
        remote_txs,
        local_allocs,
        remote_allocs,
        matched,
        unmatched_local,
        unmatched_remote,
        local_na,
        remote_na,
    )

    # Account mappings grouped by type — read from the canonical database
    # (single source of truth) and oriented to the local connection.
    account_mappings = _resolve_canonical_mappings(local_conn, remote_conn)
    mappings_by_type = _get_mappings_by_type(account_mappings)
    cc_mappings = mappings_by_type.get("cc", [])
    interest_mappings = mappings_by_type.get("interest", [])
    balance_mappings = mappings_by_type.get("balance", [])

    # Check 9: Current-account (C/C) symmetry — only 'cc' mappings
    local_cc_codes = sorted(set(m["local_account_code"] for m in cc_mappings))
    remote_cc_codes = sorted(set(m["remote_account_code"] for m in cc_mappings))
    local_cc_accounts = _fetch_account_info(local_conn, local_cc_codes)
    remote_cc_accounts = _fetch_account_info(remote_conn, remote_cc_codes)
    local_cc_entries = _fetch_cc_entries(local_conn, local_cc_codes)
    remote_cc_entries = _fetch_cc_entries(remote_conn, remote_cc_codes)
    cc_check = _check_cc_symmetry(
        local_cc_entries,
        remote_cc_entries,
        local_cc_accounts,
        remote_cc_accounts,
    )

    # Check 10: Position symmetry on C/C accounts
    local_positions = _fetch_cc_positions(local_conn, local_cc_codes)
    remote_positions = _fetch_cc_positions(remote_conn, remote_cc_codes)
    position_check = _check_position_symmetry(local_positions, remote_positions)

    # Check 11: Interest income/expense symmetry
    interest_check = _check_interest_symmetry(
        local_conn,
        remote_conn,
        interest_mappings,
    )

    # Check 12: Balance-sheet (asset/liability) symmetry
    bs_check = _check_balance_sheet_symmetry(
        local_conn,
        remote_conn,
        balance_mappings,
    )

    # Check 13: Booking-account consistency on matched bank TX pairs.
    # Verifies the GL account each side books a paired bank entry to forms a
    # recognized mirror pair (e.g. 70x ↔ 61x, 48x ↔ 41x). Uses all mapping
    # types as the universe of valid booking pairs.
    local_booked = _fetch_bank_entry_accounts(local_conn, remote_entity_in_local)
    remote_booked = _fetch_bank_entry_accounts(remote_conn, local_entity_in_remote)
    booking_check = _check_booking_symmetry(
        matched,
        local_booked,
        remote_booked,
        account_mappings,
    )

    # Summary
    tx_issues = len(unmatched_local) + len(unmatched_remote)
    doc_issues = len(doc_comparison["type_issues"]) + len(doc_comparison["date_issues"])
    alloc_issues = (
        len(alloc_check["one_sided"])
        + len(alloc_check["mismatched"])
        + len([s for s in alloc_check["symmetric"] if not s["vat_ok"]])
    )
    undocumented = len(alloc_check["undocumented"])
    accrual_issues = len(accrual_check["asymmetric"])
    vat_issues = len(vat_check["inconsistent"])
    balance_ok = balance_check["is_balanced"]
    cc_issues = len(cc_check["unmatched_local"]) + len(cc_check["unmatched_remote"])
    cc_balance_ok = cc_check["is_balanced"]
    position_issues = (
        len(position_check["unmatched_local"])
        + len(position_check["unmatched_remote"])
        + len(position_check["inconsistent"])
    )
    interest_issues = 1 if interest_check["has_issues"] else 0
    bs_issues = len([p for p in bs_check["pairs"] if not p["ok"]])
    booking_issues = len(booking_check["inconsistent"])

    return {
        "local_company": local_info["name"],
        "remote_company": remote_info["name"],
        "local_entity_id": remote_entity_in_local,
        "remote_entity_id": local_entity_in_remote,
        "local_entity_name": local_entity_name_in_local,
        "remote_entity_name": remote_entity_name_in_remote,
        "summary": {
            "transaction_issues": tx_issues,
            "document_issues": doc_issues,
            "allocation_issues": alloc_issues,
            "undocumented_payments": undocumented,
            "accrual_issues": accrual_issues,
            "vat_issues": vat_issues,
            "balance_ok": balance_ok,
            "cc_issues": cc_issues,
            "cc_balance_ok": cc_balance_ok,
            "position_issues": position_issues,
            "interest_issues": interest_issues,
            "bs_issues": bs_issues,
            "booking_issues": booking_issues,
            "total_issues": (
                tx_issues
                + doc_issues
                + alloc_issues
                + accrual_issues
                + vat_issues
                + cc_issues
                + position_issues
                + interest_issues
                + bs_issues
                + booking_issues
                + (0 if balance_ok else 1)
                + (0 if cc_balance_ok else 1)
            ),
        },
        "transactions": {
            "matched": matched,
            "unmatched_local": unmatched_local,
            "unmatched_remote": unmatched_remote,
        },
        "documents": doc_comparison,
        "allocations": alloc_check,
        "accruals": accrual_check,
        "vat": vat_check,
        "balance": balance_check,
        "account_mappings": account_mappings,
        "current_accounts": cc_check,
        "positions": position_check,
        "interest": interest_check,
        "balance_sheet": bs_check,
        "booking": booking_check,
    }
