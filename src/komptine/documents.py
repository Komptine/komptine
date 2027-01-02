"""documents CSV document import and management."""

from __future__ import annotations

import csv
import json
import logging
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from komptine.db import Connection, OperationalError, Row
from komptine.exceptions import ValidationError
from komptine.locked_years import hold, holds, years_read_through
from komptine.utils import (
    compute_composite_hash,
    normalize_vat_number,
    parse_date,
    parse_decimal,
    parse_structured_comm,
)
from komptine.vat import check_grid_document_type_compatibility

logger = logging.getLogger("komptine.documents")


def validate_entity_id(conn: Connection, entity_id: int | None) -> None:
    """Raise if entity_id is not None and does not reference a real entity."""
    if entity_id is None:
        return
    if not isinstance(entity_id, int):
        raise ValidationError(
            f"entity_id must be an integer, got {type(entity_id).__name__}: {entity_id!r}"
        )
    row = conn.execute("SELECT id FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if row is None:
        raise ValidationError(f"entity_id {entity_id} does not match any entity")


@dataclass(frozen=True)
class Document:
    """A parsed invoice or credit note from a documents CSV."""

    id: str
    composite_hash: str
    document_type: str
    supplier_or_customer: str
    document_number: str
    document_date: str
    due_date: str | None
    amount_excl_vat: Decimal
    vat_amount: Decimal
    amount_incl_vat: Decimal
    currency: str
    description: str | None
    source_file: str
    structured_comm: str | None
    supplier_country_code: str | None
    supplier_vat: str | None
    is_void: bool
    not_invoice_or_assimilated: bool = False
    duplicate_of: str | None = None
    file_key: str | None = None
    payment_reference: str | None = None
    document_date_extracted: str | None = None
    entity_id: int | None = None
    addressee_entity_id: int | None = None


@dataclass(frozen=True)
class DocumentVatLine:
    """A VAT line on a document."""

    vat_rate: Decimal
    base_amount: Decimal
    vat_amount: Decimal
    vat_grid_code: str | None


def derive_headline_from_vat_lines(
    vat_lines: list[DocumentVatLine],
) -> tuple[Decimal, Decimal, Decimal]:
    """Derive headline amounts from VAT lines (the single source of truth).

    Returns (amount_excl_vat, vat_amount, amount_incl_vat).
    """
    excl = sum((vl.base_amount for vl in vat_lines), Decimal("0"))
    vat = sum((vl.vat_amount for vl in vat_lines), Decimal("0"))
    return excl, vat, excl + vat


def _years_reading_a_document(conn: Connection, doc_id: str, *args, **kwargs) -> frozenset[int]:
    return years_read_through(conn, document_ids=[doc_id])


def _years_reading_two_documents(
    conn: Connection, doc_id: str, original_id: str, *args, **kwargs
) -> frozenset[int]:
    return years_read_through(conn, document_ids=[doc_id, original_id])


def _years_reading_a_new_document(conn: Connection, document_date: str) -> frozenset[int]:
    """The years that read a document for its date alone: no link gives it another yet.

    Those of the quarters whose return komptine prepares, on the invoice basis.
    """
    from komptine.vat_filing import years_reading

    return years_reading(conn, [document_date])


@holds(
    "Recording this document",
    years=lambda conn, *, document_date, **stated: _years_reading_a_new_document(
        conn, document_date
    ),
)
def create_internal_document(
    conn: Connection,
    *,
    document_type: str,
    supplier_or_customer: str,
    document_number: str,
    document_date: str,
    vat_lines: list[DocumentVatLine],
    description: str,
    source_tag: str,
    entity_id: int | None = None,
    addressee_entity_id: int | None = None,
    currency: str = "EUR",
) -> str:
    """Create a document that has no source file — a pièce the company issues itself.

    Some income leaves no incoming pièce: an event ticket sold at the door,
    a contribution arriving by bank transfer, a refund granted. The turnover and
    its output VAT still have to be recorded and the payment still has to be
    documentable, so the document is generated from what is known rather than
    parsed from a PDF. Such rows carry ``file_key = ''`` and a ``source_file``
    naming the generator (``internal:…``) — the marker that separates a
    self-issued pièce from a parsed one.

    The headline amounts are DERIVED from *vat_lines* (the single source of
    truth), never passed in, so a synthetic document cannot disagree with its own
    VAT breakdown. *description* is mandatory and should state why the document
    exists: it is the only provenance a reader gets, there being no file to open.

    Args:
        conn: Database connection. Commits on success.
        document_type: e.g. ``sale_invoice``, ``credit_note_sale_reversal``.
        supplier_or_customer: Counterparty name as it should read on the pièce.
        document_number: The issuer's own reference (must not collide with an existing
            live document of the same supplier and date).
        document_date: ISO date.
        vat_lines: At least one line; each needs a ``vat_grid_code`` compatible
            with *document_type*.
        description: Why this document exists — mandatory, non-empty.
        source_tag: Generator tag, stored as ``source_file`` (``internal:`` is
            prepended when absent).
        entity_id: Canonical counterparty. Required before the document can be
            allocated to a bank transaction, so pass it when known.
        addressee_entity_id: Beneficiary entity, when known.
        currency: Document currency (default EUR).

    Returns:
        The new document id (MD5 of the natural key — there is no file hash).

    Raises:
        ValidationError: On an empty description/number/supplier, no VAT lines, a
            missing or incompatible grid code, an unknown entity, or a composite
            duplicate of an existing live document.
    """
    import hashlib

    if not description.strip():
        raise ValidationError("description is required for an internal document")
    if not document_number.strip():
        raise ValidationError("document_number is required for an internal document")
    if not supplier_or_customer.strip():
        raise ValidationError("supplier_or_customer is required for an internal document")
    if not vat_lines:
        raise ValidationError("at least one VAT line is required for an internal document")
    for idx, vl in enumerate(vat_lines):
        if not vl.vat_grid_code:
            raise ValidationError(f"vat_lines[{idx}] missing vat_grid_code")
        compat_err = check_grid_document_type_compatibility(document_type, vl.vat_grid_code)
        if compat_err:
            raise ValidationError(f"vat_lines[{idx}]: {compat_err}")

    validate_entity_id(conn, entity_id)
    validate_entity_id(conn, addressee_entity_id)

    excl, vat, incl = derive_headline_from_vat_lines(vat_lines)
    composite_hash = compute_composite_hash(supplier_or_customer, document_number, document_date)
    # A purchase from that party with the same number and date is another document.
    dup = conn.execute(
        "SELECT id FROM documents WHERE composite_hash = ? AND document_type = ? AND is_void = 0",
        (composite_hash, document_type),
    ).fetchone()
    if dup:
        raise ValidationError(
            f"A live {document_type} with the same supplier/number/date already exists "
            f"({dup['id'][:12]}…): {supplier_or_customer} / {document_number} / {document_date}"
        )

    source_file = source_tag if source_tag.startswith("internal:") else f"internal:{source_tag}"
    key = f"{supplier_or_customer}|{document_number}|{document_date}|{incl}"
    doc_id = hashlib.md5(f"{source_file}|{key}".encode()).hexdigest()
    held = conn.execute("SELECT document_type FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if held is not None and held["document_type"] != document_type:
        # That id is another type's (a purchase from the party the company sold to, with
        # the same number, date and amount): this one's id names its type too. The ids
        # already given keep their spelling, so a document recorded again still meets its own.
        doc_id = hashlib.md5(f"{source_file}|{document_type}|{key}".encode()).hexdigest()
        held = conn.execute("SELECT 1 FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if held is not None:
        raise ValidationError(f"Internal document {doc_id} already exists")

    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, currency, "
        "description, source_file, file_key, entity_id, addressee_entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)",
        (
            doc_id,
            composite_hash,
            document_type,
            supplier_or_customer,
            document_number,
            document_date,
            str(excl),
            str(vat),
            str(incl),
            currency,
            description,
            source_file,
            entity_id,
            addressee_entity_id,
        ),
    )
    for vl in vat_lines:
        conn.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES (?, ?, ?, ?, ?)",
            (doc_id, str(vl.vat_rate), str(vl.base_amount), str(vl.vat_amount), vl.vat_grid_code),
        )
    conn.commit()
    logger.info(
        "create_internal_document: %s %s %s %s", doc_id, document_number, document_date, incl
    )
    return doc_id


@dataclass(frozen=True)
class ParseAttempt:
    """A single LLM parse attempt for a document file."""

    id: int
    file_hash: str
    parsed_at: str
    source: str
    document_type: str | None
    supplier_or_customer: str | None
    document_number: str | None
    document_date: str | None
    due_date: str | None
    amount_excl_vat: str | None
    vat_amount: str | None
    amount_incl_vat: str | None
    currency: str | None
    description: str | None
    supplier_country_code: str | None
    supplier_vat: str | None
    structured_comm: str | None
    payment_reference: str | None
    vat_lines: list[dict] | None


def save_parse_attempt(
    conn: Connection,
    file_hash: str,
    parsed: dict,
    source: str = "parse",
) -> int:
    """Persist an LLM parse attempt and return its row id."""
    vat_lines = parsed.get("vat_lines")
    vat_lines_json = json.dumps(vat_lines) if vat_lines is not None else None

    cur = conn.execute(
        "INSERT INTO document_parse_attempts "
        "(file_hash, source, document_type, supplier_or_customer, document_number, "
        "document_date, due_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, description, supplier_country_code, supplier_vat, "
        "structured_comm, payment_reference, vat_lines_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            file_hash,
            source,
            parsed.get("document_type"),
            parsed.get("supplier_or_customer"),
            parsed.get("document_number"),
            parsed.get("document_date"),
            parsed.get("due_date"),
            parsed.get("amount_excl_vat"),
            parsed.get("vat_amount"),
            parsed.get("amount_incl_vat"),
            parsed.get("currency"),
            parsed.get("description"),
            parsed.get("supplier_country_code"),
            parsed.get("supplier_vat"),
            parsed.get("structured_comm"),
            parsed.get("payment_reference"),
            vat_lines_json,
        ),
    )
    conn.commit()
    return cur.lastrowid


def get_parse_attempts(conn: Connection, file_hash: str) -> list[ParseAttempt]:
    """Return all parse attempts for a file, most recent first."""
    rows = conn.execute(
        "SELECT id, file_hash, parsed_at, source, document_type, "
        "supplier_or_customer, document_number, document_date, due_date, "
        "amount_excl_vat, vat_amount, amount_incl_vat, currency, description, "
        "supplier_country_code, supplier_vat, structured_comm, payment_reference, "
        "vat_lines_json "
        "FROM document_parse_attempts WHERE file_hash = ? ORDER BY parsed_at DESC",
        (file_hash,),
    ).fetchall()
    return [
        ParseAttempt(
            id=r["id"],
            file_hash=r["file_hash"],
            parsed_at=r["parsed_at"],
            source=r["source"],
            document_type=r["document_type"],
            supplier_or_customer=r["supplier_or_customer"],
            document_number=r["document_number"],
            document_date=r["document_date"],
            due_date=r["due_date"],
            amount_excl_vat=r["amount_excl_vat"],
            vat_amount=r["vat_amount"],
            amount_incl_vat=r["amount_incl_vat"],
            currency=r["currency"],
            description=r["description"],
            supplier_country_code=r["supplier_country_code"],
            supplier_vat=r["supplier_vat"],
            structured_comm=r["structured_comm"],
            payment_reference=r["payment_reference"],
            vat_lines=json.loads(r["vat_lines_json"]) if r["vat_lines_json"] else None,
        )
        for r in rows
    ]


def count_parse_attempts(conn: Connection, file_hash: str) -> int:
    """Return number of parse attempts for a file."""
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM document_parse_attempts WHERE file_hash = ?",
        (file_hash,),
    ).fetchone()
    return row["cnt"]


@dataclass(frozen=True)
class DocumentImportResult:
    """Result of a documents CSV import."""

    inserted: int
    skipped: int
    duplicates_marked: int
    warnings: list[str]


@dataclass(frozen=True)
class DuplicateDetectionResult:
    """Result of a batch duplicate detection scan."""

    duplicates_marked: int
    duplicates_cleared: int


def _row_to_document(row: Row) -> Document:
    """Convert a database row to a Document."""
    return Document(
        id=row["id"],
        composite_hash=row["composite_hash"],
        document_type=row["document_type"],
        supplier_or_customer=row["supplier_or_customer"],
        document_number=row["document_number"],
        document_date=row["document_date"],
        due_date=row["due_date"],
        amount_excl_vat=Decimal(row["amount_excl_vat"]),
        vat_amount=Decimal(row["vat_amount"]),
        amount_incl_vat=Decimal(row["amount_incl_vat"]),
        currency=row["currency"],
        description=row["description"],
        source_file=row["source_file"],
        structured_comm=row["structured_comm"],
        supplier_country_code=row["supplier_country_code"],
        supplier_vat=row["supplier_vat"],
        is_void=bool(row["is_void"]),
        not_invoice_or_assimilated=bool(row["not_invoice_or_assimilated"]),
        duplicate_of=row["duplicate_of"],
        file_key=row["file_key"],
        payment_reference=row["payment_reference"],
        document_date_extracted=row["document_date_extracted"],
        entity_id=row["entity_id"],
        addressee_entity_id=row["addressee_entity_id"],
    )


def _map_invoice_type(type_code: str) -> str:
    """Map InvoiceTypeCode to document_type."""
    code = type_code.strip()
    if code == "380":
        return "purchase_invoice"
    if code == "381":
        return "credit_note_purchase_reversal"
    return "other"


def parse_vat_lines(vat_lines_str: str | None) -> list[DocumentVatLine]:
    """Parse the vat_lines column from documents CSV.

    Format: semicolon-separated tuples of rate:base:amount:grid
    Example: 0.21:1000.00:210.00:82;0.06:500.00:30.00:81
    """
    if not vat_lines_str or not vat_lines_str.strip():
        return []

    result = []
    for part in vat_lines_str.strip().split(";"):
        part = part.strip()
        if not part:
            continue
        fields = part.split(":")
        if len(fields) < 3:
            msg = f"Invalid vat_lines tuple (expected rate:base:amount[:grid]): {part!r}"
            raise ValidationError(msg)
        vat_rate = parse_decimal(fields[0])
        base_amount = parse_decimal(fields[1])
        vat_amount = parse_decimal(fields[2])
        grid_code = fields[3].strip() if len(fields) > 3 and fields[3].strip() else None
        result.append(DocumentVatLine(vat_rate, base_amount, vat_amount, grid_code))

    return result


def _enforce_sale_vat_grids(
    vat_lines: list[DocumentVatLine], *, keep_zero_rate_sale_grid: bool = False
) -> list[DocumentVatLine]:
    """Override vat_grid_code on sales VAT lines based on rate.

    With ``keep_zero_rate_sale_grid`` (see ``validate_vat_lines``) a 0 % line keeps
    the grid it names, which must be one of the 0 % sale grids.
    """
    from komptine.vat import NON_VAT_GRIDS, RATE_TO_OUTPUT_GRID
    from komptine.vat_filing import ZERO_RATE_SALE_GRIDS

    result = []
    for vl in vat_lines:
        if vl.vat_grid_code in NON_VAT_GRIDS:
            result.append(vl)
            continue
        norm_rate = vl.vat_rate / 100 if vl.vat_rate > 1 else vl.vat_rate
        if keep_zero_rate_sale_grid and norm_rate == 0:
            if vl.vat_grid_code not in ZERO_RATE_SALE_GRIDS:
                raise ValidationError(
                    f"a 0 % sale names its grid (00, 44, 45, 46 or 47), not {vl.vat_grid_code}"
                )
            result.append(vl)
            continue
        expected = RATE_TO_OUTPUT_GRID.get(norm_rate)
        if expected is not None and vl.vat_grid_code != expected:
            vl = DocumentVatLine(vl.vat_rate, vl.base_amount, vl.vat_amount, expected)
        result.append(vl)
    return result


def _enforce_autoliquidation_rates(
    vat_lines: list[DocumentVatLine],
) -> list[DocumentVatLine]:
    """Force vat_rate=0 and vat_amount=0 for autoliquidation grids (45/86/87/88)."""
    from komptine.vat import AUTOLIQUIDATION_GRIDS

    result = []
    for vl in vat_lines:
        if vl.vat_grid_code in AUTOLIQUIDATION_GRIDS and (
            vl.vat_rate != Decimal("0") or vl.vat_amount != Decimal("0")
        ):
            vl = DocumentVatLine(
                Decimal("0"),
                vl.base_amount + vl.vat_amount,
                Decimal("0"),
                vl.vat_grid_code,
            )
        result.append(vl)
    return result


_SALE_DOCUMENT_TYPES = ("sale_invoice", "credit_note_sale_reversal")
_SALE_TYPES_SQL = "('sale_invoice', 'credit_note_sale_reversal')"


def normalize_document_number(document_number: str | None, doc_id: str | None = None) -> str:
    """Canonical comparable form of a document number, or ``''`` when unknown.

    One single normalization rule used across creation-time duplicate lookup,
    batch rescanning (:func:`detect_duplicates`), :func:`dedup_void`, and
    ``vat_filing`` so Python and SQLite can never disagree on Unicode case
    (e.g. ``É`` vs ``é``), combining accents, tabs/NBSP/internal whitespace, or
    file-hash placeholders (exact verbatim match to ``doc_id``).
    """
    if not document_number:
        return ""
    raw = document_number.strip()
    if not raw:
        return ""
    if doc_id and raw == doc_id.strip():
        return ""
    return " ".join(unicodedata.normalize("NFKC", raw).split()).casefold()


def duplicate_amount_key(gross: str, currency: str | None) -> tuple[Decimal, str]:
    """Compare exact monetary values even when TEXT amounts have different scales."""
    return Decimal(gross), (currency or "").strip().upper() or "EUR"


def _linked_document_ids(conn: Connection, doc_ids: list[str] | None = None) -> set[str]:
    """Document IDs currently linked to a payment (``allocations`` or ``entry_document_links``)."""
    if doc_ids is not None:
        if not doc_ids:
            return set()
        linked: set[str] = set()
        for start in range(0, len(doc_ids), 400):
            batch = doc_ids[start : start + 400]
            marks = ",".join("?" * len(batch))
            for r in conn.execute(
                f"SELECT DISTINCT document_id FROM allocations WHERE document_id IN ({marks}) "
                "UNION "
                "SELECT DISTINCT document_id FROM entry_document_links "
                f"WHERE document_id IN ({marks})",
                batch + batch,
            ).fetchall():
                linked.add(r["document_id"])
        return linked
    return {
        r["document_id"]
        for r in conn.execute(
            "SELECT DISTINCT document_id FROM allocations "
            "UNION "
            "SELECT DISTINCT document_id FROM entry_document_links"
        ).fetchall()
    }


def _locked_period_check(conn: Connection) -> Callable[[str], bool]:
    """Predicate returning True for any ``YYYY-MM-DD`` date in a locked period.

    Locked periods are years with an active ``year_snapshots`` row (closed),
    years with a BNB or BizTax filing in ``annual_filings``, and quarters or
    months filed in komptine or imported from elsewhere. Neither a duplicate
    scan nor a bulk void can change documents inside a locked period.
    """
    from komptine.vat import submission_is_filed
    from komptine.year_close import biztax_filed_calendar_years, bnb_filed_calendar_years

    locked_years: set[int] = set()
    try:
        for r in conn.execute(
            "SELECT DISTINCT year FROM year_snapshots WHERE superseded_at IS NULL"
        ).fetchall():
            locked_years.add(int(r["year"]))
    except OperationalError:
        pass
    try:  # a filing locks every year of its exercise, a long first exercise's earlier ones too
        locked_years |= bnb_filed_calendar_years(conn)
        locked_years |= biztax_filed_calendar_years(conn, filed_before=None)
    except OperationalError:
        pass

    filed_quarters: set[tuple[int, int]] = set()
    filed_months: set[tuple[int, int]] = set()
    # record_filing writes the same receipt as import_submission. Only the
    # explicitly unfiled placeholder (no date and no grids) leaves a period open.
    for r in conn.execute(
        "SELECT period_type, year, period, grid_data, submission_date FROM vat_submissions"
    ).fetchall():
        if not submission_is_filed(r["grid_data"], submission_date=r["submission_date"]):
            continue
        if r["period_type"] == "quarter":
            filed_quarters.add((int(r["year"]), int(r["period"])))
        elif r["period_type"] == "month":
            filed_months.add((int(r["year"]), int(r["period"])))

    if not locked_years and not filed_quarters and not filed_months:
        return lambda _date: False

    from komptine.exercise import load_closing

    closing = load_closing(conn)

    def _is_locked(doc_date: str) -> bool:
        if not doc_date or len(doc_date) < 4:
            return False
        try:
            y = int(doc_date[:4])
        except ValueError:
            return False
        if locked_years and closing.year_of(doc_date) in locked_years:
            return True
        if (filed_quarters or filed_months) and len(doc_date) >= 7:
            try:
                m = int(doc_date[5:7])
            except ValueError:
                return False
            if (y, m) in filed_months or (y, (m - 1) // 3 + 1) in filed_quarters:
                return True
        return False

    return _is_locked


def _find_duplicate_original(
    conn: Connection,
    supplier: str,
    document_date: str,
    amount_incl_vat: str,
    structured_comm: str | None = None,
    entity_id: int | None = None,
    *,
    document_type: str,
    currency: str | None = "EUR",
    document_number: str | None = None,
    exclude_id: str | None = None,
) -> str | None:
    """Find an existing non-void document that is a duplicate.

    Matches on entity+date+amount (preferred), supplier+date+amount (fallback),
    or structured_comm + date + amount (if non-null), always with the same
    **polarity** and **side** (sale vs purchase): a credit note is never a
    duplicate of the invoice it reverses, and a sale is never a duplicate of a
    purchase (see :func:`detect_duplicates`).

    For the company's own sales (``sale_invoice`` and
    ``credit_note_sale_reversal``), Belgian VAT law (art. 5 §1, 1° and art. 12
    of Royal Decree n° 1 of 29 December 1992) requires every issued invoice or
    credit note to carry a unique sequential number:

    - A numbered own sale matches another live numbered own sale carrying the
      same :func:`normalize_document_number` (Unicode case- and
      whitespace-insensitive), never a differently-numbered invoice.
    - If no exact numbered match exists, a numbered own sale also matches a
      **payment-linked** unnumbered live original (preserving the linked
      original when an unnumbered PDF was matched to a payment before the
      numbered copy arrived), provided that linked original is not already
      paired with a differently-numbered sale.
    - A missing number (blank, or the exact file-hash placeholder stored when
      no number was extracted) is treated as unknown: an unnumbered sale
      matches any live original of the same customer, date, amount, side and
      polarity (preferring a numbered original).

    It is the one duplicate predicate of every creation path: the CSV import,
    ``create_document_from_parsed`` (every reading path) and
    ``POST /documents``. ``exclude_id`` leaves out the document being created,
    when a row with its id may already exist.

    The structured comm is deliberately NOT an identity key on its own: on a
    tax, syndic, telecom or insurance document it is a *permanent payer
    reference* (an OGM built from the enterprise number, a policy number, a
    customer number), printed identically on every statement the counterparty
    ever sends.  Treating it as a pièce identifier welds unrelated invoices
    into one duplicate chain — see :func:`detect_duplicates`.

    Returns the original document ID if a match is found, None otherwise.
    Only matches against documents that are not themselves duplicates.
    """
    is_sale = document_type in _SALE_DOCUMENT_TYPES
    norm_number = normalize_document_number(document_number, exclude_id)
    same = (
        "AND is_void = 0 AND duplicate_of IS NULL "
        "AND (document_type LIKE 'credit_note%') = ? "
        f"AND (document_type IN {_SALE_TYPES_SQL}) = ? "
    )
    tail: list[object] = [int(document_type.startswith("credit_note")), int(is_sale)]
    if exclude_id is not None:
        same += "AND id != ? "
        tail.append(exclude_id)
    same += "ORDER BY created_at, rowid"

    keys: list[tuple[str, object]] = []
    if entity_id is not None:
        keys.append(("entity_id = ?", entity_id))
    keys.append(("supplier_or_customer = ?", supplier))
    if structured_comm:
        keys.append(("structured_comm = ?", structured_comm))

    # Amounts are TEXT. Compare exact Decimals (including old imports with a
    # different scale) after narrowing by date and party. A REAL cast loses cents.
    amount = duplicate_amount_key(amount_incl_vat, currency)
    candidates: list[Row] = []
    seen_ids: set[str] = set()
    for key, value in keys:
        for row in conn.execute(
            f"SELECT id, document_number, amount_incl_vat, currency FROM documents "
            f"WHERE {key} AND document_date = ? {same}",
            (value, document_date, *tail),
        ).fetchall():
            if row["id"] in seen_ids:
                continue
            if duplicate_amount_key(row["amount_incl_vat"], row["currency"]) == amount:
                seen_ids.add(row["id"])
                candidates.append(row)

    if not candidates:
        return None
    if not is_sale:
        return candidates[0]["id"]

    cand_nums = [
        (r["id"], normalize_document_number(r["document_number"], r["id"])) for r in candidates
    ]
    if not norm_number:
        # Unnumbered own sale: prefer a numbered original over another unnumbered scan.
        for cid, cnum in cand_nums:
            if cnum:
                return cid
        return cand_nums[0][0]

    # Numbered own sale — Pass 1: exact normalized number match.
    for cid, cnum in cand_nums:
        if cnum == norm_number:
            return cid

    # Pass 2: if a payment-linked unnumbered original exists (and no other live numbered
    # sale with a different number already competes for it), preserve that linked original.
    other_numbered = [cid for cid, cnum in cand_nums if cnum and cnum != norm_number]
    if other_numbered:
        return None
    unnumbered_ids = [cid for cid, cnum in cand_nums if not cnum]
    if not unnumbered_ids:
        return None
    linked_unnumbered = _linked_document_ids(conn, unnumbered_ids)
    for cid in unnumbered_ids:
        if cid not in linked_unnumbered:
            continue
        existing_dups = conn.execute(
            "SELECT id, document_number FROM documents WHERE duplicate_of = ? AND is_void = 0",
            (cid,),
        ).fetchall()
        conflict = any(
            (dn := normalize_document_number(d["document_number"], d["id"])) and dn != norm_number
            for d in existing_dups
        )
        if not conflict:
            return cid
    return None


def import_documents_csv(
    conn: Connection,
    csv_path: Path,
) -> DocumentImportResult:
    """Import documents from a documents CSV file.

    Requires file_hash and vat_lines columns. Each file_hash must reference
    an existing document_files row (files must be uploaded to R2 first).

    Returns an import result with counts and warnings.
    """
    from komptine.vat_filing import filing_mode

    logger.info("import_documents_csv: file=%s", csv_path.name)
    inserted = 0
    inserted_ids: list[str] = []
    #: The VAT numbers as the CSV wrote them: their prefix names the state that issued them.
    raw_vat_numbers: list[str] = []
    skipped = 0
    duplicates_marked = 0
    warnings: list[str] = []
    keep_zero_rate_sale_grid = filing_mode(conn) is not None

    with open(csv_path, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        has_file_hash = "file_hash" in fieldnames
        has_vat_lines = "vat_lines" in fieldnames

        if not has_file_hash:
            raise ValidationError(
                "CSV is missing the required 'file_hash' column. "
                "Each document must reference an uploaded file by its hash."
            )

        if not has_vat_lines:
            raise ValidationError(
                "CSV is missing the required 'vat_lines' column. "
                "VAT line breakdown is required for document import."
            )

        for row in reader:
            # file_hash is mandatory per row
            file_hash = row.get("file_hash", "").strip()
            if not file_hash:
                warnings.append(
                    f"Row with file {row.get('Filename', '?')}: empty file_hash, skipped"
                )
                skipped += 1
                continue

            # Validate that the file exists in document_files
            file_row = conn.execute(
                "SELECT id FROM document_files WHERE id = ?", (file_hash,)
            ).fetchone()
            if not file_row:
                warnings.append(
                    f"Row {row.get('ID', '?')}: file_hash {file_hash[:12]}... "
                    "not found in document_files, skipped"
                )
                skipped += 1
                continue

            # Check if already exists
            existing = conn.execute(
                "SELECT id FROM documents WHERE id = ?", (file_hash,)
            ).fetchone()
            if existing:
                skipped += 1
                continue

            # Map fields
            supplier = row.get("Supplier_PartyName", "").strip()
            if not supplier:
                supplier = "Unknown"

            doc_number = row.get("ID", "").strip()
            if not doc_number:
                warnings.append(
                    f"Row with file {row.get('Filename', '?')}: missing document number"
                )
                continue

            issue_date_raw = row.get("IssueDate", "").strip()
            if not issue_date_raw:
                warnings.append(f"Row {doc_number}: missing IssueDate")
                continue
            document_date = parse_date(issue_date_raw)

            from komptine.year_close import check_year_closed_for_date

            check_year_closed_for_date(conn, document_date)

            invoice_type_code = row.get("InvoiceTypeCode", "380").strip()
            document_type = _map_invoice_type(invoice_type_code)

            # Parse VAT lines — the single source of truth for amounts
            vat_lines = parse_vat_lines(row.get("vat_lines", ""))

            # Enforce grid codes for sales documents
            if document_type in ("sale_invoice", "credit_note_sale_reversal"):
                vat_lines = _enforce_sale_vat_grids(
                    vat_lines, keep_zero_rate_sale_grid=keep_zero_rate_sale_grid
                )

            vat_lines = _enforce_autoliquidation_rates(vat_lines)

            # Reject VAT lines missing grid codes or incompatible with doc type
            for idx, vl in enumerate(vat_lines):
                if not vl.vat_grid_code:
                    raise ValidationError(
                        f"Row {doc_number}: vat_lines[{idx}] missing vat_grid_code "
                        f"(format: rate:base:amount:grid)"
                    )
                compat_err = check_grid_document_type_compatibility(document_type, vl.vat_grid_code)
                if compat_err:
                    raise ValidationError(f"Row {doc_number}: vat_lines[{idx}]: {compat_err}")

            csv_vat = parse_decimal(row.get("TaxTotal_TaxAmount", "0"))
            if not vat_lines and csv_vat != Decimal("0"):
                warnings.append(
                    f"Row {doc_number}: non-zero VAT ({csv_vat}) "
                    f"but no vat_lines breakdown, skipped"
                )
                continue

            if not vat_lines:
                csv_incl = parse_decimal(row.get("PayableAmount", "0"))
                vat_lines = [DocumentVatLine(Decimal("0"), csv_incl, Decimal("0"), "82")]

            amount_excl_vat, vat_amount, amount_incl_vat = derive_headline_from_vat_lines(vat_lines)

            # Cross-check against CSV headline values
            csv_excl = parse_decimal(row.get("TaxExclusiveAmount", "0"))
            csv_incl_val = parse_decimal(row.get("PayableAmount", "0"))
            if csv_excl and abs(csv_excl - amount_excl_vat) > Decimal("0.01"):
                warnings.append(
                    f"Row {doc_number}: CSV TaxExclusiveAmount ({csv_excl}) differs from "
                    f"VAT lines sum ({amount_excl_vat}); using VAT lines"
                )
            if csv_incl_val and abs(csv_incl_val - amount_incl_vat) > Decimal("0.01"):
                warnings.append(
                    f"Row {doc_number}: CSV PayableAmount ({csv_incl_val}) differs from "
                    f"VAT lines sum ({amount_incl_vat}); using VAT lines"
                )

            currency = row.get("PayableAmount_currencyID", "EUR").strip() or "EUR"
            description = row.get("Description", "").strip() or row.get("Note", "").strip() or None
            source_file = row.get("Filename", "").strip()
            if not source_file:
                warnings.append(f"Row {doc_number}: missing Filename, skipped")
                continue
            raw_payment_id = row.get("PaymentID", "").strip() or None
            structured_comm = (
                parse_structured_comm(raw_payment_id) or raw_payment_id if raw_payment_id else None
            )
            supplier_country_code = row.get("Supplier_CountryCode", "").strip() or None
            raw_supplier_vat = row.get("Supplier_VAT", "").strip() or None
            supplier_vat = normalize_vat_number(raw_supplier_vat) if raw_supplier_vat else None

            # Compute composite hash
            composite_hash = compute_composite_hash(supplier, doc_number or "", document_date)

            # Check for composite hash collision (soft duplicate)
            dup_row = conn.execute(
                "SELECT id FROM documents WHERE composite_hash = ?",
                (composite_hash,),
            ).fetchone()
            if dup_row:
                warnings.append(
                    f"Possible duplicate: {supplier} / {doc_number} / {document_date} "
                    f"matches existing document {dup_row['id'][:12]}..."
                )

            # Resolve entity for this supplier (if alias exists)
            entity_row = conn.execute(
                "SELECT entity_id FROM entity_aliases WHERE alias = ? COLLATE NOCASE LIMIT 1",
                (supplier,),
            ).fetchone()
            resolved_entity_id = entity_row["entity_id"] if entity_row else None

            # Detect duplicate: same entity/supplier + date + amount, or same structured_comm
            duplicate_of = _find_duplicate_original(
                conn,
                supplier,
                document_date,
                str(amount_incl_vat),
                structured_comm,
                entity_id=resolved_entity_id,
                document_type=document_type,
                currency=currency,
                document_number=doc_number,
            )

            # Insert document with file_key linking to uploaded file.
            # A detected duplicate stays live but marked: duplicate_of
            # removes it from the matching pool (the heuristic is
            # number-blind, so voiding here could destroy a genuine
            # same-day same-amount second invoice).
            conn.execute(
                "INSERT INTO documents "
                "(id, composite_hash, document_type, supplier_or_customer, "
                "document_number, document_date, amount_excl_vat, vat_amount, "
                "amount_incl_vat, currency, description, source_file, "
                "structured_comm, supplier_country_code, supplier_vat, "
                "duplicate_of, file_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    file_hash,
                    composite_hash,
                    document_type,
                    supplier,
                    doc_number,
                    document_date,
                    str(amount_excl_vat),
                    str(vat_amount),
                    str(amount_incl_vat),
                    currency,
                    description,
                    source_file,
                    structured_comm,
                    supplier_country_code,
                    supplier_vat,
                    duplicate_of,
                    file_hash,
                ),
            )

            # Link document_files back to this document
            conn.execute(
                "UPDATE document_files SET document_id = ? WHERE id = ?",
                (file_hash, file_hash),
            )

            # Insert VAT lines
            for vl in vat_lines:
                conn.execute(
                    "INSERT INTO document_vat_lines "
                    "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        file_hash,
                        str(vl.vat_rate),
                        str(vl.base_amount),
                        str(vl.vat_amount),
                        vl.vat_grid_code,
                    ),
                )

            if duplicate_of:
                duplicates_marked += 1
            inserted += 1
            inserted_ids.append(file_hash)
            if raw_supplier_vat:
                raw_vat_numbers.append(raw_supplier_vat)

    conn.commit()

    if inserted > 0:
        dup_result = detect_duplicates(conn)
        duplicates_marked += dup_result.duplicates_marked
        from komptine.entities import learn_vat_number_country, link_documents_to_entities

        link_documents_to_entities(conn, inserted_ids)
        for raw in raw_vat_numbers:
            learn_vat_number_country(conn, raw)
        conn.commit()

    logger.info(
        "import_documents_csv done: inserted=%d skipped=%d duplicates=%d warnings=%d",
        inserted,
        skipped,
        duplicates_marked,
        len(warnings),
    )
    return DocumentImportResult(
        inserted=inserted,
        skipped=skipped,
        duplicates_marked=duplicates_marked,
        warnings=warnings,
    )


def _payment_links(conn: Connection, doc_id: str) -> tuple[int, int]:
    """Count what attaches *doc_id* to a payment: allocations and entry links.

    A document reaches the books through exactly two links — ``allocations``
    (via a bank transaction) and ``entry_document_links`` (directly on an OD
    entry).  Every writer that takes a document *out* of matching and VAT has to
    look at both, or a link of the un-checked kind keeps a suppressed document
    standing as a payment's pièce justificative.
    """
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM allocations WHERE document_id = ?) AS n_alloc, "
        "       (SELECT COUNT(*) FROM entry_document_links WHERE document_id = ?) AS n_edl",
        (doc_id, doc_id),
    ).fetchone()
    return row["n_alloc"], row["n_edl"]


def _describe_links(n_alloc: int, n_edl: int) -> str:
    """Render a link count for an error message ('2 allocation(s) and 1 entry link(s)')."""
    parts = []
    if n_alloc:
        parts.append(f"{n_alloc} allocation(s)")
    if n_edl:
        parts.append(f"{n_edl} entry link(s)")
    return " and ".join(parts)


def _refuse_while_booked_unpaid(conn: Connection, doc_id: str) -> None:
    """An invoice booked unpaid keeps its closing entry, settlements and write-down:
    it is neither voided nor marked as no invoice until those are undone."""
    from komptine.open_items import booked_unpaid_hold

    hold = booked_unpaid_hold(conn, doc_id)
    if hold:
        raise ValidationError(hold)


@holds("Changing what this document is", years=_years_reading_a_document)
def set_not_invoice_or_assimilated(
    conn: Connection,
    doc_id: str,
    *,
    value: bool,
    username: str,
    reason: str,
) -> bool:
    """Flag *doc_id* as not an invoice or assimilated document (or clear the flag).

    Sets ``documents.not_invoice_or_assimilated``, which excludes the document
    from matching and from every VAT computation (komptine filters on
    ``is_void = 0 AND not_invoice_or_assimilated = 0`` throughout).  It is the
    right home for paperwork that accompanies an invoice without being one:
    delivery notes, account statements, payment reminders, quotes (*offertes*)
    and Belgian construction progress claims (*vorderingsstaten*), which
    otherwise sit forever in the coverage page's doc-side gaps and pollute the
    matching pool with a second copy of every invoiced amount.

    Credit notes are NOT in scope — they keep the flag at 0 and stay in the VAT
    computation.

    The column drives matching and VAT, so the write is audited with a
    mandatory reason: a document silently dropped out of the VAT
    return with no recorded author or justification is indistinguishable from a
    booking mistake.

    A document that is still attached to a payment (an ``allocations`` row or an
    ``entry_document_links`` row) may only be excluded when it is **VAT-neutral**
    (`vat.document_is_vat_neutral`) — the same gate the closed-year attach uses.
    A tax demand or an avertissement-extrait de rôle is genuinely not an invoice
    yet is genuinely the pièce justificative for its payment, and excluding it
    moves no figure because it expands to nothing. Excluding a document that
    carries real VAT grids while it stays attached is the harmful case, and is
    refused: the payment would keep reading as documented while its VAT silently
    left the return.

    Args:
        conn: Database connection. The caller commits.
        doc_id: Document to flag.
        value: ``True`` to exclude the document, ``False`` to bring it back.
        username: Who made the call — required for the audit trail.
        reason: What the document actually is — required.

    Returns:
        ``True`` when the stored flag changed, ``False`` when it already had the
        requested value (no write, no audit entry).

    Raises:
        ValidationError: If the document is unknown, it is attached to a payment
            while carrying real VAT grids, it is booked unpaid on a trade account
            (``open_items.booked_unpaid_hold``), or username/reason are empty.
    """
    from komptine.audit import log_audit, require_audit_identity

    username, reason = require_audit_identity(
        "set_not_invoice_or_assimilated", username=username, reason=reason
    )

    row = conn.execute(
        "SELECT id, is_void, not_invoice_or_assimilated FROM documents WHERE id = ?", (doc_id,)
    ).fetchone()
    if row is None:
        raise ValidationError(f"Document {doc_id} not found")

    old_val = 1 if row["not_invoice_or_assimilated"] else 0
    new_val = 1 if value else 0
    if old_val == new_val:
        return False

    # Clearing the flag stays allowed whatever the links are, so a wrong
    # exclusion can always be undone.
    if new_val:
        _refuse_while_booked_unpaid(conn, doc_id)
        n_alloc, n_edl = _payment_links(conn, doc_id)
        if n_alloc or n_edl:
            from komptine.vat import document_is_vat_neutral

            if not document_is_vat_neutral(conn, doc_id):
                raise ValidationError(
                    f"Document {doc_id} has {_describe_links(n_alloc, n_edl)} and carries "
                    "VAT-return grids — excluding it would drop that VAT from the return "
                    "while the payment still reads as documented. Release the link first, "
                    "or re-grid the document to TAX/OTHER/WRITEOFF with vat 0 if it really "
                    "is not an invoice."
                )

    conn.execute(
        "UPDATE documents SET not_invoice_or_assimilated = ? WHERE id = ?",
        (new_val, doc_id),
    )
    log_audit(
        conn,
        username=username,
        action="update",
        entity_type="document",
        entity_id=doc_id,
        changes={
            "not_invoice_or_assimilated": {"old": old_val, "new": new_val},
            "reason": {"old": None, "new": reason},
        },
    )
    return True


#: An invoice number a spreadsheet turned into scientific notation. Excel does
#: this to any all-digit cell over 11 characters, and the true number cannot be
#: read back out of it — 2.02E+13 stands for anything from 20,150,000,000,000 to
#: 20,249,999,999,999.
_MANGLED_NUMBER_RE = re.compile(r"^\d(\.\d+)?E\+\d+$", re.IGNORECASE)


def looks_like_mangled_number(value: str | None) -> bool:
    """Whether *value* is a spreadsheet's scientific-notation wreck of a number."""
    return bool(_MANGLED_NUMBER_RE.fullmatch((value or "").strip()))


def _renders_as(candidate: str, mangled: str) -> bool:
    """Whether *candidate* formats back to exactly the *mangled* string.

    This is the whole safety of the repair: a candidate is accepted only if a
    spreadsheet would have produced precisely the stored wreck from it. It
    rejects a plausible-looking number of the wrong magnitude — a journal
    booking numbered 2021000000001 renders 2.02E+12, not the stored 2.02E+13,
    so it is not this document's number however well everything else matches.
    """
    digits = candidate.strip()
    if not digits.isdigit():
        return False
    try:
        rendered = f"{float(digits):.2E}"
    except (ValueError, OverflowError):
        return False
    return rendered.upper() == mangled.strip().upper()


def find_mangled_document_numbers(conn: Connection) -> list[dict]:
    """Documents whose ``document_number`` is scientific-notation wreckage.

    Each entry carries ``recovered`` — the true number, taken from the
    accountant's journal booking matched to this document and verified by
    :func:`_renders_as` — or ``None`` when nothing can prove what the number was.

    The damage arrives through CSV/XLSX import paths: a long all-digit invoice
    number opened in a spreadsheet before export comes back as ``2.02E+13``.
    It costs matching (komptine cannot recognise the invoice the accountant booked)
    and it costs the audit trail (the number on the paper is gone).
    """
    out: list[dict] = []
    for r in conn.execute(
        "SELECT id, document_number, supplier_or_customer, document_date, amount_incl_vat "
        "FROM documents WHERE is_void = 0 AND document_number LIKE '%E+%' "
        "ORDER BY document_date, id"
    ).fetchall():
        mangled = (r["document_number"] or "").strip()
        if not looks_like_mangled_number(mangled):
            continue
        recovered = None
        try:
            bookings = conn.execute(
                "SELECT document_number FROM accountant_journal_bookings "
                "WHERE matched_document_id = ?",
                (r["id"],),
            ).fetchall()
        except OperationalError:
            bookings = []  # archive absent: nothing to recover from
        for b in bookings:
            candidate = (b["document_number"] or "").strip()
            if _renders_as(candidate, mangled):
                recovered = candidate
                break
        out.append(
            {
                "id": r["id"],
                "mangled": mangled,
                "recovered": recovered,
                "supplier": r["supplier_or_customer"],
                "document_date": r["document_date"],
                "amount_incl_vat": r["amount_incl_vat"],
            }
        )
    return out


def repair_mangled_document_numbers(
    conn: Connection, *, dry_run: bool = True, username: str | None = None
) -> list[dict]:
    """Restore the invoice numbers a spreadsheet wrecked, where provable.

    Only rows whose recovered number renders back to the exact stored wreck are
    written; the rest are returned untouched with ``recovered = None`` so they
    stay visible (the audit check reports them). Every write is audit-logged.
    """
    from komptine.audit import log_audit, require_audit_identity

    found = find_mangled_document_numbers(conn)
    repairable = [f for f in found if f["recovered"]]
    if repairable and not dry_run:
        username, reason = require_audit_identity(
            "repair_mangled_document_numbers",
            username=username,
            reason="invoice number restored from the accountant's journal booking",
        )
        from komptine.utils import compute_composite_hash

        for f in repairable:
            conn.execute(
                "UPDATE documents SET document_number = ? WHERE id = ?",
                (f["recovered"], f["id"]),
            )
            # The number is part of the dedup identity: leaving the hash
            # computed from the wreck would let a clean re-import of the same
            # invoice slip past composite dedup.
            conn.execute(
                "UPDATE documents SET composite_hash = ? WHERE id = ?",
                (
                    compute_composite_hash(f["supplier"], f["recovered"], f["document_date"]),
                    f["id"],
                ),
            )
            log_audit(
                conn,
                username=username,
                action="update",
                entity_type="document",
                entity_id=f["id"],
                changes={
                    "document_number": {"old": f["mangled"], "new": f["recovered"]},
                    "reason": {"old": None, "new": reason},
                },
            )
        conn.commit()
    return found


@holds("Marking this document as a duplicate", years=_years_reading_two_documents)
def mark_duplicate(
    conn: Connection,
    doc_id: str,
    original_id: str,
    *,
    username: str,
    reason: str,
) -> bool:
    """Mark *doc_id* as a duplicate copy of *original_id*.

    :func:`detect_duplicates` only groups documents sharing an identical
    ``document_date``, so it structurally cannot catch the common case of the
    *same* pièce scanned twice whose date the parser read one day apart (the
    differing date also gives the copies different ``composite_hash`` values,
    so import-time dedup misses them too).  This is the manual escape hatch for
    that case.

    Following the import convention, a duplicate stays **live but marked** — it
    is never auto-voided, so a genuine second same-amount document remains
    recoverable.  Marked copies are excluded from the matching pool and from the
    coverage page's doc-side gaps.

    Args:
        conn: Database connection. The caller commits.
        doc_id: The copy to flag.
        original_id: The document to keep as the original.
        username: Who made the call — required for the audit trail.
        reason: Why the two are the same pièce — required.

    Returns:
        ``True`` when the mark was written, ``False`` when *doc_id* was already
        marked as a duplicate of *original_id* (no write, no audit entry).

    Raises:
        ValidationError: If either id is unknown, they are the same document,
            *doc_id* is attached to a payment (allocation or entry-document
            link — allocate the original instead), *original_id* is itself void
            or a marked duplicate, or username/reason are empty.
    """
    from komptine.audit import log_audit, require_audit_identity

    username, reason = require_audit_identity("mark_duplicate", username=username, reason=reason)
    if doc_id == original_id:
        raise ValidationError("a document cannot be a duplicate of itself")

    row = conn.execute(
        "SELECT id, is_void, duplicate_of FROM documents WHERE id = ?", (doc_id,)
    ).fetchone()
    if row is None:
        raise ValidationError(f"Document {doc_id} not found")
    if row["is_void"]:
        raise ValidationError(f"Document {doc_id} is voided")
    if row["duplicate_of"] == original_id:
        return False

    original = conn.execute(
        "SELECT id, is_void, duplicate_of FROM documents WHERE id = ?", (original_id,)
    ).fetchone()
    if original is None:
        raise ValidationError(f"Document {original_id} not found")
    if original["is_void"]:
        raise ValidationError(f"Original {original_id} is voided — it cannot be the survivor")
    if original["duplicate_of"]:
        raise ValidationError(
            f"Original {original_id} is itself marked as a duplicate of "
            f"{original['duplicate_of']} — point at the surviving original instead"
        )

    n_alloc, n_edl = _payment_links(conn, doc_id)
    if n_alloc or n_edl:
        raise ValidationError(
            f"Document {doc_id} has {_describe_links(n_alloc, n_edl)} — release them, or mark "
            "the other copy as the duplicate, so the surviving pièce carries the link"
        )

    conn.execute(
        "UPDATE documents SET duplicate_of = ? WHERE id = ?",
        (original_id, doc_id),
    )
    log_audit(
        conn,
        username=username,
        action="update",
        entity_type="document",
        entity_id=doc_id,
        changes={
            "duplicate_of": {"old": row["duplicate_of"], "new": original_id},
            "reason": {"old": None, "new": reason},
        },
    )
    return True


@holds("Clearing this document's duplicate mark", years=_years_reading_a_document)
def clear_duplicate_mark(
    conn: Connection,
    doc_id: str,
    *,
    username: str,
    reason: str,
) -> bool:
    """Clear *doc_id*'s ``duplicate_of`` mark — the undo :func:`mark_duplicate` lacked.

    Clearing is always allowed, mirroring ``set_not_invoice_or_assimilated``:
    a wrong mark must be undoable.  The cleared state holds across rescans only
    when the document carries a payment link (:func:`detect_duplicates` never
    marks a linked pièce) or is its group's earliest live copy; clearing an
    unlinked later copy just re-queues it for the next scan — point it at the
    right original with :func:`mark_duplicate` instead.

    Args:
        conn: Database connection. The caller commits.
        doc_id: The document whose mark to clear.
        username: Who made the call — required for the audit trail.
        reason: Why the mark is wrong — required.

    Returns:
        ``True`` when the mark was cleared, ``False`` when the document was not
        marked (no write, no audit entry).

    Raises:
        ValidationError: If the document is unknown or username/reason are
            empty.
    """
    from komptine.audit import log_audit, require_audit_identity

    username, reason = require_audit_identity(
        "clear_duplicate_mark", username=username, reason=reason
    )
    row = conn.execute("SELECT id, duplicate_of FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if row is None:
        raise ValidationError(f"Document {doc_id} not found")
    if row["duplicate_of"] is None:
        return False

    conn.execute("UPDATE documents SET duplicate_of = NULL WHERE id = ?", (doc_id,))
    log_audit(
        conn,
        username=username,
        action="update",
        entity_type="document",
        entity_id=doc_id,
        changes={
            "duplicate_of": {"old": row["duplicate_of"], "new": None},
            "reason": {"old": None, "new": reason},
        },
    )
    return True


def _manual_duplicate_marks(conn: Connection) -> dict[str, str | None]:
    """Last audited target per document. Clearing a mark revokes the decision."""
    targets: dict[str, str | None] = {}
    for row in conn.execute(
        "SELECT entity_id, changes FROM audit_log "
        "WHERE entity_type = 'document' AND action = 'update' "
        "AND changes LIKE '%\"duplicate_of\"%' ORDER BY id"
    ).fetchall():
        change = json.loads(row["changes"]).get("duplicate_of")
        if change:
            targets[row["entity_id"]] = change["new"]
    return targets


def _duplicate_view(r) -> dict:
    """What the duplicate rule reads of one document row."""
    doc_type = r["document_type"]
    return {
        "id": r["id"],
        "is_credit": doc_type.startswith("credit_note"),
        "is_sale": doc_type in _SALE_DOCUMENT_TYPES,
        "entity_id": r["entity_id"],
        "supplier_or_customer": r["supplier_or_customer"],
        "structured_comm": r["structured_comm"] or "",
        "document_date": r["document_date"],
        "amount_key": duplicate_amount_key(r["amount_incl_vat"], r["currency"]),
        "norm_num": normalize_document_number(r["document_number"], r["id"]),
    }


def _duplicate_keys_match(a: dict, b: dict) -> bool:
    """Same date and amount, and the same entity, supplier spelling or structured comm."""
    if a["document_date"] != b["document_date"] or a["amount_key"] != b["amount_key"]:
        return False
    if a["entity_id"] is not None and a["entity_id"] == b["entity_id"]:
        return True
    if a["supplier_or_customer"] == b["supplier_or_customer"]:
        return True
    return bool(a["structured_comm"] and a["structured_comm"] == b["structured_comm"])


_DUPLICATE_COLUMNS = (
    "id, document_type, entity_id, supplier_or_customer, structured_comm, document_date, "
    "amount_incl_vat, currency, document_number, duplicate_of, is_void"
)


def stale_duplicate_marks(conn: Connection, doc_ids) -> dict[str, str]:
    """The copies among ``doc_ids`` whose automatic mark the duplicate rule no longer holds.

    A mark is written by :func:`detect_duplicates` for a pair the rule matched then; a write
    since (the original redated, its amount or party corrected, voided, marked itself) can
    leave it pointing at a document that is no longer the same pièce. The scan clears such a
    mark when it runs again; until then the copy is out of every figure for nothing. Each
    stale copy comes with its original. An audited mark (:func:`mark_duplicate`) is a
    decision and is never stale here.
    """
    ids = sorted(set(doc_ids))
    if not ids:
        return {}
    rows: dict[str, object] = {}
    for start in range(0, len(ids), 400):
        batch = ids[start : start + 400]
        marks = ",".join("?" * len(batch))
        for r in conn.execute(
            f"SELECT {_DUPLICATE_COLUMNS} FROM documents WHERE id IN ({marks})"
            " AND duplicate_of IS NOT NULL",
            batch,
        ):
            rows[r["id"]] = r
    if not rows:
        return {}
    originals: dict[str, object] = {}
    wanted = sorted({r["duplicate_of"] for r in rows.values()})
    for start in range(0, len(wanted), 400):
        batch = wanted[start : start + 400]
        marks = ",".join("?" * len(batch))
        for r in conn.execute(
            f"SELECT {_DUPLICATE_COLUMNS} FROM documents WHERE id IN ({marks})", batch
        ):
            originals[r["id"]] = r
    manual = _manual_duplicate_marks(conn)
    stale: dict[str, str] = {}
    for doc_id, r in rows.items():
        if manual.get(doc_id) == r["duplicate_of"]:
            continue
        orig = originals.get(r["duplicate_of"])
        if orig is not None and not orig["is_void"] and orig["duplicate_of"] is None:
            copy, original = _duplicate_view(r), _duplicate_view(orig)
            if (
                copy["is_credit"] == original["is_credit"]
                and copy["is_sale"] == original["is_sale"]
                and _duplicate_keys_match(copy, original)
            ):
                continue
        stale[doc_id] = r["duplicate_of"]
    return stale


def detect_duplicates(conn: Connection) -> DuplicateDetectionResult:
    """Scan all documents and mark/clear duplicate flags.

    A document is a duplicate when another non-void document exists with the
    same entity+date+amount (preferred), same supplier+date+amount (fallback),
    or same non-null structured_comm **at the same date and amount**.  The
    earliest document (by rowid) usually survives. For the same numbered sale
    a linked document takes precedence, even if it arrived later.

    The structured comm never identifies a pièce on its own.  On a tax, syndic,
    telecom or insurance document it is a *permanent payer reference* — an OGM
    built from the enterprise number, a policy number, a customer number —
    reprinted unchanged on every statement that counterparty ever sends.  Left
    unqualified it welded whole correspondences into one chain: the SPF's VAT
    OGM, reprinted on every VAT account statement, tied distinct statements to
    one arbitrary "original", and since the matching pool skips
    ``duplicate_of``-marked copies, every pièce but one was invisible to the
    matching engine while every VAT payment warned against the surviving
    one.  Requiring date+amount keeps the strategy's real purpose —
    the same pièce parsed under two supplier spellings — and leaves genuine
    near-duplicates (same reference, dates a day apart) to the audited manual
    escape hatch :func:`mark_duplicate`.

    Every strategy is additionally qualified by **polarity**: a credit note is
    never a duplicate of the invoice it reverses.  A reversal carries the same
    counterparty, the same date and the same amount as its invoice by
    construction, so all three rules matched the pair and welded them — and
    since the matching pool skips ``duplicate_of``-marked copies, the credit
    note became invisible while the invoice stayed matchable — even a credit
    note whose refund the bank statement names in full (``CREDITNOTA <n>``).
    Polarity is the sign of the pièce, not a spelling of it, so it is the one
    attribute two copies of one document can never disagree on.

    A document that carries a payment link (an ``allocations`` row or an
    ``entry_document_links`` row) is **never marked**, whatever its rowid: the
    surviving pièce must be the one carrying the link — the same doctrine
    :func:`mark_duplicate` enforces by refusing to mark a linked copy.  Without
    this, the scan would re-mark linked canonicals that an audited curation had
    just cleared, because they were imported last: the mark pass reads nothing
    but rowid order, so the curation would be silently reverted and each pair
    would become a mutual duplicate cycle.

    Stale flags are cleared BEFORE marking, and staleness is judged on the pair
    — is the *named original* still a duplicate partner of this document? —
    rather than on "does this document belong to some group".  A document whose
    original stopped being a partner but that still has partners of its own
    would otherwise keep pointing at the wrong survivor forever, since the mark
    passes only ever touch rows where ``duplicate_of IS NULL``: clearing first
    lets the same pass re-point it at its group's real original.

    A document marked as not an invoice (``not_invoice_or_assimilated``: a quote, a
    delivery note) becomes no document's original here: it is out of every figure. A copy
    marked against it before it was excluded keeps its mark: it may be a second scan of the
    same quote, or the invoice the quote announced, and nothing here tells which. The VAT
    return reads such a copy as a mark to decide (``vat_filing``): excluded too, or cleared
    (:func:`clear_duplicate_mark`), after which this scan no longer marks it.

    Uses bulk SELECTs + batched UPDATEs (no N+1 round-trips over remote DB)
    and evaluates :func:`normalize_document_number` in Python so Unicode case
    and whitespace are normalized identically everywhere. Documents whose date
    falls in a locked period (closed year, BNB/BizTax-filed year, or filed VAT
    quarter/month) are never modified.
    """
    import time as _time

    t_start = _time.monotonic()
    is_locked = _locked_period_check(conn)

    rows = conn.execute(
        "SELECT rowid, id, document_type, entity_id, supplier_or_customer, "
        "structured_comm, document_date, amount_incl_vat, currency, document_number, duplicate_of, "
        "not_invoice_or_assimilated "
        "FROM documents WHERE is_void = 0 ORDER BY rowid"
    ).fetchall()
    if not rows:
        return DuplicateDetectionResult(duplicates_marked=0, duplicates_cleared=0)

    linked_ids = _linked_document_ids(conn)
    manual_marks = _manual_duplicate_marks(conn)

    by_id: dict[str, dict] = {}
    ordered_docs: list[dict] = []
    for r in rows:
        doc = {
            **_duplicate_view(r),
            "rowid": r["rowid"],
            "duplicate_of": r["duplicate_of"],
            "orig_duplicate_of": r["duplicate_of"],
            "locked": is_locked(r["document_date"]),
            "excluded": bool(r["not_invoice_or_assimilated"]),
        }
        by_id[doc["id"]] = doc
        ordered_docs.append(doc)

    _keys_match = _duplicate_keys_match

    # Clear pass: preserve locked-period documents and audited manual marks.
    # Otherwise keep a flag only when its named original is non-void, is itself
    # live (orig_duplicate_of is None), matches on key/side/polarity, and obeys
    # the own-sale sequential-number rule (art. 5 §1, 1° & art. 12 AR n° 1 CTVA).
    # Track distinct known numbers kept on each payment-linked unnumbered sale original
    # so two differently-numbered sales cannot both remain attached to one blank original.
    linked_unnumbered_kept_num: dict[str, str] = {}
    for doc in ordered_docs:
        dup_of = doc["duplicate_of"]
        if dup_of is None or doc["locked"]:
            continue
        if manual_marks.get(doc["id"]) == dup_of:
            continue
        orig = by_id.get(dup_of)
        keep = False
        if (
            orig is not None
            and orig["orig_duplicate_of"] is None
            and doc["is_credit"] == orig["is_credit"]
            and doc["is_sale"] == orig["is_sale"]
            and _keys_match(doc, orig)
        ):
            if not doc["is_sale"] or not doc["norm_num"]:
                keep = True
            elif orig["norm_num"]:
                keep = doc["norm_num"] == orig["norm_num"]
            elif orig["id"] in linked_ids:
                prev_num = linked_unnumbered_kept_num.get(orig["id"])
                if prev_num is None or prev_num == doc["norm_num"]:
                    linked_unnumbered_kept_num[orig["id"]] = doc["norm_num"]
                    keep = True
        if not keep:
            doc["duplicate_of"] = None

    # Track any known numbers already duplicated onto each payment-linked unnumbered original
    # (from locked or audited rows kept above) so the mark pass respects them too.
    existing_dup_nums: dict[str, set[str]] = {}
    for doc in ordered_docs:
        if doc["duplicate_of"] and doc["is_sale"] and doc["norm_num"]:
            existing_dup_nums.setdefault(doc["duplicate_of"], set()).add(doc["norm_num"])

    # Mark pass: Strategies 1 (entity), 2 (supplier), 3 (structured_comm) in order.
    # Never mark a locked-period document or a payment-linked document, and never
    # allow an already-flagged duplicate to serve as another document's original.
    def _assign(doc: dict, orig_id: str) -> None:
        doc["duplicate_of"] = orig_id
        if doc["is_sale"] and doc["norm_num"]:
            existing_dup_nums.setdefault(orig_id, set()).add(doc["norm_num"])

    def _mark_group(group: list[dict]) -> None:
        if len(group) < 2:
            return
        if not group[0]["is_sale"]:
            # Purchases: broad number-blind rule; earliest live rowid is canonical,
            # linked or locked rows survive untouched.
            orig_id = group[0]["id"]
            for doc in group[1:]:
                if (
                    doc["duplicate_of"] is None
                    and not doc["locked"]
                    and doc["id"] not in linked_ids
                ):
                    _assign(doc, orig_id)
            return

        # Own sales (art. 5 §1, 1° & art. 12 AR n° 1 CTVA):
        numbered_by_num: dict[str, list[dict]] = {}
        unnumbered: list[dict] = []
        for doc in group:
            if doc["duplicate_of"] is not None:
                continue
            if doc["norm_num"]:
                numbered_by_num.setdefault(doc["norm_num"], []).append(doc)
            else:
                unnumbered.append(doc)

        # 1. Deduplicate identical normalized numbers within each bucket.
        numbered_canonicals: list[dict] = []
        for docs_for_num in numbered_by_num.values():
            # A number corrected after payment can put the linked row last.
            # If several rows are linked, keep them live for review before filing.
            orig = next((d for d in docs_for_num if d["id"] in linked_ids), docs_for_num[0])
            numbered_canonicals.append(orig)
            for doc in docs_for_num:
                if doc is not orig and not doc["locked"] and doc["id"] not in linked_ids:
                    _assign(doc, orig["id"])

        if not unnumbered:
            return

        if numbered_canonicals:
            numbered_canonicals.sort(key=lambda d: d["rowid"])
            first_numbered = numbered_canonicals[0]
            linked_unnumbered: list[dict] = []
            for doc in unnumbered:
                if doc["id"] in linked_ids:
                    linked_unnumbered.append(doc)
                elif not doc["locked"]:
                    _assign(doc, first_numbered["id"])

            # If a payment-linked unnumbered original survived alongside exactly ONE
            # distinct live numbered invoice (and has no conflicting duplicate number),
            # mark the unlinked numbered copy as duplicate of that linked original so
            # output VAT never doubles while preserving the payment link. If 2+ distinct
            # numbers compete, leave them untouched for vat_filing to block ambiguously.
            if len(linked_unnumbered) == 1 and len(numbered_by_num) == 1:
                u = linked_unnumbered[0]
                only_num, docs_for_num = next(iter(numbered_by_num.items()))
                prev_nums = existing_dup_nums.get(u["id"], set())
                if not prev_nums or prev_nums == {only_num}:
                    for doc in docs_for_num:
                        if (
                            doc["duplicate_of"] is None
                            and not doc["locked"]
                            and doc["id"] not in linked_ids
                        ):
                            _assign(doc, u["id"])
        else:
            # Only unnumbered sales in this group: earliest rowid wins.
            orig = unnumbered[0]
            for doc in unnumbered[1:]:
                if not doc["locked"] and doc["id"] not in linked_ids:
                    _assign(doc, orig["id"])

    strategy_extractors: tuple[Callable[[dict], object | None], ...] = (
        lambda d: d["entity_id"],
        lambda d: d["supplier_or_customer"],
        lambda d: d["structured_comm"] or None,
    )
    for key_fn in strategy_extractors:
        groups: dict[tuple, list[dict]] = {}
        for doc in ordered_docs:
            # A document out of every figure is no invoice's original, nor a copy to mark.
            if doc["duplicate_of"] is not None or doc["excluded"]:
                continue
            k = key_fn(doc)
            if k is None:
                continue
            gkey = (
                k,
                doc["document_date"],
                doc["amount_key"],
                doc["is_credit"],
                doc["is_sale"],
            )
            groups.setdefault(gkey, []).append(doc)
        for group in groups.values():
            _mark_group(group)

    # A formerly live scan can itself become a copy when a better original
    # arrives. Repoint its automatic copies directly in this same pass, only
    # when each copy independently matches the new original.
    to_clear: list[str] = []
    to_mark: dict[str, list[str]] = {}
    for doc in ordered_docs:
        previous = doc["orig_duplicate_of"]
        target = doc["duplicate_of"]
        if doc["locked"] or (previous and manual_marks.get(doc["id"]) == previous):
            continue
        if target and by_id[target]["duplicate_of"]:
            orig = by_id[target]
            while orig["duplicate_of"]:
                orig = by_id[orig["duplicate_of"]]
            distinct_sales = (
                doc["is_sale"]
                and doc["norm_num"]
                and orig["norm_num"]
                and doc["norm_num"] != orig["norm_num"]
            )
            target = orig["id"] if _keys_match(doc, orig) and not distinct_sales else None
        if previous == target:
            continue
        if previous is not None:
            to_clear.append(doc["id"])
        if target is not None:
            to_mark.setdefault(target, []).append(doc["id"])

    cleared = 0
    for start in range(0, len(to_clear), 400):
        batch = to_clear[start : start + 400]
        marks = ",".join("?" * len(batch))
        cleared += conn.execute(
            f"UPDATE documents SET duplicate_of = NULL WHERE id IN ({marks})", batch
        ).rowcount

    marked = 0
    for orig_id, dup_ids in to_mark.items():
        for start in range(0, len(dup_ids), 400):
            batch = dup_ids[start : start + 400]
            marks = ",".join("?" * len(batch))
            marked += conn.execute(
                f"UPDATE documents SET duplicate_of = ? WHERE id IN ({marks})",
                [orig_id, *batch],
            ).rowcount

    conn.commit()
    logger.info(
        "detect_duplicates: %.1fs (marked=%d, cleared=%d)",
        _time.monotonic() - t_start,
        marked,
        cleared,
    )
    return DuplicateDetectionResult(duplicates_marked=marked, duplicates_cleared=cleared)


def get_document(conn: Connection, doc_id: str) -> Document | None:
    """Get a document by ID."""
    row = conn.execute(
        "SELECT id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, due_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, description, source_file, structured_comm, "
        "supplier_country_code, supplier_vat, is_void, not_invoice_or_assimilated, "
        "duplicate_of, file_key, payment_reference, document_date_extracted, entity_id, "
        "addressee_entity_id "
        "FROM documents WHERE id = ?",
        (doc_id,),
    ).fetchone()
    if row is None:
        return None
    return _row_to_document(row)


def get_document_vat_lines(conn: Connection, doc_id: str) -> list[DocumentVatLine]:
    """Get VAT lines for a document."""
    rows = conn.execute(
        "SELECT vat_rate, base_amount, vat_amount, vat_grid_code "
        "FROM document_vat_lines WHERE document_id = ? ORDER BY id",
        (doc_id,),
    ).fetchall()
    return [
        DocumentVatLine(
            vat_rate=Decimal(r["vat_rate"]),
            base_amount=Decimal(r["base_amount"]),
            vat_amount=Decimal(r["vat_amount"]),
            vat_grid_code=r["vat_grid_code"],
        )
        for r in rows
    ]


def list_documents(
    conn: Connection,
    doc_type: str | None = None,
    unmatched_only: bool = False,
    from_date: str | None = None,
    to_date: str | None = None,
    duplicates_only: bool = False,
    search: str | None = None,
) -> list[Document]:
    """List documents with optional filters and free-text search."""
    query = (
        "SELECT id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, due_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, description, source_file, structured_comm, "
        "supplier_country_code, supplier_vat, is_void, not_invoice_or_assimilated, "
        "duplicate_of, file_key, payment_reference, document_date_extracted, entity_id, "
        "addressee_entity_id "
        "FROM documents WHERE is_void = 0"
    )
    params: list = []

    if doc_type:
        query += " AND document_type = ?"
        params.append(doc_type)
    if from_date:
        query += " AND document_date >= ?"
        params.append(from_date)
    if to_date:
        query += " AND document_date <= ?"
        params.append(to_date)
    if unmatched_only:
        query += (
            " AND id NOT IN (SELECT document_id FROM allocations)"
            " AND id NOT IN (SELECT document_id FROM entry_document_links)"
        )
    if duplicates_only:
        query += " AND duplicate_of IS NOT NULL"
    if search:
        like = f"%{search}%"
        vat_normalized = re.sub(r"[^A-Z0-9]", "", search.upper())
        if len(vat_normalized) >= 2 and vat_normalized[:2].isalpha():
            vat_normalized = vat_normalized[2:]
        if vat_normalized.startswith("0") and len(vat_normalized) == 10:
            vat_normalized = vat_normalized[1:]
        vat_like = f"%{vat_normalized}%"
        query += (
            " AND ("
            "id LIKE ? OR composite_hash LIKE ? OR supplier_or_customer LIKE ? "
            "OR document_number LIKE ? OR description LIKE ? "
            "OR structured_comm LIKE ? OR payment_reference LIKE ? "
            "OR COALESCE(supplier_vat, '') LIKE ? "
            "OR entity_id IN ("
            "  SELECT entity_id FROM entity_vat_numbers WHERE vat_number LIKE ?"
            ")"
            ")"
        )
        params.extend([like] * 7 + [vat_like, vat_like])

    query += " ORDER BY document_date, id"
    rows = conn.execute(query, params).fetchall()
    return [_row_to_document(r) for r in rows]


def list_documents_pending_addressee(conn: Connection) -> list[Document]:
    """List documents awaiting an addressee assignment (the review queue).

    A NULL ``addressee_entity_id`` means "for whose account is this?" has not
    been decided yet. Voided and non-invoice/assimilated documents are excluded:
    they never need an addressee (the latter mirrors the standard matching/VAT
    filter ``is_void = 0 AND not_invoice_or_assimilated = 0``).
    """
    rows = conn.execute(
        "SELECT id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, due_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, description, source_file, structured_comm, "
        "supplier_country_code, supplier_vat, is_void, not_invoice_or_assimilated, "
        "duplicate_of, file_key, payment_reference, document_date_extracted, entity_id, "
        "addressee_entity_id "
        "FROM documents "
        "WHERE is_void = 0 AND not_invoice_or_assimilated = 0 "
        "AND addressee_entity_id IS NULL "
        "ORDER BY document_date, id"
    ).fetchall()
    return [_row_to_document(r) for r in rows]


def set_file_key(conn: Connection, doc_id: str, file_key: str) -> None:
    conn.execute("UPDATE documents SET file_key = ? WHERE id = ?", (file_key, doc_id))
    conn.commit()


@dataclass(frozen=True)
class DocumentFile:
    id: str
    filename: str
    content_type: str | None
    file_size: int
    document_id: str | None
    skip_parse: bool = False
    page_count: int | None = None
    notes: str | None = None
    parse_error: str | None = None
    created_at: str | None = None


def create_document_file(
    conn: Connection,
    file_id: str,
    filename: str,
    content_type: str | None,
    file_size: int,
    document_id: str | None = None,
    page_count: int | None = None,
    data: bytes | None = None,
    merged_from: list[str] | None = None,
) -> None:
    """Insert one document file.

    ``data``, when given, is the stored object. Its SHA-256 is recorded only
    when those bytes are exactly ``file_id`` and ``file_size``. A mismatch
    raises and leaves the table unchanged.

    ``merged_from`` is the MD5 of each scan part the file was merged from, in order
    (``komptine doc ingest --merge``): a later run knows the parts by their content.
    """
    digest = None
    if data is not None:
        from komptine.file_sha256 import content_sha256

        digest = content_sha256(data, file_id, file_size)
    conn.execute(
        "INSERT INTO document_files "
        "(id, filename, content_type, file_size, document_id, page_count, sha256, merged_from) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            file_id,
            filename,
            content_type,
            file_size,
            document_id,
            page_count,
            digest,
            json.dumps(merged_from) if merged_from is not None else None,
        ),
    )
    if document_id:
        conn.execute("UPDATE documents SET file_key = ? WHERE id = ?", (file_id, document_id))
    conn.commit()


def _row_to_document_file(row: dict) -> DocumentFile:
    """Convert a database row to a DocumentFile dataclass."""
    return DocumentFile(
        id=row["id"],
        filename=row["filename"],
        content_type=row["content_type"],
        file_size=row["file_size"],
        document_id=row["document_id"],
        skip_parse=bool(row["skip_parse"]),
        page_count=row["page_count"],
        notes=row["notes"],
        parse_error=row["parse_error"],
        created_at=row["created_at"],
    )


_DOCUMENT_FILE_COLS = (
    "id, filename, content_type, file_size, document_id, "
    "skip_parse, page_count, notes, parse_error, created_at"
)


def get_document_file(conn: Connection, file_id: str) -> DocumentFile | None:
    row = conn.execute(
        f"SELECT {_DOCUMENT_FILE_COLS} FROM document_files WHERE id = ?",
        (file_id,),
    ).fetchone()
    if row is None:
        return None
    return _row_to_document_file(row)


def list_document_files(conn: Connection, unlinked_only: bool = False) -> list[DocumentFile]:
    query = f"SELECT {_DOCUMENT_FILE_COLS} FROM document_files"
    if unlinked_only:
        query += " WHERE document_id IS NULL AND skip_parse = 0"
    query += " ORDER BY rowid DESC"
    rows = conn.execute(query).fetchall()
    return [_row_to_document_file(r) for r in rows]


def delete_document_file(
    conn: Connection, file_id: str, *, username: str, reason: str
) -> str | None:
    """Delete a stored file's record, audited; the caller removes the bytes afterwards.

    The file is the evidence of every document that points at it. A document
    dated in a closed or BNB-filed year keeps its file: that year's books were
    closed on it, so the deletion is refused. Otherwise the record goes, each
    such document loses its ``file_key``, and an audit row on the file and on
    each document records who deleted it and why.

    Commits. The caller deletes the bytes from storage only after this returns:
    a storage failure then leaves an orphan file, never a record whose file is
    gone.

    Returns the document the file was linked to, or None.

    Raises:
        ValidationError: If the file is unknown, ``username`` or ``reason`` is
            blank, or a document using the file is dated in a closed or
            BNB-filed year.
    """
    from komptine.audit import log_audit, require_audit_identity
    from komptine.year_close import date_lock

    username, reason = require_audit_identity(
        "delete_document_file", username=username, reason=reason
    )
    row = conn.execute(
        "SELECT document_id, filename FROM document_files WHERE id = ?", (file_id,)
    ).fetchone()
    if row is None:
        msg = f"File {file_id} not found"
        raise ValidationError(msg)
    document_id = row["document_id"]
    documents = conn.execute(
        "SELECT id, document_date, file_key FROM documents "
        "WHERE file_key = ? OR id = ? ORDER BY id",
        (file_id, document_id),
    ).fetchall()
    for doc in documents:
        if doc["file_key"] != file_id:
            continue  # its evidence is another file now: this one is a superseded scan
        date = doc["document_date"] or ""
        locked = date_lock(conn, date)
        if locked:
            year, lock = locked
            msg = (
                f"File {file_id} is the evidence of document {doc['id']}, dated {date} "
                f"in {lock} year {year}: it stays with that year's books."
            )
            raise ValidationError(msg)

    conn.execute("DELETE FROM document_files WHERE id = ?", (file_id,))
    snapshot = {"id": file_id, "filename": row["filename"], "document_id": document_id}
    log_audit(
        conn,
        username,
        "file_delete",
        "document_file",
        file_id,
        {"file": {"old": snapshot, "new": None}, "reason": reason},
    )
    for doc in documents:
        if doc["file_key"] != file_id:
            continue  # linked once, but its file is another one now: it keeps that
        conn.execute("UPDATE documents SET file_key = '' WHERE id = ?", (doc["id"],))
        log_audit(
            conn,
            username,
            "file_delete",
            "document",
            doc["id"],
            {"file_key": {"old": file_id, "new": ""}, "reason": reason},
        )
    conn.commit()
    return document_id


def count_pdf_pages(data: bytes) -> int | None:
    """Count pages in a PDF. Returns None for non-PDF content."""
    import io

    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        return len(reader.pages)
    except Exception:
        return None


def backfill_page_counts(conn: Connection) -> dict:
    """Fill in missing page_count: download PDFs from R2 for actual count, set 1 for images."""
    from komptine.storage import download_file, is_configured

    if not is_configured():
        msg = "File storage is not configured"
        raise ValueError(msg)

    IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".heic", ".tiff", ".webp"}  # noqa: N806

    all_missing = conn.execute(
        "SELECT id, filename, content_type FROM document_files WHERE page_count IS NULL"
    ).fetchall()

    pdf_rows = []
    image_count = 0
    for r in all_missing:
        ext = Path(r["filename"]).suffix.lower()
        ct = r["content_type"] or ""
        if ct.startswith("application/pdf") or ext == ".pdf":
            pdf_rows.append(r)
        elif ct.startswith("image/") or ext in IMAGE_EXTENSIONS:
            conn.execute(
                "UPDATE document_files SET page_count = 1 WHERE id = ?",
                (r["id"],),
            )
            image_count += 1

    if image_count:
        conn.commit()

    updated = image_count
    errors: list[dict] = []
    for r in pdf_rows:
        try:
            data, _, _ = download_file(r["id"])
            pages = count_pdf_pages(data)
            if pages is not None:
                conn.execute(
                    "UPDATE document_files SET page_count = ? WHERE id = ?",
                    (pages, r["id"]),
                )
                updated += 1
        except Exception as exc:
            errors.append({"file_id": r["id"], "filename": r["filename"], "error": str(exc)})

    if pdf_rows:
        conn.commit()

    return {
        "updated": updated,
        "images_set_to_1": image_count,
        "pdfs_counted": updated - image_count,
        "skipped": len(all_missing) - updated - len(errors),
        "errors": errors,
    }


def list_unparsed_files(conn: Connection, *, include_skipped: bool = False) -> list[dict]:
    """Return files with no linked document, with parse attempt count.

    Includes both never-attempted and previously-failed files. A file marked
    ``skip_parse`` is never to be read, so it is left out — ``komptine doctor`` counts what
    this returns as files still to read — unless ``include_skipped``: the review queues
    (``GET /files/unparsed``, the dashboard's unparsed page) show it, to unmark it.
    """
    skipped = "" if include_skipped else "AND df.skip_parse = 0 "
    rows = conn.execute(
        f"SELECT {_DOCUMENT_FILE_COLS}, "
        "(SELECT COUNT(*) FROM document_parse_attempts dpa "
        " WHERE dpa.file_hash = df.id) AS parse_attempt_count "
        "FROM document_files df "
        f"WHERE df.document_id IS NULL {skipped}"
        "ORDER BY df.file_size DESC"
    ).fetchall()
    results = []
    for r in rows:
        df = _row_to_document_file(r)
        results.append(
            {
                "id": df.id,
                "filename": df.filename,
                "content_type": df.content_type,
                "file_size": df.file_size,
                "document_id": df.document_id,
                "skip_parse": df.skip_parse,
                "page_count": df.page_count,
                "notes": df.notes,
                "parse_error": df.parse_error,
                "created_at": df.created_at,
                "parse_attempt_count": r["parse_attempt_count"],
            }
        )
    return results


def list_parsed_undocumented_files(conn: Connection) -> list[dict]:
    """Return files that have parse attempts but no linked document."""
    rows = conn.execute(
        f"SELECT {_DOCUMENT_FILE_COLS}, "
        "(SELECT parsed_at FROM document_parse_attempts dpa "
        " WHERE dpa.file_hash = df.id ORDER BY parsed_at DESC LIMIT 1) AS last_parsed_at, "
        "(SELECT supplier_or_customer FROM document_parse_attempts dpa "
        " WHERE dpa.file_hash = df.id ORDER BY parsed_at DESC LIMIT 1) AS parsed_supplier, "
        "(SELECT amount_incl_vat FROM document_parse_attempts dpa "
        " WHERE dpa.file_hash = df.id ORDER BY parsed_at DESC LIMIT 1) AS parsed_amount "
        "FROM document_files df "
        "WHERE df.document_id IS NULL "
        "AND df.skip_parse = 0 "
        "AND EXISTS ("
        "  SELECT 1 FROM document_parse_attempts dpa WHERE dpa.file_hash = df.id"
        ") "
        "ORDER BY last_parsed_at DESC"
    ).fetchall()
    results = []
    for r in rows:
        d = {
            "id": r["id"],
            "filename": r["filename"],
            "file_size": r["file_size"],
            "page_count": r["page_count"],
            "notes": r["notes"] or "",
            "created_at": r["created_at"],
            "last_parsed_at": r["last_parsed_at"],
            "parsed_supplier": r["parsed_supplier"],
            "parsed_amount": r["parsed_amount"],
        }
        results.append(d)
    return results


def set_skip_parse(conn: Connection, file_id: str, skip: bool) -> None:
    """Set or unset the skip_parse flag on a document file."""
    conn.execute(
        "UPDATE document_files SET skip_parse = ? WHERE id = ?",
        (1 if skip else 0, file_id),
    )
    conn.commit()


def set_file_notes(conn: Connection, file_id: str, notes: str | None) -> None:
    """Set free-text notes on a document file."""
    conn.execute(
        "UPDATE document_files SET notes = ? WHERE id = ?",
        (notes if notes else None, file_id),
    )
    conn.commit()


def set_parse_error(
    conn: Connection,
    file_id: str,
    error: str | None,
) -> None:
    """Record (or clear) the parse failure reason on a document file."""
    conn.execute(
        "UPDATE document_files SET parse_error = ? WHERE id = ?",
        (error, file_id),
    )
    conn.commit()


def auto_link_file_to_document(conn: Connection, doc_id: str) -> None:
    """Link an uploaded file to a document by matching file hash (id) to doc id."""
    file_row = conn.execute(
        "SELECT id FROM document_files WHERE id = ? AND document_id IS NULL",
        (doc_id,),
    ).fetchone()
    if file_row:
        conn.execute("UPDATE document_files SET document_id = ? WHERE id = ?", (doc_id, doc_id))
        conn.execute("UPDATE documents SET file_key = ? WHERE id = ?", (doc_id, doc_id))
        conn.commit()


@dataclass(frozen=True)
class LinkFilesResult:
    """Result of batch file-to-document linking."""

    linked: int
    already_linked: int
    no_match: int


def link_files(conn: Connection) -> LinkFilesResult:
    """Link unlinked files to documents by matching content hash.

    Since document_files.id and documents.id are both the MD5 content hash,
    equal hashes mean identical file content — the only reliable way to match.

    Only links non-void, non-duplicate documents that don't already have a file.
    """
    matches = conn.execute(
        "SELECT df.id AS file_id, d.id AS doc_id "
        "FROM document_files df "
        "JOIN documents d ON df.id = d.id "
        "WHERE df.document_id IS NULL "
        "AND d.file_key = '' AND d.is_void = 0 AND d.duplicate_of IS NULL"
    ).fetchall()

    linked = 0
    for row in matches:
        conn.execute(
            "UPDATE document_files SET document_id = ? WHERE id = ?",
            (row["doc_id"], row["file_id"]),
        )
        conn.execute(
            "UPDATE documents SET file_key = ? WHERE id = ?",
            (row["file_id"], row["doc_id"]),
        )
        linked += 1

    conn.commit()

    unlinked_remaining = conn.execute(
        "SELECT COUNT(*) AS n FROM document_files WHERE document_id IS NULL"
    ).fetchone()["n"]

    return LinkFilesResult(linked=linked, already_linked=0, no_match=unlinked_remaining)


def _years_reading_document(conn: Connection, doc_id: str, *args, **kwargs) -> frozenset[int]:
    """The years a document's figures are read by: its own, and those of every entry it sits on."""
    return years_read_through(conn, document_ids=[doc_id])


@holds("Voiding this document", years=_years_reading_document)
def void_document(conn: Connection, doc_id: str, *, reason: str, username: str) -> bool:
    """Void a document and cascade-clean allocations and journal entries.

    The void is always audit-logged (action ``void``, reason in ``changes``), so
    ``username`` is required (fail-loud), mirroring :func:`unvoid_document`.

    Unlike the flag setters, this commits: the cascade spans several tables and
    bulk callers void document-by-document inside a try/except, so each void has
    to stand on its own (see design/documents-and-files.md).

    An invoice booked unpaid at a closing date is refused until its write-down,
    settlements and closing entry are undone (``open_items.booked_unpaid_hold``):
    the cascade would leave each of them without its invoice. So is a document
    matched to a payment whose VAT a movement of a closed or BNB-filed year reads
    (``implied_vat.check_document_free``).
    """
    logger.info("void_document: doc=%s reason=%s by=%s", doc_id, reason, username)
    from komptine.audit import require_audit_identity
    from komptine.journal import delete_journal_entry

    username, reason = require_audit_identity("void_document", username=username, reason=reason)

    row = conn.execute(
        "SELECT id, is_void, document_date FROM documents WHERE id = ?", (doc_id,)
    ).fetchone()
    if row is None:
        msg = f"Document {doc_id} not found"
        raise ValidationError(msg)
    if row["is_void"]:
        msg = f"Document {doc_id} is already voided"
        raise ValidationError(msg)

    if row["document_date"]:
        from komptine.year_close import check_year_closed_for_date

        check_year_closed_for_date(conn, row["document_date"])
    _refuse_while_booked_unpaid(conn, doc_id)
    # The cascade unlinks its payments: a movement of a closed year that reads the VAT
    # of one of them (an implied-VAT link) would lose it.
    from komptine.implied_vat import check_document_free

    check_document_free(conn, doc_id, f"voiding document {doc_id}")

    conn.execute("UPDATE documents SET is_void = 1 WHERE id = ?", (doc_id,))

    _cascade_void_cleanup(conn, doc_id, reason, delete_journal_entry)

    from komptine.audit import log_audit

    log_audit(
        conn,
        username=username,
        action="void",
        entity_type="document",
        entity_id=doc_id,
        changes={
            "is_void": {"old": 0, "new": 1},
            "reason": {"old": None, "new": reason},
        },
    )
    conn.commit()
    return True


@holds("Restoring this document", years=_years_reading_document)
def unvoid_document(
    conn: Connection,
    doc_id: str,
    *,
    reason: str,
    username: str,
    allow_closed_year: bool = False,
) -> bool:
    """Restore a voided document (no cascade — allocations were already cleaned).

    Mirrors :func:`void_document`'s closed-year stance: a document dated in a
    closed year is refused unless ``allow_closed_year=True``, and that
    override additionally requires the document to be **VAT-neutral**
    (`vat.document_is_vat_neutral`) — reviving a document that expands to
    zero VAT/P&L cannot move the closed snapshot, so it is pure
    documentation. The action is audit-logged under ``unvoid``.

    ``reason`` is mandatory, like on :func:`void_document`:
    bringing a document back into matching and VAT moves the figures exactly as
    much as taking it out did, so it owes the same justification.
    """
    logger.info("unvoid_document: doc=%s reason=%s by=%s", doc_id, reason, username)
    from komptine.audit import require_audit_identity

    username, reason = require_audit_identity("unvoid_document", username=username, reason=reason)
    row = conn.execute(
        "SELECT id, is_void, document_date FROM documents WHERE id = ?", (doc_id,)
    ).fetchone()
    if row is None:
        raise ValidationError(f"Document {doc_id} not found")
    if not row["is_void"]:
        raise ValidationError(f"Document {doc_id} is not voided")

    if row["document_date"]:
        from komptine.year_close import check_year_closed_for_date

        if allow_closed_year:
            from komptine.vat import document_is_vat_neutral

            if not document_is_vat_neutral(conn, doc_id):
                raise ValidationError(
                    f"Document {doc_id} is not VAT-neutral: unvoiding it into a "
                    f"closed year would change the year's read-time figures. "
                    f"Re-grid it to OTHER/TAX/WRITEOFF with vat 0 first."
                )
        else:
            check_year_closed_for_date(conn, row["document_date"])

    conn.execute("UPDATE documents SET is_void = 0 WHERE id = ?", (doc_id,))
    from komptine.audit import log_audit

    log_audit(
        conn,
        username=username,
        action="unvoid",
        entity_type="document",
        entity_id=doc_id,
        changes={
            "is_void": {"old": 1, "new": 0},
            "reason": {"old": None, "new": reason},
        },
    )
    conn.commit()
    return True


def _cascade_void_cleanup(
    conn: Connection,
    doc_id: str,
    reason: str,
    delete_journal_entry_fn,
) -> None:
    """Remove allocations and journal entries tied to a voided document."""
    allocs = conn.execute(
        "SELECT id, bank_transaction_id, journal_entry_id FROM allocations WHERE document_id = ?",
        (doc_id,),
    ).fetchall()

    entry_ids = {a["journal_entry_id"] for a in allocs if a["journal_entry_id"]}
    for entry_id in entry_ids:
        delete_journal_entry_fn(conn, entry_id, reason)

    conn.execute("DELETE FROM allocations WHERE document_id = ?", (doc_id,))
    conn.execute("DELETE FROM entry_document_links WHERE document_id = ?", (doc_id,))

    # Rehabilitate duplicates: if other docs pointed to this one as their
    # canonical original, clear the duplicate_of flag so they become canonical.
    conn.execute(
        "UPDATE documents SET duplicate_of = NULL, is_void = 0 "
        "WHERE duplicate_of = ? AND is_void = 1",
        (doc_id,),
    )
    conn.execute(
        "UPDATE documents SET duplicate_of = NULL WHERE duplicate_of = ?",
        (doc_id,),
    )


@dataclass(frozen=True)
class DedupVoidResult:
    """Result of deduplicating documents by voiding newer duplicates.

    ``skipped`` lists the copies left alone because their year is closed or
    BNB-filed, or because they are booked unpaid on a trade account, each with
    its ``reason``.
    """

    voided: int
    details: list[dict]
    skipped: list[dict] = dataclass_field(default_factory=list)


def dedup_void(conn: Connection, *, dry_run: bool = False, username: str) -> DedupVoidResult:
    """Void duplicate documents, preserving the surviving original.

    Groups documents by (supplier_or_customer, document_date, amount_incl_vat)
    and polarity: a credit note is never voided as a copy of the invoice it
    reverses (the rule of :func:`detect_duplicates`). Within each
    group the earliest insertion is kept, preferring an unflagged original for
    own sales. A payment-linked sale is never voided. Other copies are voided
    except a copy dated in a locked period, booked
    unpaid at a closing date (``open_items.booked_unpaid_hold``) or matched to a
    payment whose VAT a movement of such a year reads
    (``implied_vat.document_refusal``), which is listed in ``skipped``
    (:func:`void_document` refuses it too).

    When *dry_run* is True, no changes are written — the result reports what
    would happen. Each void is audit-logged; ``username`` is
    required.
    """
    from komptine.audit import log_audit
    from komptine.implied_vat import document_refusal
    from komptine.journal import delete_journal_entry
    from komptine.open_items import booked_unpaid_hold
    from komptine.year_close import date_lock

    if not username:
        raise ValidationError("dedup_void requires a username for the audit trail")

    # Own sales carry sequential numbers (art. 5 §1, 1° & art. 12 AR n° 1 CTVA):
    # distinct numbers on own sales are separate documents, never voided together.
    # Grouped in Python with normalize_document_number so Unicode case, accents,
    # whitespace and file-hash placeholders behave identically to detect_duplicates.
    all_rows = conn.execute(
        "SELECT id, supplier_or_customer, document_date, amount_incl_vat, "
        "currency, document_type, document_number, duplicate_of "
        "FROM documents WHERE is_void = 0 ORDER BY rowid"
    ).fetchall()
    grouped: dict[tuple, list[Row]] = {}
    for row in all_rows:
        is_sale_row = row["document_type"] in _SALE_DOCUMENT_TYPES
        sale_num = (
            normalize_document_number(row["document_number"], row["id"]) if is_sale_row else ""
        )
        gkey = (
            row["supplier_or_customer"],
            row["document_date"],
            duplicate_amount_key(row["amount_incl_vat"], row["currency"]),
            row["document_type"].startswith("credit_note"),
            is_sale_row,
            sale_num,
        )
        grouped.setdefault(gkey, []).append(row)

    voided = 0
    details: list[dict] = []
    skipped: list[dict] = []
    linked_ids = _linked_document_ids(conn)
    is_locked = _locked_period_check(conn)
    for docs in grouped.values():
        if len(docs) < 2:
            continue
        if docs[0]["document_type"] in _SALE_DOCUMENT_TYPES:
            # Preserve the survivor selected by the scan, including a later paid copy.
            docs.sort(key=lambda d: d["duplicate_of"] is not None)
        for doc in docs[1:]:
            if is_locked(doc["document_date"]):
                locked = date_lock(conn, doc["document_date"])
                skipped.append(
                    {
                        "id": doc["id"],
                        "date": doc["document_date"],
                        "kept": docs[0]["id"],
                        "reason": (
                            f"year {locked[0]} is {locked[1]}" if locked else "filed VAT period"
                        ),
                    }
                )
                continue
            hold = booked_unpaid_hold(conn, doc["id"]) or document_refusal(
                conn, doc["id"], f"voiding document {doc['id']}"
            )
            if (
                not hold
                and doc["document_type"] in _SALE_DOCUMENT_TYPES
                and doc["id"] in linked_ids
            ):
                hold = "sale linked to a payment"
            if hold is not None:
                skipped.append(
                    {
                        "id": doc["id"],
                        "date": doc["document_date"],
                        "kept": docs[0]["id"],
                        "reason": hold,
                    }
                )
                continue
            if not dry_run:
                conn.execute(
                    "UPDATE documents SET is_void = 1, duplicate_of = ? WHERE id = ?",
                    (docs[0]["id"], doc["id"]),
                )
                _cascade_void_cleanup(conn, doc["id"], "dedup_void", delete_journal_entry)
                log_audit(
                    conn,
                    username=username,
                    action="void",
                    entity_type="document",
                    entity_id=doc["id"],
                    changes={
                        "is_void": {"old": 0, "new": 1},
                        "duplicate_of": {"old": None, "new": docs[0]["id"]},
                        "reason": {"old": None, "new": "dedup_void"},
                    },
                )
            details.append(
                {
                    "id": doc["id"],
                    "voided_date": doc["document_date"],
                    "kept": docs[0]["id"],
                    "kept_date": docs[0]["document_date"],
                    "supplier": doc["supplier_or_customer"],
                    "amount": doc["amount_incl_vat"],
                }
            )
            voided += 1

    if not dry_run:
        conn.commit()
    return DedupVoidResult(voided=voided, details=details, skipped=skipped)


@dataclass(frozen=True)
class DedupFileLinksResult:
    """Result of deduplicating file links across documents."""

    reassigned: int
    cleared: int


def dedup_file_links(conn: Connection) -> DedupFileLinksResult:
    """Fix file_key references shared by multiple documents.

    When multiple documents point to the same file_key, keep the link on the
    best candidate (non-duplicate original, non-void, earliest by rowid) and
    clear file_key from the rest.  Also updates document_files.document_id to
    match the winner.
    """
    groups = conn.execute(
        "SELECT file_key, COUNT(*) "
        "FROM documents WHERE file_key != '' "
        "GROUP BY file_key HAVING COUNT(*) > 1"
    ).fetchall()

    reassigned = 0
    cleared = 0

    for g in groups:
        fk = g["file_key"]
        docs = conn.execute(
            "SELECT id, duplicate_of, is_void FROM documents "
            "WHERE file_key = ? ORDER BY (duplicate_of IS NOT NULL), is_void, rowid",
            (fk,),
        ).fetchall()

        winner_id = docs[0]["id"]
        for doc in docs[1:]:
            conn.execute("UPDATE documents SET file_key = '' WHERE id = ?", (doc["id"],))
            cleared += 1

        # Ensure document_files.document_id points to the winner
        current = conn.execute(
            "SELECT document_id FROM document_files WHERE id = ?", (fk,)
        ).fetchone()
        if current and current["document_id"] != winner_id:
            conn.execute(
                "UPDATE document_files SET document_id = ? WHERE id = ?",
                (winner_id, fk),
            )
            conn.execute("UPDATE documents SET file_key = ? WHERE id = ?", (fk, winner_id))
            reassigned += 1

    conn.commit()
    return DedupFileLinksResult(reassigned=reassigned, cleared=cleared)


# ---------------------------------------------------------------------------
# LLM parse-and-create (shared by the API route and the pleo-pack CLI)
# ---------------------------------------------------------------------------

VALID_BELGIAN_VAT_RATES = frozenset(
    {
        Decimal("0"),
        Decimal("0.06"),
        Decimal("0.12"),
        Decimal("0.21"),
        Decimal("6"),
        Decimal("12"),
        Decimal("21"),
    }
)

VALID_GRID_CODES = frozenset(
    {
        "81",
        "82",
        "83",
        "86",
        "87",
        "88",  # purchase grids
        "00",
        "01",
        "02",
        "03",
        "44",
        "45",
        "46",
        "47",  # sale/special grids
        "TAX",
        "OTHER",
        "WRITEOFF",  # non-VAT (excluded from VAT return)
    }
)

#: How far a stated total may stray from its VAT lines' total (rounding per line).
STATED_TOTAL_TOLERANCE = Decimal("0.02")


def check_stated_document(
    conn: Connection,
    *,
    document_date: str | None,
    amount_incl_vat: str | None,
    vat_lines: list[dict],
) -> None:
    """The checks of a document whose fields someone states: ``POST /documents``, ``doc record``.

    * the date is an ISO date of a real day, ``YYYY-MM-DD``: komptine compares dates as
      text, so a date in any other form falls out of every VAT quarter and every year;
    * the total stated is the VAT lines' total within :data:`STATED_TOTAL_TOLERANCE`:
      the document is created at the lines' total, so a line left out would otherwise
      go in unseen;
    * the date's year is not closed.

    ``vat_lines`` are the lines as :func:`validate_vat_lines` (or
    ``docparse.validate_parsed``) left them. Raises ``ValidationError``, or
    ``YearClosedError`` for a closed year — the API answers both with a 400.
    """
    import datetime

    from komptine.year_close import check_year_closed_for_date

    if document_date is None:
        raise ValidationError("document_date is missing")
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", document_date):
            raise ValueError(document_date)
        datetime.date.fromisoformat(document_date)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"Invalid document_date format: {document_date}") from exc
    if amount_incl_vat is None:
        raise ValidationError("amount_incl_vat is missing")
    try:
        stated = Decimal(str(amount_incl_vat))
    except InvalidOperation as exc:
        raise ValidationError(
            f"Invalid decimal value for amount_incl_vat: {amount_incl_vat}"
        ) from exc
    if not stated.is_finite():
        raise ValidationError(f"Invalid decimal value for amount_incl_vat: {amount_incl_vat}")
    if not vat_lines:
        raise ValidationError("vat_lines: a document needs at least one VAT line")
    lines_total = sum(
        (Decimal(str(vl["base_amount"])) + Decimal(str(vl["vat_amount"])) for vl in vat_lines),
        Decimal("0"),
    )
    if abs(lines_total - stated) > STATED_TOTAL_TOLERANCE:
        raise ValidationError(
            f"VAT lines total ({lines_total}) does not match amount_incl_vat ({amount_incl_vat})"
        )
    check_year_closed_for_date(conn, document_date)


def validate_vat_lines(
    vat_lines_raw: list[dict],
    document_type: str | None = None,
    *,
    keep_zero_rate_sale_grid: bool = False,
) -> list[dict]:
    """Validate VAT lines and return parsed dicts with Decimal values.

    For sale document types, enforces the correct vat_grid_code per rate. A 0 % sale
    line is forced to 46, except with ``keep_zero_rate_sale_grid`` (a company whose
    returns komptine prepares, ``komptine.vat_filing``): it then keeps the grid it names —
    00, 44, 45, 46 or 47 — and must name one.
    Raises ``ValidationError`` on the first invalid line; the API layer
    converts that to a 400 response with the same message.
    """
    from decimal import InvalidOperation as _InvOp

    from komptine.vat import (
        AUTOLIQUIDATION_GRIDS,
        RATE_TO_OUTPUT_GRID,
    )
    from komptine.vat_filing import ZERO_RATE_SALE_GRIDS

    if not isinstance(vat_lines_raw, list) or not vat_lines_raw:
        raise ValidationError("vat_lines_json must be a non-empty JSON array")
    is_sale = document_type in ("sale_invoice", "credit_note_sale_reversal")
    parsed = []
    for i, vl in enumerate(vat_lines_raw):
        for field in ("vat_rate", "base_amount", "vat_amount"):
            if field not in vl:
                raise ValidationError(f"vat_lines[{i}]: missing required field '{field}'")
            try:
                Decimal(str(vl[field]))
            except (_InvOp, TypeError) as exc:
                raise ValidationError(
                    f"vat_lines[{i}].{field}: invalid decimal '{vl[field]}'"
                ) from exc
        rate = Decimal(str(vl["vat_rate"]))
        if rate not in VALID_BELGIAN_VAT_RATES:
            raise ValidationError(
                f"vat_lines[{i}].vat_rate: {rate} is not a valid Belgian VAT "
                f"rate (allowed: 0, 0.06, 0.12, 0.21, 6, 12, 21)"
            )
        # Normalise to fractional form for lookups
        norm_rate = rate / 100 if rate > 1 else rate
        pct = rate if rate > 1 else rate * 100
        base = Decimal(str(vl["base_amount"]))
        vat = Decimal(str(vl["vat_amount"]))
        if rate == Decimal("0") and vat != Decimal("0"):
            raise ValidationError(f"vat_lines[{i}]: vat_amount must be 0 when vat_rate is 0")
        if rate != Decimal("0") and abs(
            vat - (base * pct / 100).quantize(Decimal("0.01"))
        ) > Decimal("1"):
            raise ValidationError(
                f"vat_lines[{i}]: vat_amount {vat} does not match base_amount {base} × {pct}%"
            )
        if is_sale and vl.get("vat_grid_code") not in ("TAX", "OTHER", "WRITEOFF"):
            expected_grid = RATE_TO_OUTPUT_GRID.get(norm_rate)
            if keep_zero_rate_sale_grid and norm_rate == Decimal("0"):
                if vl.get("vat_grid_code") not in ZERO_RATE_SALE_GRIDS:
                    raise ValidationError(
                        f"vat_lines[{i}]: a 0 % sale names its grid: 44 (services to an EU"
                        f" business), 46 (goods to the EU), 47 (export or other exempt),"
                        f" 45 (co-contractor) or 00 (special regime)"
                    )
            elif expected_grid is not None:
                vl["vat_grid_code"] = expected_grid
        grid = vl.get("vat_grid_code")
        if not grid:
            raise ValidationError(
                f"vat_lines[{i}]: missing required field 'vat_grid_code' "
                f"(allowed: {', '.join(sorted(VALID_GRID_CODES))})"
            )
        if grid not in VALID_GRID_CODES:
            raise ValidationError(
                f"vat_lines[{i}].vat_grid_code: '{grid}' is not valid "
                f"(allowed: {', '.join(sorted(VALID_GRID_CODES))})"
            )
        if grid in AUTOLIQUIDATION_GRIDS:
            if rate != Decimal("0"):
                raise ValidationError(
                    f"vat_lines[{i}]: autoliquidation grid {grid} requires "
                    f"vat_rate=0 (got {rate}); Belgian VAT is derived at report time"
                )
            if vat != Decimal("0"):
                raise ValidationError(
                    f"vat_lines[{i}]: autoliquidation grid {grid} requires "
                    f"vat_amount=0 (got {vat}); Belgian VAT is derived at report time"
                )
        if document_type:
            compat_err = check_grid_document_type_compatibility(document_type, grid)
            if compat_err:
                raise ValidationError(f"vat_lines[{i}]: {compat_err}")
        parsed.append(vl)
    return parsed


class ParseAndCreateError(Exception):
    """A parse-and-create failure carrying an HTTP-compatible status code.

    Raised by ``parse_and_create_from_bytes`` so both callers surface the
    identical message: the API route converts it to ``HTTPException`` (same
    status + detail as before the refactor), the pleo-pack CLI reports it as
    a per-receipt skip.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def parse_and_create_from_bytes(
    conn_factory: Callable[[], Connection],
    file_id: str,
    *,
    company_name: str,
    company_vat: str | None,
    force: bool = False,
    cache: bool = True,
    data: bytes | None = None,
    import_batch: str | None = None,
    use_llm_fallback: bool = True,
    client=None,
) -> dict:
    """Parse an uploaded file via LLM and create a document from the result.

    Extracted from the API route ``POST /files/{file_id}/parse-and-create``
    so the pleo-pack CLI reuses the exact flow. The file must already be
    registered in ``document_files`` (and in R2). ``data`` may be supplied
    when the caller already holds the bytes (the CLI just read the receipt
    from disk); otherwise the file is downloaded from R2 like the route does.

    Runs the Claude parse, saves the parse attempt, validates VAT lines,
    resolves/creates the entity, and creates the document — all in one call.
    Files with 2+ prior failed parse attempts are rejected unless ``force``.

    ``conn_factory`` opens a fresh connection per phase (mirrors the route's
    per-request connections). Failures raise ``ParseAndCreateError`` with the
    HTTP status code the route returns.

    ``client`` sends every reading call (``docparse.parse_document``): ``komptine.ingest``
    passes one that checks its spending cap before each call — an incomplete answer read
    again included — and counts what each cost. A call it refuses raises
    ``docparse.CallRefusedError`` out of here before any answer; once an answer is in, a
    refused second reading leaves the document to be made from the first.
    ``use_llm_fallback=False`` keeps the entity match exact, with no further model call
    (see :func:`create_document_from_parsed`).
    """
    from komptine.docparse import (
        CallRefusedError,
        is_docparse_configured,
        parse_document,
        validate_upload,
    )
    from komptine.storage import download_file, is_configured

    if not is_docparse_configured():
        raise ParseAndCreateError(503, "Document parsing is not configured (ANTHROPIC_API_KEY).")
    if not is_configured():
        raise ParseAndCreateError(400, "File storage is not configured.")

    t_start = time.monotonic()

    conn = conn_factory()
    try:
        df = get_document_file(conn, file_id)
        if df is None:
            raise ParseAndCreateError(404, f"File {file_id} not found")
        if df.document_id:
            raise ParseAndCreateError(409, f"File already linked to document {df.document_id}")
        if df.skip_parse:
            raise ParseAndCreateError(400, "File is marked skip_parse — unset it first")
        prior_attempts = count_parse_attempts(conn, file_id)
        if prior_attempts >= 2 and not force:
            raise ParseAndCreateError(
                422,
                f"File has {prior_attempts} prior parse attempt(s) without "
                "producing a document. Use force=true to retry, or review "
                "manually on the dashboard.",
            )
    finally:
        conn.close()
    logger.info("parse-and-create [%s]: preflight %.1fs", file_id, time.monotonic() - t_start)

    db_filename = df.filename
    if data is None:
        t0 = time.monotonic()
        data, _r2_filename, _content_type = download_file(file_id)
        logger.info("parse-and-create [%s]: R2 download %.1fs", file_id, time.monotonic() - t0)

    try:
        media_type, _ext = validate_upload(data, db_filename)
    except Exception as exc:
        raise ParseAndCreateError(400, str(exc)) from exc

    # Check for existing non-void document with same file hash
    doc_id = file_id  # file hash = document id
    replacing_voided = False
    conn = conn_factory()
    try:
        existing = conn.execute(
            "SELECT id, is_void FROM documents WHERE id = ?", (doc_id,)
        ).fetchone()
        if existing and not existing["is_void"]:
            raise ParseAndCreateError(
                409,
                f"Document with this file already exists (id: {doc_id}).",
            )
        replacing_voided = bool(existing and existing["is_void"])
    finally:
        conn.close()

    # Run LLM parse (with retry on incomplete results)
    parsed = None
    parse_attempts = 0
    max_parse_attempts = 2

    for parse_attempt_num in range(1, max_parse_attempts + 1):
        try:
            answer = parse_document(
                data,
                media_type,
                filename=db_filename,
                company_name=company_name,
                company_vat=company_vat,
                use_cache=cache,
                client=client,
            )
        except CallRefusedError as exc:
            if parsed is None:
                raise
            logger.warning(
                "parse-and-create: second reading of %s not sent (%s) — creating from the first",
                file_id,
                exc,
            )
            break
        except Exception as exc:
            error_msg = f"LLM parsing failed: {exc}"
            logger.error(
                "parse-and-create: parse error for %s: %s",
                file_id,
                error_msg,
            )
            conn_err = conn_factory()
            try:
                set_parse_error(conn_err, file_id, error_msg)
            finally:
                conn_err.close()
            raise ParseAndCreateError(500, error_msg) from exc

        parsed = answer
        parse_attempts = parse_attempt_num
        supplier = parsed.get("supplier_or_customer")
        doc_number = parsed.get("document_number")
        doc_date = parsed.get("document_date")
        amount_incl = parsed.get("amount_incl_vat")

        if supplier and doc_date and amount_incl:
            break
        if parse_attempt_num < max_parse_attempts:
            logger.warning(
                "parse-and-create: attempt %d incomplete for %s "
                "(supplier=%s, number=%s, date=%s, amount=%s) — retrying",
                parse_attempt_num,
                file_id,
                supplier,
                doc_number,
                doc_date,
                amount_incl,
            )

    return create_document_from_parsed(
        conn_factory,
        file_id,
        parsed,
        db_filename,
        use_llm_fallback=use_llm_fallback,
        replacing_voided=replacing_voided,
        parse_attempts=parse_attempts,
        import_batch=import_batch,
    )


def detach_voided_predecessor(conn: Connection, doc_id: str) -> list[tuple]:
    """Delete a voided predecessor document and every row referencing it.

    Used when a document is re-created under the same id (same file hash)
    after its previous incarnation was voided.  Clears all foreign-key
    references so the ``DELETE FROM documents`` cannot fail — allocations,
    VAT lines, file/fixed-asset links, duplicate_of pointers, entry-document
    links and document notes.

    Returns the deleted notes as ``(username, comment, created_at)`` tuples;
    the caller must re-attach them with :func:`restore_document_notes` after
    re-inserting the document, so knowledge attached to the document (e.g.
    why it was voided) survives the replacement.

    Raises ``ValidationError`` if journal entry lines still reference the
    document — a voided document must never be referenced by a posted entry,
    so that state needs manual investigation, not silent unlinking — and if the
    closing entry of an invoice booked unpaid still links it (``origin`` =
    ``book_unpaid``): unlinked, the entry would keep its revenue or its charge, and
    the document created again would be booked unpaid a second time.
    """
    import sqlite3 as _sqlite3

    try:
        jel_count = conn.execute(
            "SELECT COUNT(*) AS n FROM journal_entry_lines WHERE document_id = ?",
            (doc_id,),
        ).fetchone()["n"]
    except _sqlite3.OperationalError:
        # The baseline schema has no journal_entry_lines.document_id; a database
        # carried over from an earlier layout may still have it.  Without
        # the column there is nothing that can reference the document.
        jel_count = 0
    if jel_count:
        raise ValidationError(
            f"Cannot replace voided document {doc_id}: {jel_count} journal "
            "entry line(s) still reference it — investigate before re-creating"
        )
    closing = [
        str(r["entry_id"])
        for r in conn.execute(
            "SELECT entry_id FROM entry_document_links "
            "WHERE document_id = ? AND origin = 'book_unpaid' ORDER BY entry_id",
            (doc_id,),
        ).fetchall()
    ]
    if closing:
        raise ValidationError(
            f"Cannot replace voided document {doc_id}: its closing entry "
            f"{', '.join(closing)} books it unpaid at a closing date. Delete that entry first "
            "(komptine journal delete <entry>): unlinked, it would keep its amount with no "
            "invoice, and the document would be booked unpaid a second time"
        )
    notes = [
        (r["username"], r["comment"], r["created_at"])
        for r in conn.execute(
            "SELECT username, comment, created_at FROM document_notes "
            "WHERE document_id = ? ORDER BY id",
            (doc_id,),
        ).fetchall()
    ]
    conn.execute("DELETE FROM document_notes WHERE document_id = ?", (doc_id,))
    conn.execute("DELETE FROM entry_document_links WHERE document_id = ?", (doc_id,))
    conn.execute("DELETE FROM allocations WHERE document_id = ?", (doc_id,))
    conn.execute("DELETE FROM document_vat_lines WHERE document_id = ?", (doc_id,))
    conn.execute(
        "UPDATE document_files SET document_id = NULL WHERE document_id = ?",
        (doc_id,),
    )
    conn.execute(
        "UPDATE fixed_assets SET document_id = NULL WHERE document_id = ?",
        (doc_id,),
    )
    conn.execute(
        "UPDATE documents SET duplicate_of = NULL WHERE duplicate_of = ?",
        (doc_id,),
    )
    conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
    return notes


def restore_document_notes(conn: Connection, doc_id: str, notes: list[tuple]) -> None:
    """Re-attach notes returned by :func:`detach_voided_predecessor`."""
    for username, comment, created_at in notes:
        conn.execute(
            "INSERT INTO document_notes (document_id, username, comment, created_at) "
            "VALUES (?, ?, ?, ?)",
            (doc_id, username, comment, created_at),
        )


def create_document_from_parsed(
    conn_factory: Callable[[], Connection],
    file_id: str,
    parsed: dict,
    db_filename: str,
    *,
    use_llm_fallback: bool = True,
    replacing_voided: bool = False,
    parse_attempts: int = 1,
    import_batch: str | None = None,
    addressee_entity_id: int | None = None,
) -> dict:
    """Create a komptine document from an ALREADY-parsed dict — no LLM parse call.

    The create half of :func:`parse_and_create_from_bytes`, extracted so a bulk
    import can reuse a docparse result without re-parsing. Validates fields + VAT
    lines, derives amounts, resolves the
    entity (exact VAT/alias match; LLM fuzzy-match over existing entities only
    when ``use_llm_fallback=True`` and ``KOMPTINE_ENTITY_LLM`` names a model — **a
    BILLABLE Anthropic call** when it names Anthropic), dedups, inserts the document
    + vat lines, links the file. The file must already be registered in
    ``document_files``. Raises :class:`ParseAndCreateError` on invalid fields.

    ``import_batch`` stamps ``documents.import_batch`` for provenance — a bulk
    import passes a tag such as ``"bulk-<date>"`` so it stays distinguishable from
    hand-added documents (filter/review/bulk-void by batch).
    ``None`` (the default, and the hand-driven ``parse-and-create`` API path)
    leaves it unset.

    ``addressee_entity_id`` is set only when whoever read the document decided it (the
    agent's ``doc record``): absent, the document waits on the pending-addressee queue.
    """
    doc_id = file_id
    t_start = time.monotonic()
    t0 = time.monotonic()
    conn_pa = conn_factory()
    try:
        save_parse_attempt(conn_pa, doc_id, parsed, source="parse")
    finally:
        conn_pa.close()
    logger.info("parse-and-create [%s]: save_parse_attempt %.1fs", file_id, time.monotonic() - t0)

    # Validate parsed fields
    doc_type = parsed.get("document_type", "purchase_invoice")
    supplier = parsed.get("supplier_or_customer")
    raw_doc_number = parsed.get("document_number")
    doc_number = raw_doc_number or doc_id
    doc_date = parsed.get("document_date")
    amount_incl = parsed.get("amount_incl_vat")
    vat_lines_raw = parsed.get("vat_lines", [])

    if not supplier or not doc_date or not amount_incl:
        missing = [
            name
            for name, val in [
                ("supplier", supplier),
                ("document_date", doc_date),
                ("amount_incl_vat", amount_incl),
            ]
            if not val
        ]
        error_msg = f"Missing field(s): {', '.join(missing)} (after {parse_attempts} attempt(s))"
        logger.warning(
            "parse-and-create: incomplete for %s — %s",
            file_id,
            error_msg,
        )
        conn_err = conn_factory()
        try:
            set_parse_error(conn_err, file_id, error_msg)
        finally:
            conn_err.close()
        raise ParseAndCreateError(
            422,
            f"LLM parse incomplete — {error_msg}. Review the parse attempt and create manually.",
        )

    from komptine.vat_filing import filing_mode

    conn_mode = conn_factory()
    try:
        keep_zero_rate_sale_grid = filing_mode(conn_mode) is not None
    finally:
        conn_mode.close()
    try:
        vat_lines = validate_vat_lines(
            vat_lines_raw,
            document_type=doc_type,
            keep_zero_rate_sale_grid=keep_zero_rate_sale_grid,
        )
    except ValidationError as exc:
        raise ParseAndCreateError(400, str(exc)) from exc

    # Derive amounts from VAT lines
    vat_amount = str(sum(Decimal(str(vl["vat_amount"])) for vl in vat_lines))
    amount_excl_vat = str(sum(Decimal(str(vl["base_amount"])) for vl in vat_lines))
    amount_incl = str(Decimal(amount_excl_vat) + Decimal(vat_amount))

    supplier_vat = normalize_vat_number(parsed.get("supplier_vat"))

    t0 = time.monotonic()
    conn = conn_factory()
    try:
        norm_structured_comm = (
            parse_structured_comm(parsed.get("structured_comm")) or parsed.get("structured_comm")
            if parsed.get("structured_comm")
            else None
        )

        # Resolve entity for this supplier
        entity_row = conn.execute(
            "SELECT entity_id FROM entity_aliases WHERE alias = ? COLLATE NOCASE LIMIT 1",
            (supplier,),
        ).fetchone()
        resolved_entity_id = entity_row["entity_id"] if entity_row else None

        composite_hash = compute_composite_hash(supplier, doc_number or "", doc_date)

        # The one duplicate predicate of every creation path: the same
        # date, amount and polarity, with the same entity, supplier spelling or
        # structured communication. A shared structured communication alone is a
        # payer reference, and a credit note is never its invoice's copy.
        duplicate_of = _find_duplicate_original(
            conn,
            supplier,
            doc_date,
            amount_incl,
            norm_structured_comm,
            entity_id=resolved_entity_id,
            document_type=doc_type,
            currency=parsed.get("currency", "EUR"),
            document_number=raw_doc_number,
            exclude_id=doc_id,
        )

        # Clean up voided predecessor if replacing
        predecessor_notes: list[tuple] = []
        if replacing_voided:
            try:
                predecessor_notes = detach_voided_predecessor(conn, doc_id)
            except ValidationError as exc:
                raise ParseAndCreateError(409, str(exc)) from exc

        logger.info("parse-and-create [%s]: dedup+conn %.1fs", file_id, time.monotonic() - t0)

        # Entity resolution
        from komptine.entities import (
            _ensure_alias,
            document_party_role,
            find_entity_by_alias,
            find_entity_by_vat,
            learn_vat_number_country,
            note_party_role,
            resolve_or_create_entity,
        )

        t_ent = time.monotonic()
        entity_created = False
        # A sale's party is a customer (SAF-T lists it under <Customers>), any other a supplier.
        role = document_party_role(doc_type)
        if supplier_vat:
            ent = find_entity_by_vat(conn, supplier_vat)
            if ent:
                entity = note_party_role(conn, ent, role)
                _ensure_alias(conn, entity.id, supplier)
            else:
                entity, entity_created = resolve_or_create_entity(
                    conn,
                    supplier,
                    vat_number=supplier_vat,
                    country_code=parsed.get("supplier_country_code"),
                    use_llm_fallback=use_llm_fallback,
                    role=role,
                )
        else:
            ent = find_entity_by_alias(conn, supplier)
            if ent:
                entity, entity_created = note_party_role(conn, ent, role), False
            else:
                entity, entity_created = resolve_or_create_entity(
                    conn,
                    supplier,
                    country_code=parsed.get("supplier_country_code"),
                    use_llm_fallback=use_llm_fallback,
                    role=role,
                )

        logger.info(
            "parse-and-create [%s]: entity resolution %.1fs (created=%s, entity=%s)",
            file_id,
            time.monotonic() - t_ent,
            entity_created,
            entity.name,
        )
        if supplier_vat:
            learn_vat_number_country(conn, parsed.get("supplier_vat"))

        validate_entity_id(conn, entity.id)
        validate_entity_id(conn, addressee_entity_id)

        t_insert = time.monotonic()
        # A document parsed late into a quarter of a locked year: the invoice-basis
        # return reads it for its date alone (``locked_years``).
        try:
            with hold(
                conn,
                "Recording this document",
                lambda: _years_reading_a_new_document(conn, doc_date),
            ) as conn:
                conn.execute(
                    "INSERT INTO documents "
                    "(id, composite_hash, document_type, supplier_or_customer, "
                    "document_number, document_date, due_date, amount_excl_vat, "
                    "vat_amount, amount_incl_vat, currency, description, "
                    "source_file, structured_comm, payment_reference, "
                    "supplier_country_code, supplier_vat, "
                    "entity_id, file_key, duplicate_of, import_batch, addressee_entity_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    "?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        doc_id,
                        composite_hash,
                        doc_type,
                        supplier,
                        doc_number,
                        doc_date,
                        parsed.get("due_date"),
                        amount_excl_vat,
                        vat_amount,
                        amount_incl,
                        parsed.get("currency", "EUR"),
                        parsed.get("description"),
                        db_filename,
                        norm_structured_comm,
                        parsed.get("payment_reference"),
                        parsed.get("supplier_country_code"),
                        supplier_vat,
                        entity.id,
                        file_id,
                        duplicate_of,
                        import_batch,
                        addressee_entity_id,
                    ),
                )

                for vl in vat_lines:
                    conn.execute(
                        "INSERT INTO document_vat_lines "
                        "(document_id, vat_rate, base_amount, "
                        "vat_amount, vat_grid_code) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            doc_id,
                            str(vl.get("vat_rate", "")),
                            str(vl.get("base_amount", "")),
                            str(vl.get("vat_amount", "")),
                            vl.get("vat_grid_code"),
                        ),
                    )

                restore_document_notes(conn, doc_id, predecessor_notes)

                # Link file to document and clear any prior parse error
                conn.execute(
                    "UPDATE document_files SET document_id = ?, parse_error = NULL WHERE id = ?",
                    (doc_id, file_id),
                )
        except ValidationError as exc:
            raise ParseAndCreateError(400, str(exc)) from exc
        conn.commit()
        logger.info(
            "parse-and-create [%s]: insert+commit %.1fs", file_id, time.monotonic() - t_insert
        )

        t_link = time.monotonic()
        auto_link_file_to_document(conn, doc_id)
        logger.info("parse-and-create [%s]: auto_link %.1fs", file_id, time.monotonic() - t_link)

        logger.info("parse-and-create [%s]: total %.1fs", file_id, time.monotonic() - t_start)
        return {
            "document_id": doc_id,
            "entity_id": entity.id,
            "entity_name": entity.name,
            "entity_created": entity_created,
            "replacing_voided": replacing_voided,
            "duplicate_of": duplicate_of,
            "parsed": parsed,
        }
    finally:
        conn.close()
