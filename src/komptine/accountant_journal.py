"""Accountants' purchase-journal parser + VAT-deduction reconciliation.

When an accountant files the company's VAT returns from their own
bookkeeping, their PDF purchase journals ("Journal d'Achats")
are the ground truth for **which invoices' input VAT was actually deducted**
(grid 59) — komptine derives VAT at read time and assumes an account-level
deductibility cap, so it cannot know, on its own, what the accountant claimed.

This module parses those PDFs, matches each booking to a komptine document, and
archives the parse — booking, amounts, period, matched document — into
`accountant_journal_bookings`.  It writes nothing else: whether an invoice's
input VAT was deducted is *derived* from that archive at read time
(`vat.vat_timebar_states`), which is how komptine distinguishes deducted input VAT
from input VAT still recoverable within the deduction window (art. 4 AR n°3 —
3rd calendar year following chargeability).  No deduction flag is stored on
`documents`: a stored copy would go stale whenever matching improved and could
contradict the journal it comes from.
Parsing is deterministic and LLM-free.

Journal structure (per booking, from ``pdftotext -layout``)::

    <booking-no>                                            <invoice-number>
                    <dd-mm-yyyy> [CN]
        440000 <code> - <supplier>                   <total>
        <expense-account> <base> ...  <btw-code> <base> <desc>
        411000 Aftrekbare BTW op aankopen  <vat> <btw-code> <vat> <desc>

The booking-header line (booking number + far-right invoice number) is the line
immediately *before* the date line; a leading ``*`` marks "processed" and is not
always present, so the parser anchors on the date line, not the ``*``.  A booking is
"deducted" iff it carries a ``411000 Aftrekbare BTW op aankopen`` line.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from komptine.db import Connection

# A monetary token: 1.234,56 or -1.234,56 (Belgian formatting).
_NUM = re.compile(r"-?\d{1,3}(?:\.\d{3})*,\d{2}")
# A booking date line: indented dd-mm-yyyy, optionally flagged CN (credit note).
_DATE_ONLY = re.compile(r"^\s*(\d{2})-(\d{2})-(\d{4})\s*(CN)?\s*$")
# A section header naming the return period, e.g.
# "Periode: 3 / 2023 (01-03-2023 - 31-03-2023)". The parenthetical date range is
# the *calendar* period the following bookings were declared in — the reliable
# source, because the leading index is exercise-relative (a first exercise longer
# than a year numbers its opening month of year N as "1 / N+1") and the filename may
# be an export date. The start date's calendar year + quarter is taken, falling back to the
# index + the passed year when no parenthetical is present.
_PERIODE = re.compile(r"Periode:\s*(\d{1,2})\s*/\s*(\d{4})(?:\s*\(\s*\d{2}-(\d{2})-(\d{4}))?")
# A booking-header line: optional '*', a booking number, then the invoice number.
_HEADER = re.compile(r"^\s*\*?\s*(\d+)\s*(.*?)\s*$")
_DEDUCTIBLE_LABEL = "Aftrekbare BTW"
_DEDUCTIBLE_ACCOUNT = "411000"
_NONDEDUCT_ACCOUNT = "640100"
_REVERSE_CHARGE_ACCOUNT = "451000"
_SUPPLIER_ACCOUNT = "440000"


def _to_decimal(token: str) -> Decimal:
    """Parse a Belgian-formatted monetary token (``1.234,56``) to Decimal."""
    return Decimal(token.replace(".", "").replace(",", "."))


def _normalize_ref(value: str | None) -> str:
    """Normalise an invoice number for matching (drop spaces/punctuation, lower)."""
    return re.sub(r"[^0-9a-z]", "", (value or "").lower())


@dataclass(frozen=True)
class JournalBooking:
    """One purchase-journal booking, with its VAT-deduction treatment."""

    year: int
    booking_no: str | None
    document_number: str
    date: str | None  # ISO yyyy-mm-dd (the invoice/entry date, not the return period)
    is_credit_note: bool
    supplier: str | None
    total: Decimal | None  # 440000 amount (magnitude; incl. VAT for normal buys)
    deducted_vat: Decimal  # signed sum of 411 lines (credit notes are negative)
    nondeductible_vat: Decimal  # signed sum of 640 lines
    has_reverse_charge: bool
    quarter: int | None = None  # return-period quarter from the "Periode" header

    @property
    def deducted(self) -> bool:
        """Whether the accountant booked deductible input VAT (a 411 line)."""
        return self.deducted_vat != Decimal("0")

    @property
    def period(self) -> str | None:
        """The return period this deduction was declared in, e.g. '2023-Q1'."""
        return f"{self.year}-Q{self.quarter}" if self.quarter else None


def _parse_supplier(rest: str) -> tuple[str | None, Decimal | None]:
    """From the text after ``440000``, return (supplier_name, amount)."""
    amounts = _NUM.findall(rest)
    amount = _to_decimal(amounts[0]) if amounts else None
    name = re.sub(r"\s{2,}.*$", "", rest).strip()  # drop the amount columns
    name = re.sub(r"^\d+\s*-\s*", "", name).strip()  # drop leading "code - "
    if not name or _NUM.match(name):
        name = None
    return name, amount


def parse_purchase_journal(
    pdf_path: str | Path, *, year: int | None = None
) -> list[JournalBooking]:
    """Parse an accountant's purchase-journal PDF into structured bookings.

    ``year`` defaults to the first 20xx found in the filename.  Requires the
    ``pdftotext`` binary (poppler-utils) on PATH.
    """
    path = Path(pdf_path)
    if not path.is_file():
        msg = f"Purchase journal not found: {path}"
        raise FileNotFoundError(msg)

    if year is None:
        m = re.search(r"20\d\d", path.name)
        if not m:
            msg = f"Cannot infer year from filename: {path.name!r} (pass year=)"
            raise ValueError(msg)
        year = int(m.group())

    result = subprocess.run(  # noqa: S603 - fixed argv, trusted local PDF
        ["pdftotext", "-layout", str(path), "-"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    return parse_journal_text(result.stdout, year)


_PURCHASE_JOURNAL_MARKER = "Dagboek: 600 - Aankopen"

#: The provenance tag the import writes and the reclamation page reads, unless the company
#: records its own (:func:`archive_source`).
DEFAULT_SOURCE = "accountant_journal"


def archive_source(conn: Connection) -> str:
    """The tag of the company's journal archive: its ``journal_source`` setting, else the default.

    A company whose archive carries another tag records it (``komptine company set
    --journal-source``), and the import and the reclamation page then use it. Nothing is
    rewritten and nothing is guessed: a tag passed with ``--source`` stays what it is.
    """
    row = conn.execute("SELECT value FROM company_info WHERE key = 'journal_source'").fetchone()
    return row["value"] if row is not None else DEFAULT_SOURCE


def find_purchase_journals(directory: str | Path) -> list[str]:
    """Locate purchase-journal PDFs in a directory tree.

    A file qualifies if its name mentions a purchase journal (achat/aankopen) or
    its first page carries the purchase dagboek marker (``Dagboek: 600 -
    Aankopen``). This picks up per-dagboek exports (e.g. ``RepJournalHistory``
    PDFs named by export date) by content and skips the other journals
    (sales/bank/OD) that share the same layout.
    """
    import glob
    import os

    found: list[str] = []
    candidates = sorted(
        set(
            glob.glob(os.path.join(str(directory), "**", "*.PDF"), recursive=True)
            + glob.glob(os.path.join(str(directory), "**", "*.pdf"), recursive=True)
        )
    )
    for path in candidates:
        name = os.path.basename(path).lower()
        if "achat" in name or "aankop" in name:
            found.append(path)
            continue
        head = subprocess.run(  # noqa: S603 - fixed argv, trusted local PDF
            ["pdftotext", "-layout", "-l", "1", path, "-"],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        if _PURCHASE_JOURNAL_MARKER in head:
            found.append(path)
    return found


def parse_journal_text(text: str, year: int) -> list[JournalBooking]:
    """Parse ``pdftotext -layout`` output of a purchase journal into bookings.

    Split out from :func:`parse_purchase_journal` so the parsing logic is
    testable without a PDF fixture or the ``pdftotext`` binary.
    """
    lines = text.splitlines()
    date_indexes = [i for i, ln in enumerate(lines) if _DATE_ONLY.match(ln)]

    # Map each line to the (return-year, quarter) in force (last "Periode" header
    # seen at or above it), so every booking inherits its declared VAT period —
    # taken from the header's parenthetical start date (calendar), else the index.
    periode_at: list[tuple[int, int] | None] = [None] * len(lines)
    current: tuple[int, int] | None = None
    for i, ln in enumerate(lines):
        pm = _PERIODE.search(ln)
        if pm:
            if pm.group(3) and pm.group(4):  # parenthetical: start month + year
                p_month, p_year = int(pm.group(3)), int(pm.group(4))
            else:
                p_month, p_year = int(pm.group(1)), year
            current = (p_year, (p_month - 1) // 3 + 1)
        periode_at[i] = current

    bookings: list[JournalBooking] = []
    for k, di in enumerate(date_indexes):
        dm = _DATE_ONLY.match(lines[di])
        assert dm is not None
        dd, mm, yyyy, cn = dm.group(1), dm.group(2), dm.group(3), dm.group(4)
        date_iso = f"{yyyy}-{mm}-{dd}"
        booking_period = periode_at[di]
        booking_year = booking_period[0] if booking_period else year
        quarter = booking_period[1] if booking_period else None

        # Header = previous non-empty line (booking number + invoice number).
        j = di - 1
        while j >= 0 and not lines[j].strip():
            j -= 1
        hm = _HEADER.match(lines[j]) if j >= 0 else None
        booking_no = hm.group(1) if hm else None
        document_number = (hm.group(2).strip() if hm else "") or ""

        # Body = account lines from the date line up to (but excluding) the next
        # booking's header — the non-empty line just before the next date line.
        # The last booking has no following header, so it runs through EOF (else
        # its final content line would be dropped as a phantom header).
        if k + 1 < len(date_indexes):
            e = date_indexes[k + 1] - 1
            while e > di and not lines[e].strip():
                e -= 1
            body = lines[di + 1 : e]
        else:
            body = lines[di + 1 :]

        deducted_vat = Decimal("0")
        nondeductible_vat = Decimal("0")
        has_reverse_charge = False
        supplier: str | None = None
        total: Decimal | None = None
        wrapped_name: str | None = None

        for bl in body:
            if _DEDUCTIBLE_ACCOUNT in bl and _DEDUCTIBLE_LABEL in bl:
                nums = _NUM.findall(bl)
                if nums:  # Btw-bedrag (signed) is the last number on the line
                    deducted_vat += _to_decimal(nums[-1])
            elif _NONDEDUCT_ACCOUNT in bl:
                nums = _NUM.findall(bl)
                if nums:
                    nondeductible_vat += _to_decimal(nums[-1])
            elif _REVERSE_CHARGE_ACCOUNT in bl:
                has_reverse_charge = True

            sm = re.search(rf"{_SUPPLIER_ACCOUNT}\s+(.*)$", bl)
            if sm:
                name, amount = _parse_supplier(sm.group(1))
                supplier = name or wrapped_name
                if amount is not None:
                    total = amount
            else:
                # A wrapped supplier name (2022 layout puts "code - NAME" on the
                # line above the 440000 amount line).
                wn = re.match(r"^\s*\d+\s*-\s*(.+?)\s*$", bl)
                if wn and not _NUM.search(bl):
                    wrapped_name = wn.group(1).strip()

        bookings.append(
            JournalBooking(
                year=booking_year,
                booking_no=booking_no,
                document_number=document_number,
                date=date_iso,
                is_credit_note=bool(cn),
                supplier=supplier,
                total=total,
                deducted_vat=deducted_vat,
                nondeductible_vat=nondeductible_vat,
                has_reverse_charge=has_reverse_charge,
                quarter=quarter,
            )
        )

    return _merge_page_split_bookings(bookings)


def _merge_page_split_bookings(bookings: list[JournalBooking]) -> list[JournalBooking]:
    """Re-join a booking the PDF split across a page break.

    The journal repeats the booking number and date at the top of the next page
    and continues its account lines there, so the parser — which anchors on the
    date line — sees two half-bookings: one with the ``440000`` supplier line
    (supplier + total, no VAT) and one with the ``411000`` deduction (VAT, no
    supplier). Neither half can be matched to a document: the half carrying the
    deduction has no name, no number and no amount, and it is the half that
    raises the missing-invoice alarm.

    Fragments are merged on ``(year, booking_no)``: VAT amounts add up (a real
    booking can carry several 411 lines anyway), the first non-empty
    supplier/number/total wins, and the reverse-charge flag is OR-ed. Bookings
    with no number are left alone — there is nothing to key them on.
    """
    merged: dict[tuple[int, str], JournalBooking] = {}
    out: list[JournalBooking] = []
    for b in bookings:
        if not b.booking_no:
            out.append(b)
            continue
        key = (b.year, b.booking_no)
        first = merged.get(key)
        if first is None:
            merged[key] = b
            out.append(b)
            continue
        joined = JournalBooking(
            year=first.year,
            booking_no=first.booking_no,
            document_number=first.document_number or b.document_number,
            date=first.date or b.date,
            is_credit_note=first.is_credit_note or b.is_credit_note,
            supplier=first.supplier or b.supplier,
            total=first.total if first.total is not None else b.total,
            deducted_vat=first.deducted_vat + b.deducted_vat,
            nondeductible_vat=first.nondeductible_vat + b.nondeductible_vat,
            has_reverse_charge=first.has_reverse_charge or b.has_reverse_charge,
            quarter=first.quarter or b.quarter,
        )
        merged[key] = joined
        out[out.index(first)] = joined
    return out


@dataclass
class DeductionMatch:
    """A booking paired with the komptine document(s) it resolved to (or none).

    ``document_ids`` holds more than one id only when the invoice number resolves
    to several near-identical komptine documents (duplicate imports of the same
    pièce) — all of them get the same flag.
    """

    booking: JournalBooking
    document_ids: list[str]
    method: str  # document_number | supplier_amount_date | ambiguous | unmatched


@dataclass
class JournalImportReport:
    """Outcome of an import run (dry-run or applied)."""

    matches: list[DeductionMatch] = field(default_factory=list)
    applied: bool = False

    @property
    def matched(self) -> list[DeductionMatch]:
        return [m for m in self.matches if m.document_ids]

    @property
    def unmatched(self) -> list[DeductionMatch]:
        return [m for m in self.matches if not m.document_ids]

    def counts(self) -> dict[str, int]:
        by_method: dict[str, int] = {}
        for m in self.matches:
            by_method[m.method] = by_method.get(m.method, 0) + 1
        return by_method


def _load_document_index(conn: Connection) -> tuple[dict, list]:
    """Return (by-normalized-number index, all-rows) for non-void documents.

    Every live row stays in the pools — parses of one pièce read different
    fields off it, and the accountant's journal may quote the number or the
    date only a copy carries — but each row learns its
    ``canonical_id``: the head of its ``duplicate_of`` chain, the same
    canonicalisation the read-time deduction resolver applies.  The matcher's
    exactly-one rules then count *pièces* (via :func:`_unique_pieces`), not
    rows, so a pièce scanned several times does not defeat them (each copy would
    otherwise resolve to its own cluster and come back "ambiguous").

    ``allocated`` rides along cluster-wide: when one invoice number resolves to
    several komptine pièces, the one tied to a bank transaction or a journal entry
    is the one the accountant's booking is about — and a pièce is tied to the
    money whichever of its copies carries the allocation.
    """
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT id, document_number, document_type, document_date, "
            "       amount_incl_vat, supplier_or_customer, duplicate_of, "
            "       (EXISTS(SELECT 1 FROM allocations a WHERE a.document_id = documents.id) "
            "        OR EXISTS(SELECT 1 FROM entry_document_links e "
            "                  WHERE e.document_id = documents.id)) AS allocated "
            "FROM documents WHERE is_void = 0"
        ).fetchall()
    ]
    by_id = {r["id"]: r for r in rows}

    def _canonical_id(row) -> str:
        seen = set()
        while row["duplicate_of"] and row["duplicate_of"] in by_id and row["id"] not in seen:
            seen.add(row["id"])
            row = by_id[row["duplicate_of"]]
        return row["id"]

    cluster_allocated: dict[str, bool] = {}
    for r in rows:
        cid = _canonical_id(r)
        r["canonical_id"] = cid
        cluster_allocated[cid] = cluster_allocated.get(cid, False) or bool(r["allocated"])
    for r in rows:
        r["allocated"] = cluster_allocated[r["canonical_id"]]

    by_number: dict[str, list] = {}
    for r in rows:
        by_number.setdefault(_normalize_ref(r["document_number"]), []).append(r)
    return by_number, rows


def _unique_pieces(rows: list) -> list[dict]:
    """Collapse candidate *rows* to one entry per pièce.

    Duplicate-marked copies share their cluster's ``canonical_id``; the entry
    returned carries that id (what the archive should point at) and the
    cluster-wide allocated flag.  Rows without an index annotation (none in
    production) count as their own pièce.
    """
    out: list[dict] = []
    seen: set[str] = set()
    for r in rows:
        cid = r.get("canonical_id") or r["id"]
        if cid in seen:
            continue
        seen.add(cid)
        out.append({"id": cid, "allocated": r["allocated"]})
    return out


def _relaxed_number_candidates(key: str, by_number: dict[str, list]) -> tuple[list, str]:
    """Rows whose number is *key* up to the noise real journals carry.

    Exact equality misses matches the eye makes instantly: the journal writes
    ``0012345`` where komptine holds ``12345``, ``1234567890 [9876543210]`` where
    komptine holds ``1234567890``, ``123456`` where komptine holds ``12/123456``.
    Only tried when exact equality found nothing, and only for keys long enough
    that containment is not a coincidence.

    Returns the rows and *how* they were found, because the two ways are not
    equally strong evidence.  Zero-stripped equality is still equality — the
    same number written with a leading zero.  Containment is a guess: one number
    happening to appear inside another, which is why the caller corroborates it
    against the journal's own amount (:func:`_corroborated_by_amount`).
    """
    if len(key) < _MIN_RELAXED_KEY_LEN:
        return [], "none"
    stripped = key.lstrip("0")
    out = [r for k, rows in by_number.items() if k and k.lstrip("0") == stripped for r in rows]
    if out:
        return out, "zero_stripped"
    return [
        r
        for k, rows in by_number.items()
        if len(k) >= _MIN_RELAXED_KEY_LEN and (key in k or k in key)
        for r in rows
    ], "containment"


#: Below this length a containment match between two invoice numbers is noise.
_MIN_RELAXED_KEY_LEN = 6


def _corroborated_by_amount(booking, rows: list, amount_tol: Decimal) -> list:
    """*rows* the journal's own amount does not contradict.

    A containment hit is the weakest number evidence there is — a journal may
    write a supplier's invoice ``202312345``, and the digits ``202312`` of a wholly
    unrelated invoice ``2023-12`` sit inside it.  Nothing in a
    number alone can tell the two apart, so a containment candidate is kept only
    while the booking's 440000 amount agrees with the document's total; the real
    pièce is then found by the amount+date+supplier tier instead.

    When the journal carries no amount there is nothing to corroborate with and
    the rows are returned untouched — the caller's date and supplier tiers are
    the only evidence left, exactly as before.
    """
    if booking.total is None:
        return rows
    return [
        r
        for r in rows
        if (amt := _piece_amount(r["amount_incl_vat"])) is not None
        and abs(abs(amt) - abs(booking.total)) <= amount_tol
    ]


def _piece_amount(value) -> Decimal | None:
    """The document total as a cent-quantised Decimal, or None when unparseable."""
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except (ValueError, ArithmeticError, TypeError):
        return None


def _sole_allocated(rows: list) -> list | None:
    """The one row tied to the money, when exactly one of *rows* is."""
    allocated = [r for r in rows if r["allocated"]]
    return [allocated[0]["id"]] if len(allocated) == 1 else None


def _days_apart(a: str, b: str) -> int:
    import datetime

    try:
        da = datetime.date.fromisoformat(a[:10])
        db_ = datetime.date.fromisoformat(b[:10])
    except (ValueError, TypeError):
        return 10**6
    return abs((da - db_).days)


def _match_booking(
    booking: JournalBooking,
    by_number: dict[str, list],
    all_rows: list,
    *,
    amount_tol: Decimal,
    date_window_days: int,
) -> tuple[list[str], str]:
    """Resolve one booking to komptine document id(s) + the method used."""
    key = _normalize_ref(booking.document_number)
    candidates = by_number.get(key, []) if key else []
    method = "document_number"
    if not candidates and key:
        candidates, how = _relaxed_number_candidates(key, by_number)
        if how == "containment":
            candidates = _corroborated_by_amount(booking, candidates, amount_tol)
        method = "document_number_relaxed"

    # Rows are per-copy so every parse's number/date/amount stays usable as
    # evidence, but counting is per *pièce*: a duplicate-marked cluster is one
    # document and must not defeat the exactly-one rules below.
    pieces = _unique_pieces(candidates)
    if len(pieces) == 1:
        return [pieces[0]["id"]], method
    if len(pieces) > 1:
        # Same invoice number on several komptine pièces. If they agree on amount +
        # date they are duplicate imports of one pièce → flag them all; a real
        # number collision between different invoices stays ambiguous.
        narrowed = _filter_by_amount_date(booking, candidates, amount_tol, date_window_days)
        if not narrowed and booking.total is None and booking.date:
            # The journal's 440000 line carried no amount (a parse gap), so
            # amount narrowing cannot run at all. The date still can.
            narrowed = [
                r
                for r in candidates
                if r["document_date"] and _days_apart(booking.date, r["document_date"]) <= 31
            ]
        narrowed = _unique_pieces(narrowed)
        if len(narrowed) == 1:
            return [narrowed[0]["id"]], method
        sole = _sole_allocated(narrowed or pieces)
        if sole:
            # Several pièces for one number, exactly one tied to a payment: that
            # one is the pièce the accountant booked.
            return sole, method
        if narrowed:
            return [r["id"] for r in narrowed], method
        # The number resolved to rows none of the evidence supports. Do not stop
        # here: some "numbers" are not invoice numbers at all — a social
        # secretariat's bookings carry its affiliate reference, shared by several
        # unrelated invoices — so the amount+date+supplier route below is the
        # better evidence, and only its failure means genuinely ambiguous.
        ambiguous = True
    else:
        ambiguous = False

    # Fallback: supplier-ish + amount + date, but only when unambiguous.
    if booking.total is not None and booking.date is not None:
        fallback = _filter_by_amount_date(booking, all_rows, amount_tol, date_window_days)
        if booking.supplier:
            sup = _normalize_ref(booking.supplier)
            narrowed_sup = [
                r
                for r in fallback
                if sup
                and (
                    sup in _normalize_ref(r["supplier_or_customer"])
                    or _normalize_ref(r["supplier_or_customer"]) in sup
                )
            ]
            fallback = narrowed_sup or fallback
        fb_pieces = _unique_pieces(fallback)
        if len(fb_pieces) == 1:
            return [fb_pieces[0]["id"]], "supplier_amount_date"
        # Within the tolerance, a row matching the journal to the cent beats one
        # that is merely close (two taxi rides on one day, two cents apart).
        exact_rows = [r for r in fallback if _piece_amount(r["amount_incl_vat"]) == booking.total]
        exact = _unique_pieces(exact_rows)
        if len(exact) == 1:
            return [exact[0]["id"]], "supplier_amount_date"
        if len(exact) > 1 and booking.date:
            # Two rides at the same cent amount inside the window (the same fare
            # four days apart): the journal books the invoice's own date, so
            # the row on that exact day beats one merely nearby.
            same_day = _unique_pieces(
                [
                    r
                    for r in exact_rows
                    if r["document_date"] and str(r["document_date"])[:10] == booking.date[:10]
                ]
            )
            if len(same_day) == 1:
                return [same_day[0]["id"]], "supplier_amount_date"
        sole = _sole_allocated(exact or fb_pieces)
        if sole:
            return sole, "supplier_amount_date"

    # Last tier: same supplier, same day, exactly one candidate — no amount.
    # A foreign-currency invoice is stored in komptine at its original amount
    # (e.g. 50.00 USD) while the journal books the EUR equivalent, so amount
    # matching cannot work for it at all. The guard is that a single candidate
    # must exist for that supplier on that exact day: several invoices of one
    # supplier dated the same day correctly stay unmatched under it.
    if booking.supplier and booking.date:
        sup = _normalize_ref(booking.supplier)
        same_day = _unique_pieces(
            [
                r
                for r in all_rows
                if sup
                and r["document_date"]
                and str(r["document_date"])[:10] == booking.date[:10]
                and (
                    sup in _normalize_ref(r["supplier_or_customer"])
                    or _normalize_ref(r["supplier_or_customer"]) in sup
                )
            ]
        )
        if len(same_day) == 1:
            return [same_day[0]["id"]], "supplier_date"

    return ([], "ambiguous") if ambiguous else ([], "unmatched")


def _filter_by_amount_date(booking, rows, amount_tol, date_window_days):
    out = []
    for r in rows:
        try:
            amt = Decimal(str(r["amount_incl_vat"]))
        except (ValueError, TypeError):
            continue
        if booking.total is None or abs(abs(amt) - abs(booking.total)) > amount_tol:
            continue
        if (
            booking.date
            and r["document_date"]
            and _days_apart(booking.date, r["document_date"]) > date_window_days
        ):
            continue
        out.append(r)
    return out


def import_journal_deductions(
    conn: Connection,
    pdf_paths: list[str | Path],
    *,
    dry_run: bool = True,
    source_prefix: str | None = None,
    amount_tol: Decimal = Decimal("0.02"),
    date_window_days: int = 7,
    replace_whole_source: bool = False,
) -> JournalImportReport:
    """Parse purchase journals into the booking archive, matched to documents.

    Writes ``accountant_journal_bookings`` and nothing else. The deduction fact
    itself is **not** stamped onto ``documents``: it is derived from this archive
    at read time by :func:`vat.vat_timebar_states`, so it cannot go stale when
    matching improves or contradict the journal it came from.

    Idempotent: re-running rebuilds the same rows from the same journals. With
    ``dry_run=True`` (default) nothing is written — inspect the report's
    ``counts()`` and ``unmatched`` first.

    Every PDF is parsed and matched **before** any write, so the archive is
    replaced only for the journal **years actually re-parsed**
    (``replace_whole_source=True`` restores the old drop-the-whole-source
    behaviour). A committed delete cannot be taken back, so a run pointed at a
    subset of the journals — e.g. only the latest exports — would delete the
    earlier years' bookings the reclamation page reads and never rebuild them,
    and an interrupted run could not be rolled back.

    ``source_prefix`` is the archive's provenance tag; None reads the company's
    (:func:`archive_source`).
    """
    if source_prefix is None:
        source_prefix = archive_source(conn)
    by_number, all_rows = _load_document_index(conn)
    report = JournalImportReport(applied=not dry_run)

    for pdf in pdf_paths:
        for booking in parse_purchase_journal(pdf):
            doc_ids, method = _match_booking(
                booking,
                by_number,
                all_rows,
                amount_tol=amount_tol,
                date_window_days=date_window_days,
            )
            report.matches.append(DeductionMatch(booking, doc_ids, method))

    if dry_run:
        return report

    if replace_whole_source:
        conn.execute("DELETE FROM accountant_journal_bookings WHERE source = ?", (source_prefix,))
    else:
        # Re-import is idempotent per year: drop the re-parsed years' bookings
        # and re-populate them. Years absent from this run keep their archive —
        # a journal that is not being re-parsed is not being retracted.
        for year in sorted({m.booking.year for m in report.matches}):
            conn.execute(
                "DELETE FROM accountant_journal_bookings WHERE source = ? AND year = ?",
                (source_prefix, year),
            )

    for match in report.matches:
        booking = match.booking
        # Archive every booking (matched or not) so the parse — journal numbers
        # included — is saved and "which deductions aren't in komptine" stays a
        # query, not a re-parse.
        conn.execute(
            "INSERT INTO accountant_journal_bookings "
            "(source, year, quarter, period, booking_no, document_number, "
            "booking_date, is_credit_note, supplier, total, deducted_vat, "
            "nondeductible_vat, has_reverse_charge, matched_document_id, match_method) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source_prefix,
                booking.year,
                booking.quarter,
                booking.period,
                booking.booking_no,
                booking.document_number,
                booking.date,
                1 if booking.is_credit_note else 0,
                booking.supplier,
                str(booking.total) if booking.total is not None else None,
                str(booking.deducted_vat),
                str(booking.nondeductible_vat),
                1 if booking.has_reverse_charge else 0,
                match.document_ids[0] if match.document_ids else None,
                match.method,
            ),
        )

    conn.commit()

    return report


@dataclass(frozen=True)
class DeductionPeriodReconciliation:
    """Journal-deducted input VAT vs the *submitted* grid 59, for one quarter."""

    year: int
    quarter: int
    journal_deducted: Decimal  # net 411 VAT the journal booked into this period
    submitted_grid59: Decimal  # grid 59 on the filed return for this period
    filed: bool  # whether a return was actually filed (vat.submission_is_filed)

    @property
    def diff(self) -> Decimal:
        return self.journal_deducted - self.submitted_grid59

    @property
    def recoverable(self) -> Decimal:
        """VAT booked into an *unfiled* period — deducted in the journal but
        never claimed on a return, hence still recoverable within the window."""
        return self.journal_deducted if not self.filed else Decimal("0")


def _period_is_filed(conn: Connection, year: int, quarter: int) -> tuple[bool, Decimal]:
    """Whether any return was filed for the quarter (its own or a month's), and its grid 59.

    A quarter with only some monthly returns counts as filed here, so that it is
    never offered as recoverable; its grid 59 then covers the filed months only.
    """
    from komptine.vat import filed_quarters

    filed = filed_quarters(conn).get(f"{year}-Q{quarter}")
    return (False, Decimal("0")) if filed is None else (True, filed.grid_59)


def reconcile_deductions_vs_submitted(
    conn: Connection, pdf_paths: list[str | Path]
) -> list[DeductionPeriodReconciliation]:
    """Reconcile journal-deducted VAT against the filed grid 59, per return period.

    Groups the journal's 411 deductions by the return period they were booked
    into (the "Periode" header) and compares each to the **submitted** grid 59 in
    ``vat_submissions`` — the actual filed returns (= the SPF accusés), never the
    read-time computed return.  A period that was never filed shows up with
    ``filed=False`` and its whole journal amount as ``recoverable`` (booked but
    not claimed); a filed period should match the accusé to the cent, and any
    residual is a prorata / reverse-charge / credit-note timing item.
    """
    per_period: dict[tuple[int, int], Decimal] = {}
    for pdf in pdf_paths:
        for booking in parse_purchase_journal(pdf):
            if booking.quarter is None:
                continue
            key = (booking.year, booking.quarter)
            per_period[key] = per_period.get(key, Decimal("0")) + booking.deducted_vat

    out: list[DeductionPeriodReconciliation] = []
    for (year, quarter), amount in sorted(per_period.items()):
        filed, submitted = _period_is_filed(conn, year, quarter)
        out.append(
            DeductionPeriodReconciliation(
                year=year,
                quarter=quarter,
                journal_deducted=amount,
                submitted_grid59=submitted,
                filed=filed,
            )
        )
    return out


def recoverable_deductions(
    conn: Connection,
    pdf_paths: list[str | Path],
    *,
    amount_tol: Decimal = Decimal("0.02"),
    date_window_days: int = 7,
) -> list[DeductionMatch]:
    """Return deducted bookings booked into a period that was NEVER filed.

    These are input-VAT deductions the accountant booked in the journal but that
    were never submitted on a return — still recoverable within the deduction
    window (art. 4 AR n°3), subject to the taxpayer's deductibility position.
    Each match carries the resolved komptine document id(s) where found.
    """
    by_number, all_rows = _load_document_index(conn)
    filed_cache: dict[tuple[int, int], bool] = {}
    out: list[DeductionMatch] = []
    for pdf in pdf_paths:
        for booking in parse_purchase_journal(pdf):
            if not booking.deducted or booking.quarter is None:
                continue
            key = (booking.year, booking.quarter)
            if key not in filed_cache:
                filed_cache[key] = _period_is_filed(conn, *key)[0]
            if filed_cache[key]:
                continue  # already claimed on a filed return
            doc_ids, method = _match_booking(
                booking,
                by_number,
                all_rows,
                amount_tol=amount_tol,
                date_window_days=date_window_days,
            )
            out.append(DeductionMatch(booking, doc_ids, method))
    return out


# The deduction-window rule (art. 4 AR n°3) is VAT law, not specific to one journal:
# it lives in komptine.vat so this module and the dashboard share one implementation.
from komptine.vat import deduction_deadline as _deduction_deadline  # noqa: E402
from komptine.vat import window_status as _window_status  # noqa: E402


def journal_reclaimable_from_archive(
    conn: Connection, *, source: str | None = None, today=None
) -> dict:
    """Input VAT booked in periods without a recorded return, from the saved archive.

    These are candidates for review within the ordinary deduction window (art. 4
    AR n°3). Paper filings, later deductions and limits on use can change the
    amount supported by the evidence. Chargeability year is the invoice's own date (the matched
    document's ``document_date`` where known, else the journal booking date), so
    an old invoice booked late is dated to its real deadline. Returns per-invoice
    detail, a per-deadline-year rollup, and open/expired totals. ``source`` is the
    archive's tag; None reads the company's (:func:`archive_source`).
    """
    import datetime

    from komptine.vat import filed_quarters

    if source is None:
        source = archive_source(conn)
    if today is None:
        today = datetime.date.today()

    # Quarters with a filed return, quarterly or monthly (shared predicate).
    # A quarter with only some of its months filed is to
    # reconcile: the booking may sit in a filed month.
    quarters = filed_quarters(conn)

    rows = conn.execute(
        "SELECT ajb.period, ajb.year, ajb.quarter, ajb.booking_no, ajb.document_number, "
        "ajb.supplier, ajb.booking_date, ajb.deducted_vat, ajb.matched_document_id, "
        "d.document_date AS doc_date, d.file_key "
        "FROM accountant_journal_bookings ajb "
        "LEFT JOIN documents d ON d.id = ajb.matched_document_id "
        "WHERE ajb.source = ? AND ajb.deducted_vat IS NOT NULL "
        "AND ajb.deducted_vat NOT IN ('0', '0.00')",
        (source,),
    ).fetchall()

    invoices: list[dict] = []
    for r in rows:
        filed = quarters.get(r["period"])
        if not r["period"] or (filed is not None and filed.supports_journal_deduction):
            continue  # unknown period, or the filed quarter reports input VAT
        vat = Decimal(str(r["deducted_vat"]))
        charge_date = r["doc_date"] or r["booking_date"] or ""
        try:
            charge_year = int(charge_date[:4])
        except (ValueError, TypeError):
            charge_year = r["year"]
        deadline = _deduction_deadline(charge_year)
        days_left, status = _window_status(deadline, today)
        invoices.append(
            {
                "period": r["period"],
                "booking_no": r["booking_no"],
                "document_number": r["document_number"],
                "supplier": r["supplier"],
                "booking_date": r["booking_date"],
                "deducted_vat": vat,
                "in_komptine": r["matched_document_id"] is not None,
                "document_id": r["matched_document_id"],
                "document_date": r["doc_date"],
                # A matched pièce without a stored file is not a recovered original.
                "has_copy": bool(r["file_key"]),
                "to_reconcile": filed is not None,
                "chargeability_year": charge_year,
                "deadline": deadline,
                "days_left": days_left,
                "status": status,
            }
        )

    # Roll up by deadline year (chargeability year).
    by_year: dict[int, dict] = {}
    for inv in invoices:
        y = inv["chargeability_year"]
        g = by_year.setdefault(
            y,
            {
                "year": y,
                "deadline": inv["deadline"],
                "days_left": inv["days_left"],
                "status": inv["status"],
                "reclaimable": Decimal("0"),
                "n_invoices": 0,
                "n_with_copy": 0,
                "n_missing": 0,
                "to_reconcile": Decimal("0"),
                "n_to_reconcile": 0,
            },
        )
        if inv["to_reconcile"]:
            g["to_reconcile"] += inv["deducted_vat"]
            g["n_to_reconcile"] += 1
            continue
        g["reclaimable"] += inv["deducted_vat"]
        g["n_invoices"] += 1
        g["n_with_copy"] += 1 if inv["has_copy"] else 0
        g["n_missing"] += 0 if inv["has_copy"] else 1

    total_open = sum(
        (g["reclaimable"] for g in by_year.values() if g["status"] != "expired"), Decimal("0")
    )
    total_expired = sum(
        (g["reclaimable"] for g in by_year.values() if g["status"] == "expired"), Decimal("0")
    )
    return {
        "invoices": sorted(invoices, key=lambda i: (i["chargeability_year"], -i["deducted_vat"])),
        "by_year": [by_year[y] for y in sorted(by_year)],
        "total_open": total_open,
        "total_expired": total_expired,
        "has_data": bool(rows),
    }
