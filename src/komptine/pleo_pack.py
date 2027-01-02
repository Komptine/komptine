"""Pleo pack importer: bulk-import Pleo exports and attach their receipts.

A "pack" is a folder tree as downloaded/curated from Pleo: one or more export
files (``.xlsx``/``.csv``, sometimes nested in ``export_GENERIC_*`` subfolders)
plus receipt files named after the export's Receipt-number column
("1000123 - Hosting.pdf", "1000124.pdf", occasionally dot-prefixed hidden copies).

This module automates matching Pleo receipts to their transactions:

1. find + import every export file (atomic per file, duplicates skipped by
   the content-hash ``bank_ref``);
2. optionally, for each imported transaction, locate the receipt file by its
   Receipt number, upload it to R2, LLM-parse it into a document (reusing
   ``documents.parse_and_create_from_bytes`` — the same flow as the API route
   ``POST /files/{file_id}/parse-and-create``), align the document's entity
   with the transaction's, and allocate via ``matching.manual_match``.

Anything ambiguous is skipped and reported, never guessed: receipt numbers
shared by several transactions, multiple differing receipt files, files whose
hash is already a document, composite duplicates, incomplete LLM parses, and
documents dated in another year whose BNB accounts are already filed.

``dry_run`` produces the full plan (files, transactions, receipt pairings)
with zero writes and zero LLM calls.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from komptine.branding import display_name
from komptine.db import Connection
from komptine.exceptions import ValidationError

logger = logging.getLogger("komptine.pleo_pack")

_RECEIPT_NUMBER_RE = re.compile(r"^(\d{5,})(?!\d)")
_RECEIPT_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".heic", ".tiff", ".webp"}
_EXPORT_EXTENSIONS = {".xlsx", ".csv"}
_JUNK_NAMES = {"desktop.ini", "thumbs.db"}


@dataclass
class ExportFileResult:
    """Outcome (or plan) for one Pleo export file."""

    path: str
    rows: int = 0
    error: str | None = None
    inserted: int | None = None  # real run
    dup_skipped: int | None = None  # real run
    already_in_db: int | None = None  # dry run


@dataclass
class ReceiptAttachment:
    """Outcome (or plan) for one receipt-number pairing."""

    receipt_number: str
    action: str  # "attach" (planned) | "attached" | "skip"
    reason: str | None = None
    bank_ref: str | None = None
    tx_id: int | None = None
    tx_date: str | None = None
    tx_amount: str | None = None
    merchant: str | None = None
    receipt_file: str | None = None
    document_id: str | None = None
    allocated: str | None = None


@dataclass
class PleoPackResult:
    """Full report of a pleo-pack run (or dry-run plan)."""

    directory: str
    dry_run: bool
    exports: list[ExportFileResult] = field(default_factory=list)
    receipts: list[ReceiptAttachment] = field(default_factory=list)
    receipt_files_found: int = 0


def receipt_number_of_filename(name: str) -> str | None:
    """Receipt number a receipt filename starts with, or None.

    Pleo receipt files are named ``<number>[ - description].<ext>``; hidden
    copies may carry leading dots which are stripped before matching. The
    number must not be immediately followed by another digit (so 1000001
    never matches a file for 10000012).
    """
    match = _RECEIPT_NUMBER_RE.match(name.lstrip("."))
    return match.group(1) if match else None


def _is_pleo_export(path: Path) -> bool:
    """Whether a file is readable as a Pleo export (header-detected)."""
    from komptine.bank import _is_pleo_header_row, _pleo_xlsx_rows

    if path.suffix.lower() == ".csv":
        import csv

        try:
            with open(path, encoding="utf-8-sig", newline="") as f:
                header = next(csv.reader(f), None)
        except OSError:
            return False
        return header is not None and _is_pleo_header_row(tuple(header))

    try:
        return bool(_pleo_xlsx_rows(path))
    except ValidationError:
        return False
    except Exception:  # not a readable workbook at all
        return False


def scan_pack(directory: Path) -> tuple[list[Path], list[Path]]:
    """Recursively split a pack folder into (export files, receipt candidates).

    Export files are ``.xlsx``/``.csv`` with a detectable Pleo header (exports
    are often nested in ``export_GENERIC_*`` subfolders, hence the recursive
    walk); receipt candidates are PDF/image files. Junk (desktop.ini, Office
    lock files, AppleDouble ``._*`` copies) is ignored.
    """
    exports: list[Path] = []
    receipts: list[Path] = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file():
            continue
        name = path.name
        if name.lower() in _JUNK_NAMES or name.startswith(("~$", "._")):
            continue
        suffix = path.suffix.lower()
        if suffix in _EXPORT_EXTENSIONS and _is_pleo_export(path):
            exports.append(path)
        elif suffix in _RECEIPT_EXTENSIONS:
            receipts.append(path)
    return exports, receipts


def _receipt_index(receipt_files: list[Path]) -> dict[str, list[Path]]:
    """Group receipt candidates by the receipt number their filename starts with."""
    index: dict[str, list[Path]] = {}
    for path in receipt_files:
        number = receipt_number_of_filename(path.name)
        if number:
            index.setdefault(number, []).append(path)
    return index


def _existing_bank_refs(
    conn: Connection, bank_account: str, currency: str, refs: list[str]
) -> set[str]:
    """Which of the given bank_refs already exist for the account (chunked IN)."""
    found: set[str] = set()
    for i in range(0, len(refs), 400):
        chunk = refs[i : i + 400]
        placeholders = ", ".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT bank_ref FROM bank_transactions "
            f"WHERE bank_account = ? AND currency = ? AND bank_ref IN ({placeholders})",
            (bank_account, currency, *chunk),
        ).fetchall()
        found.update(r["bank_ref"] for r in rows)
    return found


def _company_context(conn: Connection) -> tuple[str, str | None]:
    """(company_name, company_vat) from company_info, with the API's defaults."""
    row = conn.execute("SELECT value FROM company_info WHERE key = 'name'").fetchone()
    name = row["value"] if row else display_name()
    row = conn.execute("SELECT value FROM company_info WHERE key = 'vat_number'").fetchone()
    vat = row["value"] if row else None
    return name, vat


def _receipt_file_for_number(
    number: str, candidates: list[Path]
) -> tuple[Path | None, bytes | None, str | None, str | None]:
    """Pick the receipt file for a number: (path, data, md5, skip_reason).

    Multiple candidates are fine when they are byte-identical copies (the
    same receipt often sits both in the month folder and in the receipts
    subfolder); differing contents are ambiguous and skipped.
    """
    from komptine.utils import compute_md5

    if not candidates:
        return None, None, None, "no receipt file found"
    loaded: list[tuple[Path, bytes, str]] = []
    for path in sorted(candidates):
        data = path.read_bytes()
        loaded.append((path, data, compute_md5(data)))
    hashes = {md5 for _, _, md5 in loaded}
    if len(hashes) > 1:
        names = ", ".join(str(p) for p, _, _ in loaded)
        return None, None, None, f"multiple differing receipt files for {number}: {names}"
    path, data, md5 = loaded[0]
    return path, data, md5, None


def _upload_receipt(conn: Connection, file_id: str, data: bytes, filename: str) -> None:
    """Upload a new receipt file to R2 and register it in document_files."""
    from komptine.documents import count_pdf_pages, create_document_file
    from komptine.storage import upload_file

    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    if content_type.startswith("application/pdf"):
        page_count = count_pdf_pages(data)
    elif content_type.startswith("image/"):
        page_count = 1
    else:
        page_count = None
    upload_file(file_id, data, filename, content_type)
    create_document_file(
        conn, file_id, filename, content_type, len(data), page_count=page_count, data=data
    )


def run_pleo_pack(
    conn_factory: Callable[[], Connection],
    directory: Path,
    bank_account: str,
    *,
    currency: str = "EUR",
    attach_receipts: bool = False,
    dry_run: bool = False,
) -> PleoPackResult:
    """Import a Pleo pack folder and (optionally) attach its receipts.

    ``conn_factory`` opens DB connections (one primary for the run, fresh
    ones per phase inside the shared parse-and-create flow). With
    ``dry_run`` the full plan is computed — export files, row counts,
    duplicate detection, receipt pairings — with zero writes and zero LLM
    calls.
    """
    from komptine.bank import import_bank_csv, parse_statement_rows

    result = PleoPackResult(directory=str(directory), dry_run=dry_run)

    conn = conn_factory()
    try:
        registered = conn.execute(
            "SELECT 1 FROM bank_accounts WHERE iban = ? AND currency = ?",
            (bank_account, currency),
        ).fetchone()
        if registered is None:
            msg = (
                f"No bank account registered for IBAN {bank_account} ({currency}). "
                f"Register it first with: komptine bank add-account {bank_account} <account_code>"
            )
            raise ValidationError(msg)

        export_files, receipt_files = scan_pack(directory)
        receipt_idx = _receipt_index(receipt_files)
        result.receipt_files_found = len(receipt_files)

        # --- Phase 1: import export files (atomic per file, dups skipped) ---
        all_rows: list[dict] = []  # across files, deduped by bank_ref
        seen_refs: set[str] = set()
        for path in export_files:
            report = ExportFileResult(path=str(path))
            result.exports.append(report)
            try:
                rows = parse_statement_rows(path, bank_account, "pleo", currency)
            except ValidationError as exc:
                report.error = str(exc)
                continue
            report.rows = len(rows)
            for row in rows:
                if row["bank_ref"] not in seen_refs:
                    seen_refs.add(row["bank_ref"])
                    all_rows.append(row)
            if dry_run:
                existing = _existing_bank_refs(
                    conn, bank_account, currency, [r["bank_ref"] for r in rows]
                )
                report.already_in_db = len(existing)
            else:
                try:
                    imported = import_bank_csv(conn, path, bank_account, "pleo", currency)
                except ValidationError as exc:
                    report.error = str(exc)
                    continue
                report.inserted = imported.inserted
                report.dup_skipped = imported.skipped

        # --- Phase 2: pair + attach receipts ---
        if attach_receipts:
            result.receipts = _attach_receipts(
                conn,
                conn_factory,
                all_rows,
                receipt_idx,
                bank_account,
                currency,
                dry_run=dry_run,
            )
        return result
    finally:
        conn.close()


def _attach_receipts(
    conn: Connection,
    conn_factory: Callable[[], Connection],
    all_rows: list[dict],
    receipt_idx: dict[str, list[Path]],
    bank_account: str,
    currency: str,
    *,
    dry_run: bool,
) -> list[ReceiptAttachment]:
    """Pair parsed export rows with receipt files and attach (or plan)."""
    from komptine.documents import (
        ParseAndCreateError,
        get_document_file,
        parse_and_create_from_bytes,
    )
    from komptine.exercise import load_closing
    from komptine.matching import manual_match
    from komptine.year_close import bnb_filed_calendar_years

    closing = load_closing(conn)
    filed_years = bnb_filed_calendar_years(conn)  # a long exercise's earlier years too
    company_name, company_vat = _company_context(conn)

    # Group rows by receipt number; a number shared by several distinct
    # transactions (e.g. the GENERIC export's placeholder id on receipt-less
    # rows) is ambiguous and skipped.
    by_number: dict[str, list[dict]] = {}
    for row in all_rows:
        raw = json.loads(row["raw_data"]) if row.get("raw_data") else {}
        number = str(raw.get("Receipt") or "").strip()
        if _RECEIPT_NUMBER_RE.fullmatch(number):
            by_number.setdefault(number, []).append(row)

    actions: list[ReceiptAttachment] = []
    for number in sorted(by_number):
        rows = by_number[number]
        if len(rows) > 1:
            actions.append(
                ReceiptAttachment(
                    receipt_number=number,
                    action="skip",
                    reason=f"receipt number shared by {len(rows)} transactions",
                )
            )
            continue

        row = rows[0]
        raw = json.loads(row["raw_data"]) if row.get("raw_data") else {}
        action = ReceiptAttachment(
            receipt_number=number,
            action="skip",
            bank_ref=row["bank_ref"],
            tx_date=row["tx_date"],
            tx_amount=row["amount"],
            merchant=raw.get("Source description") or row.get("counterparty_name"),
        )
        actions.append(action)

        tx = conn.execute(
            "SELECT id, entity_id, tx_date, amount, counterparty_name "
            "FROM bank_transactions "
            "WHERE bank_account = ? AND currency = ? AND bank_ref = ?",
            (bank_account, currency, row["bank_ref"]),
        ).fetchone()
        if tx is None and not dry_run:
            action.reason = "bank transaction not found (import failed?)"
            continue
        if tx is not None:
            action.tx_id = tx["id"]
            allocated = conn.execute(
                "SELECT COUNT(*) AS n FROM allocations WHERE bank_transaction_id = ?",
                (tx["id"],),
            ).fetchone()
            if allocated["n"] > 0:
                action.reason = "transaction already has document(s) allocated"
                continue

        receipt_path, data, file_id, skip_reason = _receipt_file_for_number(
            number, receipt_idx.get(number, [])
        )
        if skip_reason:
            action.reason = skip_reason
            continue
        action.receipt_file = str(receipt_path)

        existing_doc = conn.execute(
            "SELECT id, is_void FROM documents WHERE id = ?", (file_id,)
        ).fetchone()
        if existing_doc and not existing_doc["is_void"]:
            action.reason = f"file hash is already document {file_id}"
            continue
        df = get_document_file(conn, file_id)
        if df is not None and df.document_id:
            action.reason = f"file already linked to document {df.document_id}"
            continue

        if dry_run:
            action.action = "attach"
            continue

        # --- Real writes from here on ---
        try:
            if df is None:
                filename = receipt_path.name.lstrip(".")
                _upload_receipt(conn, file_id, data, filename)
            created = parse_and_create_from_bytes(
                conn_factory,
                file_id,
                company_name=company_name,
                company_vat=company_vat,
                data=data,
            )
        except ParseAndCreateError as exc:
            action.reason = f"parse-and-create failed ({exc.status_code}): {exc.detail}"
            continue
        except Exception as exc:  # storage errors etc. — report, keep going
            action.reason = f"{type(exc).__name__}: {exc}"
            continue

        doc_id = created["document_id"]
        action.document_id = doc_id

        if created.get("duplicate_of"):
            action.reason = f"composite duplicate of document {created['duplicate_of']}"
            continue

        doc_date = created["parsed"].get("document_date") or ""
        doc_year = closing.year_of(doc_date) if doc_date[:4].isdigit() else None
        tx_year = closing.year_of(tx["tx_date"])
        if doc_year is not None and doc_year != tx_year and doc_year in filed_years:
            action.reason = (
                f"document dated {doc_date} falls in BNB-filed year {doc_year} "
                f"(transaction is {tx['tx_date']}) — review manually"
            )
            continue

        # Align entities so the allocation passes the identity check: the
        # transaction's entity is authoritative for the document; a
        # transaction without an entity adopts the document's. The change is
        # committed with the match, which commits, or undone with its refusal.
        if tx["entity_id"] is not None:
            if created["entity_id"] != tx["entity_id"]:
                conn.execute(
                    "UPDATE documents SET entity_id = ? WHERE id = ?",
                    (tx["entity_id"], doc_id),
                )
        elif created["entity_id"] is not None:
            conn.execute(
                "UPDATE bank_transactions SET entity_id = ? WHERE id = ?",
                (created["entity_id"], tx["id"]),
            )

        try:
            amount, _sign_warning = manual_match(conn, tx["id"], doc_id)
        except ValidationError as exc:
            conn.rollback()
            action.reason = f"document created ({doc_id}) but match failed: {exc}"
            continue

        action.action = "attached"
        action.allocated = str(amount)
        logger.info(
            "pleo-pack: attached receipt %s -> tx %s doc %s (%s)",
            number,
            tx["id"],
            doc_id,
            amount,
        )
    return actions
