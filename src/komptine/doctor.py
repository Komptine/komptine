"""``komptine doctor``: where a company's books stand against the playbook, and what is next.

Read-only. Each step of ``docs/playbook`` gets a status from what the database already
says, through komptine's own checks — the audit, the bank page's document coverage, the BNB
identity, the BizTax fill sheet, the VAT returns — grouped by step. Doctor adds no
accounting rule of its own.

* ``todo`` — a fact the step has to change: no bank account, movements not booked,
  files not read, a VAT return to file, an audit error.
* ``check`` — something to examine: an audit warning, a month without a movement. It never
  holds the next step back; the agent fixes it or explains it in ``decisions.md``.
* ``manual`` — the review (06) and the handover (09) are judgments no table holds: the
  agent says when they are done (:func:`mark_done`, audited). A mark keeps a digest of what
  it covered (:func:`books_fingerprint`): once that changes, the step is to do again. The
  review covers the year's books; the handover, the tax data step 07 records as well.

``next`` is the first step with something to do, in the playbook's order, except that a
VAT return due within two weeks, or overdue, comes first — once there are books to prepare it
from: the company and its bank accounts set up (steps 01 and 03), or the quarter's statements
imported. An empty past quarter (a new workspace whose VAT starts before today) waits.
"""

from __future__ import annotations

import datetime
import hashlib
from collections.abc import Callable
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from komptine.branding import display_name
from komptine.company import is_sole_proprietor
from komptine.db import Connection
from komptine.exceptions import KomptineError, ValidationError
from komptine.exercise import Closing, exercise_end, exercise_start, load_closing

if TYPE_CHECKING:
    from komptine.vat_filing import FilingMode

SCHEMA = "komptine-doctor/1"

#: The playbook's steps: number, title, page under ``docs/playbook/``.
STEPS = (
    ("01", "Company and chart of accounts", "01-setup.md"),
    ("02", "Last year: opening balance and comparatives", "02-prior-year.md"),
    ("03", "Bank statements", "03-bank.md"),
    ("04", "Invoices and receipts", "04-documents.md"),
    ("05", "Match and book", "05-match-and-book.md"),
    ("06", "Review", "06-review.md"),
    ("07", "Year end", "07-year-end.md"),
    ("08", "Tax advice", "08-tax-advice.md"),
    ("09", "Handover", "09-handover.md"),
    ("10", "Quarterly VAT returns", "10-vat-quarterly.md"),
)
_STEP_INFO = {number: (title, page) for number, title, page in STEPS}
#: Judgments no table holds: the agent says when they are done.
MANUAL_STEPS = ("06", "09")
_MANUAL_HINT = {
    "06": "go through the bookings as a reviewer would, findings in decisions.md",
    "09": "start the dashboard and send the final message with the login link",
}
#: What a mark asks for once the books it covered have changed.
_STALE_HINT = {
    "06": "review what changed, then mark it done again",
    "09": "tell the human what changed, then mark it done again",
}
#: Where an audit check belongs, by its ``run_audit`` key. Any other annual check is
#: step 05 (the bookings), any other global one step 07 (the year's accounts).
_AUDIT_STEP = {
    "internal_transfers": "03",
    "fx_bank_position_coverage": "03",
    "docs_missing_vat": "04",
    "docs_without_entity": "04",
    "unmapped_suppliers": "04",
    "docs_outnumber_bank_txs": "04",
    "mangled_doc_numbers": "04",
    "document_dates": "04",
    "entity_vat_consistency": "04",
    "orphaned_lines": "05",
    "orphaned_allocations": "05",
    "attributed_not_booked": "05",
    "valid_accounts": "05",
    "sub_cent_amounts": "05",
    "entity_backfill": "05",
    "allocation_sign_mismatches": "05",
    "implied_vat_on_offsets": "05",
    "offset_account_divergence": "05",
    "offset_over_explanation": "05",
    "excluded_docs_linked": "05",
    "open_items": "05",
    "fixed_asset_coverage": "07",
    "fa_note_bs_footing": "07",
    "fa_register_accounts": "07",
    "class2_credits_unregistered": "07",
    "fa_depreciation_booked": "07",
    "wage_redistribution": "07",
    "accrual_drift": "07",
}
#: Audit checks that state a fact the step must change, not a finding to examine.
_AUDIT_TODO = {"unbooked_bank_txs", "docs_missing_vat"}
#: A VAT return due within this many days comes before the playbook's order.
_VAT_URGENT_DAYS = 14
_LINE_TOLERANCE = Decimal("0.02")
_ZERO = Decimal("0")


@dataclass(frozen=True)
class Finding:
    #: todo (the step must change it) · check (to examine) · info
    level: str
    message: str
    #: The komptine command (or API route) that helps; run commands with ``compta <slug>``.
    command: str | None = None


@dataclass
class Step:
    step: str
    title: str
    playbook: str
    #: done · todo · check · manual · not_yet · not_applicable
    status: str
    findings: list[Finding]


@dataclass
class Diagnosis:
    schema: str
    company: str | None
    year: int
    today: str
    steps: list[Step]
    #: The step to work on now, or None when nothing is left for the year.
    next: str | None
    #: The earliest year before this one whose year end is pending (see
    #: :func:`default_year`), or None: its work comes first.
    earlier_pending: int | None

    def as_dict(self) -> dict:
        return asdict(self)


def _step(number: str, findings: list[Finding], status: str | None = None) -> Step:
    title, page = _STEP_INFO[number]
    if status is None:
        levels = {f.level for f in findings}
        status = "todo" if "todo" in levels else "check" if "check" in levels else "done"
    return Step(number, title, f"docs/playbook/{page}", status, findings)


# ---------------------------------------------------------------------------
# The two judgment steps
# ---------------------------------------------------------------------------


#: The audit log's entity type of the marks: their notes are work in progress, refused to
#: the fiscaliste like ``GET /doctor`` itself.
AUDIT_ENTITY_TYPE = "playbook_step"


@dataclass(frozen=True)
class DoneStep:
    year: int
    step: str
    done_by: str
    note: str
    done_at: str
    #: The digest of the books the mark covered (:func:`books_fingerprint`); None for a
    #: mark made before komptine kept it, which reads as stale.
    books: str | None


def _require_manual(step: str) -> None:
    if step not in MANUAL_STEPS:
        raise ValidationError(
            f"step {step} is read from the books; only {' and '.join(MANUAL_STEPS)} are marked done"
        )


def done_step(conn: Connection, year: int, step: str) -> DoneStep | None:
    row = conn.execute(
        "SELECT year, step, done_by, note, done_at, books_fingerprint FROM playbook_steps"
        " WHERE year = ? AND step = ?",
        (year, step),
    ).fetchone()
    if row is None:
        return None
    return DoneStep(
        row["year"],
        row["step"],
        row["done_by"],
        row["note"],
        str(row["done_at"]),
        row["books_fingerprint"],
    )


def _exercise_span(conn: Connection, year: int) -> tuple[tuple[int, ...], str, str]:
    """The fiscal exercise of ``year``, its first and its last day."""
    from komptine.biztax import exercise_for_year

    exercise = exercise_for_year(conn, year)
    return exercise, exercise_start(conn, exercise[0]), exercise_end(conn, exercise[-1])


def _exercise_label(exercise: tuple[int, ...]) -> str:
    return str(exercise[0]) if len(exercise) == 1 else f"{exercise[0]}–{exercise[-1]}"


def _quoted(*cols: str) -> str:
    """The columns as SQLite's ``quote()`` writes them: the same text on every transport."""
    return ", ".join(f"quote({c})" for c in cols)


def _books_queries(closing: Closing, start: str, end: str) -> tuple[tuple[str, str, tuple], ...]:
    """What a review or a handover of the exercise ``start``–``end`` covered: one query
    per table, rows in a stable order, each value through SQLite's ``quote()`` so the
    digest is the same on every transport.

    The postings (entries and lines), the documents and their VAT lines, the links
    between them, the bank movements with what explains them (offsets, implied VAT), and
    what reports derive at read time (the asset register's depreciation and its
    investment-deduction category, the position register's non-EUR values, the payroll
    VAT). A column no figure depends on — notes, file names, parse metadata, creation
    times — is left out, and so is what a LATER year writes: a position's remaining
    quantity once a lot is closed, an asset's disposal after the exercise. Next year's
    work never makes this year's mark stale.
    """
    q = _quoted
    span = (start, end)
    entries = "SELECT id FROM journal_entries WHERE entry_date >= ? AND entry_date <= ?"
    txs = "SELECT id FROM bank_transactions WHERE tx_date >= ? AND tx_date <= ?"
    docs = "SELECT id FROM documents WHERE document_date >= ? AND document_date <= ?"
    years = tuple(closing.exercises_touched(start, end))
    marks = ",".join("?" * len(years))
    return (
        (
            "journal_entries",
            f"SELECT {q('id', 'entry_date', 'journal_code', 'description', 'bank_transaction_id')}"
            " FROM journal_entries WHERE entry_date >= ? AND entry_date <= ? ORDER BY id",
            span,
        ),
        (
            "journal_entry_lines",
            f"SELECT {q('id', 'entry_id', 'account_code', 'debit', 'credit', 'description')},"
            f" {q('original_currency', 'original_amount')}"
            f" FROM journal_entry_lines WHERE entry_id IN ({entries}) ORDER BY id",
            span,
        ),
        (
            "bank_transactions",
            f"SELECT {q('id', 'bank_account', 'currency', 'tx_date', 'booking_date', 'amount')},"
            f" {q('counterparty_name', 'counterparty_account', 'structured_comm', 'free_comm')},"
            f" {q('bank_ref', 'doc_not_required', 'entity_id', 'account_code')}"
            " FROM bank_transactions WHERE tx_date >= ? AND tx_date <= ? ORDER BY id",
            span,
        ),
        (
            "allocations",
            f"SELECT {q('id', 'bank_transaction_id', 'document_id', 'allocated_amount')},"
            f" {q('journal_entry_id')}"
            f" FROM allocations WHERE bank_transaction_id IN ({txs}) ORDER BY id",
            span,
        ),
        (
            "entry_document_links",
            f"SELECT {q('id', 'entry_id', 'document_id', 'allocated_amount', 'vat_date')}"
            f" FROM entry_document_links WHERE entry_id IN ({entries}) ORDER BY id",
            span,
        ),
        (
            "documents",
            f"SELECT {q('id', 'document_type', 'supplier_or_customer', 'document_number')},"
            f" {q('document_date', 'due_date', 'amount_excl_vat', 'vat_amount')},"
            f" {q('amount_incl_vat', 'currency', 'description', 'structured_comm')},"
            f" {q('supplier_country_code', 'supplier_vat', 'payment_reference', 'is_void')},"
            f" {q('not_invoice_or_assimilated', 'duplicate_of', 'entity_id')},"
            f" {q('addressee_entity_id')}"
            " FROM documents WHERE document_date >= ? AND document_date <= ? ORDER BY id",
            span,
        ),
        (
            "document_vat_lines",
            f"SELECT {q('id', 'document_id', 'vat_rate', 'base_amount', 'vat_amount')},"
            f" {q('vat_grid_code')}"
            f" FROM document_vat_lines WHERE document_id IN ({docs}) ORDER BY id",
            span,
        ),
        (
            "bank_transaction_offsets",
            f"SELECT {q('id', 'bank_transaction_id', 'offset_transaction_id', 'amount')}"
            f" FROM bank_transaction_offsets WHERE bank_transaction_id IN ({txs})"
            f" OR offset_transaction_id IN ({txs}) ORDER BY id",
            span + span,
        ),
        (
            "bank_transaction_implied_vat",
            f"SELECT {q('bank_transaction_id', 'source_bank_transaction_id')}"
            f" FROM bank_transaction_implied_vat WHERE bank_transaction_id IN ({txs})"
            " ORDER BY bank_transaction_id",
            span,
        ),
        (
            "fixed_assets",
            f"SELECT {q('id', 'label', 'asset_account', 'depreciation_account')},"
            f" {q('accumulated_account', 'acquisition_date', 'acquisition_cost')},"
            f" {q('useful_life_years', 'method', 'residual_value')},"
            f" {q('prior_accumulated_depreciation', 'prior_accumulated_through_year')},"
            f" {q('depreciation_rate', 'is_depreciable', 'document_id')},"
            f" {q('is_void', 'bank_transaction_id', 'recoverable_vat_override', 'vehicle_id')},"
            f" {q('deduction_category', 'deduction_attestation')},"
            f" {q('CASE WHEN disposal_date <= ? THEN disposal_date END')}"
            " FROM fixed_assets WHERE acquisition_date <= ? ORDER BY id",
            (end, end),
        ),
        (
            # A sole proprietor's whole annuities move every year's charge. Its own
            # query, and only the assets that take them (_COVERED_WHEN_PRESENT): a mark
            # made before the column existed stands over books where no asset does.
            "fixed_assets_full_first_year",
            f"SELECT {q('id', 'full_first_year')} FROM fixed_assets"
            " WHERE acquisition_date <= ? AND full_first_year != 0 ORDER BY id",
            (end,),
        ),
        (
            "positions",
            f"SELECT {q('id', 'account_code', 'currency', 'open_date', 'quantity')},"
            f" {q('cost_rate_eur', 'cost_eur', 'revaluation_rule', 'paired_position_id')},"
            f" {q('journal_entry_id', 'is_void')}"
            " FROM positions WHERE open_date <= ? ORDER BY id",
            (end,),
        ),
        (
            "position_closures",
            f"SELECT {q('id', 'position_id', 'journal_entry_id', 'closure_date')},"
            f" {q('quantity_consumed')}"
            " FROM position_closures WHERE closure_date <= ? ORDER BY id",
            (end,),
        ),
        (
            "wage_redistribution_vat",
            f"SELECT {q('w.year', 'w.entry_id', 'v.id', 'v.vat_grid_code', 'v.base_amount')},"
            f" {q('v.vat_amount')}"
            " FROM wage_redistributions w"
            " LEFT JOIN wage_redistribution_vat v ON v.redistribution_id = w.id"
            f" WHERE w.year IN ({marks}) ORDER BY w.year, v.id",
            years,
        ),
    )


#: The company settings the corporate tax reads: the constitution (a young company's
#: advance payments, its first exercise) and the company-wide reduced-rate flag, which
#: applies when the year records no decision of its own.
_TAX_SETTINGS = ("constitution_date", "constituted_before", "is_sme")


def _tax_input_queries(
    closing: Closing, start: str, end: str
) -> tuple[tuple[str, str, tuple], ...]:
    """What the tax of the exercise ``start``–``end`` reads beside the books — its return
    (``biztax.compute_tax_return``) and its tax advice (``tax_advice.tax_facts``): one
    query per table, as :func:`_books_queries`.

    The year's recorded BizTax decisions and data; the deductibility overrides; the
    vehicles acquired by the end (a disposal once it falls by the end) and their expense
    accounts; the art. 75 verdicts of the assets acquired by the end, and the price of
    those disposed of within the exercise; the lost-VAT write-off of each expiry year whose
    31 December, the day it is booked on, falls in the exercise, with its pool's decisions
    (a confirmation by its expiry year, a rate by the one its writer gives the document);
    the corporate-tax write-off booked in it; the company settings above. Bases, authors and
    times are left out.
    """
    from komptine.vat import DEDUCTION_WINDOW_YEARS

    q = _quoted
    years = tuple(closing.exercises_touched(start, end))
    marks = ",".join("?" * len(years))
    # A calendar year, whatever the closing date: the deduction window closes with it.
    expiry_years = tuple(
        y for y in range(int(start[:4]), int(end[:4]) + 1) if start <= f"{y}-12-31" <= end
    )
    expiry_marks = ",".join("?" * len(expiry_years))
    settings = ",".join("?" * len(_TAX_SETTINGS))
    return (
        (
            "biztax_filing_data",
            f"SELECT {q('year', 'section_key', 'data')} FROM biztax_filing_data"
            f" WHERE year IN ({marks}) ORDER BY year, section_key",
            years,
        ),
        (
            "year_end_answers",
            f"SELECT {q('year', 'question', 'answer')} FROM year_end_answers"
            f" WHERE year IN ({marks}) ORDER BY year, question",
            years,
        ),
        (
            "receivable_write_downs",
            f"SELECT {q('document_id', 'year', 'amount', 'tax_treatment')}"
            f" FROM receivable_write_downs WHERE year IN ({marks}) ORDER BY document_id, year",
            years,
        ),
        (
            "account_vat_deductibility",
            f"SELECT {q('account_code', 'rate')} FROM account_vat_deductibility"
            " ORDER BY account_code",
            (),
        ),
        (
            "account_vat_deductibility_periods",
            f"SELECT {q('account_code', 'effective_from', 'rate')}"
            " FROM account_vat_deductibility_periods"
            " WHERE effective_from <= ? ORDER BY account_code, effective_from",
            (end,),
        ),
        (
            "account_income_deductibility",
            f"SELECT {q('account_code', 'rate')} FROM account_income_deductibility"
            " ORDER BY account_code",
            (),
        ),
        (
            "vehicles",
            f"SELECT {q('id', 'fuel_type', 'co2_gkm', 'acquisition_date', 'is_active')},"
            f" {q('CASE WHEN disposal_date <= ? THEN disposal_date END')}"
            " FROM vehicles WHERE acquisition_date <= ? ORDER BY id",
            (end, end),
        ),
        (
            "vehicle_expense_mapping",
            f"SELECT {q('m.account_code', 'm.vehicle_id')} FROM vehicle_expense_mapping m"
            " JOIN vehicles v ON v.id = m.vehicle_id WHERE v.acquisition_date <= ?"
            " ORDER BY m.account_code, m.vehicle_id",
            (end,),
        ),
        (
            "fixed_asset_deduction_verdicts",
            f"SELECT {q('v.asset_id', 'v.verdict', 'v.kept_fraction')}"
            " FROM fixed_asset_deduction_verdicts v JOIN fixed_assets a ON a.id = v.asset_id"
            " WHERE a.acquisition_date <= ? ORDER BY v.asset_id",
            (end,),
        ),
        (
            "fixed_asset_disposal_proceeds",
            f"SELECT {q('p.asset_id', 'p.proceeds')} FROM fixed_asset_disposal_proceeds p"
            " JOIN fixed_assets a ON a.id = p.asset_id"
            " WHERE a.disposal_date >= ? AND a.disposal_date <= ? ORDER BY p.asset_id",
            (start, end),
        ),
        (
            "vat_write_offs",
            f"SELECT {q('id', 'expiry_year', 'amount', 'deductible_amount', 'dna_amount')},"
            f" {q('document_count', 'breakdown_json', 'entry_id')}"
            f" FROM vat_write_offs WHERE expiry_year IN ({expiry_marks}) ORDER BY id",
            expiry_years,
        ),
        (
            "lost_deduction_confirmations",
            f"SELECT {q('document_id', 'expiry_year')} FROM lost_deduction_confirmations"
            f" WHERE expiry_year IN ({expiry_marks}) ORDER BY document_id",
            expiry_years,
        ),
        (
            "lost_vat_rate_overrides",
            f"SELECT {q('o.document_id', 'o.rate')} FROM lost_vat_rate_overrides o"
            " JOIN documents d ON d.id = o.document_id"
            f" WHERE CAST(substr(d.document_date, 1, 4) AS INTEGER) + ? IN ({expiry_marks})"
            " ORDER BY o.document_id",
            (DEDUCTION_WINDOW_YEARS, *expiry_years),
        ),
        (
            "tax_write_offs",
            f"SELECT {q('id', 'year', 'enrolled_amount', 'borne_amount', 'computed_total')},"
            f" {q('amount', 'entry_id', 'booked_year')}"
            f" FROM tax_write_offs WHERE booked_year IN ({marks}) ORDER BY id",
            years,
        ),
        (
            "company_info",
            f"SELECT {q('key', 'value')} FROM company_info WHERE key IN ({settings}) ORDER BY key",
            _TAX_SETTINGS,
        ),
    )


def _handover_queries(closing: Closing, start: str, end: str) -> tuple[tuple[str, str, tuple], ...]:
    """What the handover tells the human to do with the annual accounts, beside the
    figures: deposit them, or — a partnership with a recorded « no deposit » decision
    (art. 3:9 CSA) — have the partners approve them and attach them to the return.

    The company's form when it is a partnership's, and each year's decision by its
    ground (its basis, author and time left out). Both are :data:`_COVERED_WHEN_PRESENT`.
    """
    from komptine.bnb import LEGAL_FORMS, NO_DEPOSIT_SECTION

    q = _quoted
    years = tuple(closing.exercises_within(start, end))
    codes = tuple(form.code for form in LEGAL_FORMS if form.partnership)
    decision = q("year", "json_extract(data, '$.ground')")
    return (
        (
            "partnership",
            f"SELECT {q('value')} FROM company_info WHERE key = 'legal_form_code'"
            f" AND value IN ({','.join('?' * len(codes))})",
            codes,
        ),
        (
            "no_deposit",
            f"SELECT {decision} FROM bnb_filing_data"
            f" WHERE section_key = ? AND year IN ({','.join('?' * len(years))}) ORDER BY year",
            (NO_DEPOSIT_SECTION, *years),
        ),
    )


#: What each judgment step covers. The review (06) goes through the year's books: its
#: bookings, bank movements, documents and their links (:func:`_books_queries`). The
#: handover (09) gives the human the year end too: the tax data step 07 records
#: (:func:`_tax_input_queries`) and what becomes of the annual accounts
#: (:func:`_handover_queries`). A year-end decision never reopens the review; a year-end
#: entry, a booking like any other, does.
_COVERS = {
    "06": (_books_queries,),
    "09": (_books_queries, _tax_input_queries, _handover_queries),
}
#: Covered since marks were already made: such a table enters the digest only when it
#: holds a row, so a mark made over books without any (a company that deposits, books
#: that never recorded a year-end answer) stands.
_COVERED_WHEN_PRESENT = frozenset(
    {
        "partnership",
        "no_deposit",
        "year_end_answers",
        "receivable_write_downs",
        "account_vat_deductibility_periods",
        "fixed_assets_full_first_year",
    }
)


def _owner_vat_affects_span(conn: Connection, policy, start: str, end: str) -> bool:
    """Whether the sole proprietor's 0% VAT rule on ``policy.owner_account`` touches
    any deductible purchase recognised or dated inside ``[start, end]``."""
    from komptine.journal import expandable_line_entry_ids, expansion_document_shares

    owner = policy.owner_account
    if owner is None:
        return False
    entries = expandable_line_entry_ids(conn, "account_code = ?", [owner], owner_account=owner)
    if not entries:
        return False
    dates: dict[tuple[int, str], str] = {}
    shares = expansion_document_shares(conn, entries, recognition_dates=dates, owner_account=owner)
    matched = [
        (key, dates[key])
        for key, parts in shares.items()
        if any(code == owner for _, code in parts)
    ]
    if not matched:
        return False
    doc_ids = sorted({doc_id for (_entry_id, doc_id), _day in matched})
    marks = ",".join("?" * len(doc_ids))
    doc_dates = {
        r["id"]: r["document_date"]
        for r in conn.execute(
            f"SELECT d.id, d.document_date FROM documents d WHERE d.id IN ({marks}) "
            "AND d.document_type IN ("
            "  'purchase_invoice', 'credit_note_purchase_reversal', 'tax_govt') "
            "AND EXISTS (SELECT 1 FROM document_vat_lines v WHERE v.document_id = d.id "
            "  AND (CAST(v.vat_amount AS NUMERIC) <> 0 "
            "       OR v.vat_grid_code IN ('86', '87', '88')))",
            doc_ids,
        ).fetchall()
    }
    for (_entry_id, doc_id), rec_date in matched:
        if doc_id not in doc_dates:
            continue
        doc_date = doc_dates[doc_id]
        in_span = (start <= rec_date <= end) or (doc_date is not None and start <= doc_date <= end)
        if in_span and (
            policy.deductible_on(rec_date)
            or (doc_date is not None and policy.deductible_on(doc_date))
        ):
            return True
    return False


def books_fingerprint(conn: Connection, year: int, step: str) -> str:
    """A digest of what the judgment step ``step`` covers in ``year``'s fiscal exercise
    (:data:`_COVERS`).

    Read from the tables themselves, not from the audit log: every change to them counts,
    whoever made it and however (a writer, an import, a migration, raw SQL). The
    mark of a judgment step keeps it; when it no longer matches, the step is stale.
    """
    _require_manual(step)
    _, start, end = _exercise_span(conn, year)
    digest = hashlib.sha256()
    # A corrected form changes what the handover delivers, even with no new
    # entries. Leave pre-existing corporate fingerprints byte-for-byte intact.
    if step == "09" and is_sole_proprietor(conn):
        digest.update(b"\x1dsole_proprietor")
    for queries in _COVERS[step]:
        for table, sql, params in queries(load_closing(conn), start, end):
            rows = conn.execute(sql, params).fetchall()
            if not rows and table in _COVERED_WHEN_PRESENT:
                continue
            digest.update(f"\x1d{table}".encode())
            for row in rows:
                digest.update(("\x1e" + "\x1f".join(row)).encode())
    from komptine.vat import load_company_vat_policy

    policy = load_company_vat_policy(conn)
    span_policy = policy.for_span(start, end)
    # Normal uniformly-deductible exercises emit nothing so existing marks stand;
    # any non-deductible period or mid-exercise transition enters the digest so
    # changing VAT eligibility invalidates steps 06 and 09 for affected years only.
    if span_policy != ((None, True),):
        digest.update(b"\x1dvat_eligibility")
        for day, flag in span_policy:
            digest.update(f"\x1e{day or ''}\x1f{int(flag)}".encode())
    if policy.owner_account is not None and _owner_vat_affects_span(conn, policy, start, end):
        digest.update(f"\x1downer_vat_rule\x1e{policy.owner_account}\x1f0".encode())
    return digest.hexdigest()


def mark_done(
    conn: Connection,
    year: int,
    step: str,
    *,
    note: str,
    username: str,
    today: datetime.date,
) -> DoneStep:
    """Record that a judgment step of ``year`` is done; audited. The caller commits.

    Refused before the year's exercise is over — the review and the handover come after
    its end — and for a year outside the books (no journal entry in its exercise). The
    mark keeps the digest of the books it covers (:func:`books_fingerprint`): when they
    change afterwards, :func:`diagnose` reads the step as to do again.
    """
    from komptine.audit import log_audit
    from komptine.tax_advice import exercise_with_books

    _require_manual(step)
    if not note.strip():
        raise ValidationError("say what was done (the note is kept with the step)")
    if not username.strip():
        raise ValidationError("a username is required (audited)")
    exercise, _, end = _exercise_span(conn, year)
    if today.isoformat() <= end:
        raise ValidationError(
            f"the exercise {_exercise_label(exercise)} is not over (it ends on {end}): step"
            f" {step} is done after its end"
        )
    exercise_with_books(conn, year)  # NoBooksError, a ValidationError
    books = books_fingerprint(conn, year, step)
    old = done_step(conn, year, step)
    conn.execute(
        "INSERT OR REPLACE INTO playbook_steps (year, step, done_by, note, books_fingerprint)"
        " VALUES (?, ?, ?, ?, ?)",
        (year, step, username, note.strip(), books),
    )
    log_audit(
        conn,
        username,
        "update" if old else "create",
        AUDIT_ENTITY_TYPE,
        f"{year}:{step}",
        {
            "note": {"old": old.note if old else None, "new": note.strip()},
            "books": {"old": old.books if old else None, "new": books},
        },
    )
    result = done_step(conn, year, step)
    assert result is not None
    return result


def clear_done(conn: Connection, year: int, step: str, *, reason: str, username: str) -> None:
    """Withdraw a step marked done by mistake; audited with what it held. The caller commits."""
    from komptine.audit import log_audit

    _require_manual(step)
    if not reason.strip():
        raise ValidationError("a reason is required to withdraw a step")
    if not username.strip():
        raise ValidationError("a username is required (audited)")
    old = done_step(conn, year, step)
    if old is None:
        raise ValidationError(f"step {step} of {year} is not marked done")
    conn.execute("DELETE FROM playbook_steps WHERE year = ? AND step = ?", (year, step))
    log_audit(
        conn,
        username,
        "delete",
        AUDIT_ENTITY_TYPE,
        f"{year}:{step}",
        {"note": {"old": old.note, "new": None}, "reason": {"old": None, "new": reason.strip()}},
    )


def _handed_over(conn: Connection, year: int) -> bool:
    """Whether the handover (09) of ``year`` is marked done, over the books as they are."""
    record = done_step(conn, year, "09")
    return record is not None and record.books == books_fingerprint(conn, year, "09")


def _kept(conn: Connection, year: int, constituted: str | None) -> str | None:
    """How komptine holds the books of ``year``: 'filed', 'closed', 'open' — or None.

    'filed' and 'closed' are final: the annual accounts were filed from komptine, or the
    year is closed (a current snapshot). 'open' is a year komptine keeps from an opening of
    its own — an OUV entry in its exercise, the company's constitution in it (its books
    start then, however long before the first entry), or the books continuing from a
    year komptine keeps — and has not closed. None: komptine does not keep it. A few entries
    before the opening of the next year (its first statement often starts in December)
    do not make a year kept: once that opening is loaded, not even the constitution's.
    """
    from komptine.year_close import is_bnb_filed, is_year_closed

    if is_bnb_filed(conn, year):
        return "filed"
    if is_year_closed(conn, year):
        return "closed"
    exercise, start, end = _exercise_span(conn, year)
    if constituted is not None and constituted > end:
        return None
    first_entry = conn.execute(
        "SELECT MIN(entry_date) AS d FROM journal_entries"
        " WHERE entry_date >= ? AND entry_date <= ?",
        (start, end),
    ).fetchone()["d"]
    if first_entry is None:
        return None
    if constituted is not None and constituted >= start:
        # Kept from the constitution, whatever the delay before the first entry — unless
        # the next exercise opens on an opening entry of its own: then this year was kept
        # elsewhere, and its entries in komptine are lines of the next year's first statement.
        following = exercise[-1] + 1
        reopened = conn.execute(
            "SELECT 1 FROM journal_entries WHERE journal_code = 'OUV'"
            " AND entry_date >= ? AND entry_date <= ? LIMIT 1",
            (exercise_start(conn, following), exercise_end(conn, following)),
        ).fetchone()
        return None if reopened else "open"
    if conn.execute(
        "SELECT 1 FROM journal_entries WHERE journal_code = 'OUV'"
        " AND entry_date >= ? AND entry_date <= ? LIMIT 1",
        (start, end),
    ).fetchone():
        return "open"
    return "open" if _kept(conn, exercise[0] - 1, constituted) else None


def _earliest_pending(conn: Connection, today: datetime.date, *, before: int) -> int | None:
    """The earliest year before ``before`` whose year end is pending, or None.

    Pending: komptine keeps its books ('open', see :func:`_kept`), it ends a fiscal
    exercise that is over, and its handover (09) is not marked done — or the books
    changed since it was.
    """
    from komptine.biztax import exercise_for_year, load_constitution_date

    constituted = load_constitution_date(conn)
    years = [
        row["y"]
        for row in conn.execute(
            f"SELECT DISTINCT {load_closing(conn).sql_year('entry_date')} AS y FROM journal_entries"
            " ORDER BY y"
        ).fetchall()
    ]
    for y in years:
        if y >= before or exercise_end(conn, y) >= today.isoformat():
            break
        if exercise_for_year(conn, y)[-1] != y:
            continue  # a stub year: its exercise ends later, and so does its year end
        if _kept(conn, y, constituted) == "open" and not _handed_over(conn, y):
            return y
    return None


# ---------------------------------------------------------------------------
# The steps
# ---------------------------------------------------------------------------


def _setup(conn: Connection, settings: dict) -> list[Finding]:
    from komptine.biztax import load_constituted_before, load_constitution_date
    from komptine.company import LEGAL_FORMS, missing_for_exports

    found = []
    if not settings["name"]:
        found.append(
            Finding(
                "todo",
                "the company's registered name is not recorded",
                'komptine company set --name "…" --username <you>',
            )
        )
    if settings["legal_form"] not in LEGAL_FORMS:
        found.append(
            Finding(
                "todo",
                "the legal form is not recorded (kap: SA/NV; app: SRL/BV, SC/CV, SNC/VOF,"
                " SComm/CommV — an SNC/VOF or SComm/CommV by its name, PP: sole proprietor)",
                "komptine company set --legal-form <app|kap|PP|SNC|SComm…> --username <you>",
            )
        )
    if not settings["vat_number"] and not settings["enterprise_number"]:
        found.append(
            Finding(
                "todo",
                "neither a VAT number nor an enterprise number is recorded",
                "komptine company set --vat-number BE… --username <you>",
            )
        )
    if not conn.execute("SELECT 1 FROM accounts LIMIT 1").fetchone():
        found.append(Finding("todo", "the chart of accounts is empty", "komptine accounts seed"))
    if not conn.execute("SELECT 1 FROM company_info WHERE key = 'own_entity_id'").fetchone():
        found.append(
            Finding(
                "todo",
                "the company's own entity is not set: transfers between its own accounts"
                " cannot be recognised",
                "komptine setup <slug> … (it completes what is missing)",
            )
        )
    missing = missing_for_exports(settings)
    if missing:
        keys = sorted({key for keys in missing.values() for key in keys})
        found.append(
            Finding(
                "check",
                f"{', '.join(missing)} need the address and contact: {', '.join(keys)}",
                "komptine company set --street … --postal-code … --city … --username <you>",
            )
        )
    if (
        settings["legal_form"] != "pp"
        and load_constitution_date(conn) is None
        and load_constituted_before(conn) is None
    ):
        found.append(
            Finding(
                "check",
                "the constitution date is not recorded (the advance-payment rules of a young"
                " company depend on it)",
                "komptine biztax set-constitution-date YYYY-MM-DD --basis … --username <you>",
            )
        )
    return found


def _prior_year(conn: Connection, year: int, *, books_only: bool) -> Step:
    """Step 02: the books continue from a year komptine keeps, or the opening is in place.

    Continuity counts only when komptine really keeps the previous year (:func:`_kept`): a
    few entries dated in December — the first statement of the year often starts there
    — are not last year's books, and the opening checks still apply.
    """
    from komptine.biztax import load_constitution_date

    exercise, start, _ = _exercise_span(conn, year)
    first = exercise[0]  # the exercise opens on 1 January of its first year
    end = exercise_end(conn, first)
    constituted = load_constitution_date(conn)
    if constituted is not None and constituted >= start:
        event = "the business started" if books_only else "the company was constituted"
        return _step(
            "02",
            [Finding("info", f"{event} on {constituted}: no previous year")],
            "not_applicable",
        )
    prior = first - 1
    kept = _kept(conn, prior, constituted)
    if kept in ("filed", "closed"):
        how = "closed" if kept == "closed" else "with its annual accounts filed"
        if kept == "filed" and _no_deposit(conn, prior):
            how = "with its annual accounts approved by the partners"
        return _step(
            "02", [Finding("info", f"the books continue from {prior}, {how} in {display_name()}")]
        )
    if kept == "open":
        if _handed_over(conn, prior):
            return _step(
                "02",
                [
                    Finding(
                        "check",
                        f"the books continue from {prior} in {display_name()}, which is not closed:"
                        " its"
                        f" closing balances, the opening of {first}, change until it is",
                        f"komptine doctor --year {prior}",
                    )
                ],
            )
        return _step(
            "02",
            [
                Finding(
                    "todo",
                    f"the books continue from {prior} in {display_name()}, whose year end is not"
                    f" finished: finish {prior} first — {first} opens on its closing"
                    " balances, so no opening entry is loaded for it",
                    f"komptine doctor --year {prior}",
                )
            ],
        )
    found = []
    _, prior_start, _ = _exercise_span(conn, prior)
    before = conn.execute(
        "SELECT COUNT(*) AS n, MIN(entry_date) AS first_day FROM journal_entries"
        " WHERE entry_date >= ? AND entry_date < ?",
        (prior_start, start),
    ).fetchone()
    if before["n"]:
        found.append(
            Finding(
                "todo",
                f"{before['n']} journal entr{'y' if before['n'] == 1 else 'ies'} dated before"
                f" {start} (the first on {before['first_day']}), but {display_name()} does not keep"
                f" {prior} from an opening of its own: if it keeps {prior}, put that opening"
                " in place first (its OUV entry, or the constitution date); if not, they are"
                f" part of {prior}'s closing balance and count twice once the opening of"
                f" {first} is loaded — remove them",
                f"komptine journal list --to {exercise_end(conn, prior)}",
            )
        )
    opening = [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM journal_entries WHERE journal_code = 'OUV'"
            " AND entry_date >= ? AND entry_date <= ?",
            (start, end),
        )
    ]
    if not opening and books_only:
        found.append(
            Finding(
                "todo",
                f"no opening entry (journal OUV) on {start}. Load the prior closing trial balance"
                f" or, if the business started in {first}, record its start date",
                f"komptine opening load opening.csv --date {start}",
            )
        )
    elif not opening:
        found.append(
            Finding(
                "todo",
                f"no opening entry (journal OUV) on {start}; a company constituted in {first}"
                " has none: record its constitution date",
                f"komptine opening load opening.csv --date {start} (written from last year's"
                " closing trial balance: a partnership that deposited nothing has no XBRL)"
                if _is_partnership(conn)
                else f"komptine opening draft <last year's XBRL> --output opening.csv, then"
                f" komptine opening load opening.csv --date {start}",
            )
        )
    else:
        marks = ",".join("?" * len(opening))
        lines = conn.execute(
            "SELECT account_code, debit, credit FROM journal_entry_lines"
            f" WHERE entry_id IN ({marks})",
            opening,
        ).fetchall()
        on_499 = sum(
            (
                Decimal(r["debit"]) - Decimal(r["credit"])
                for r in lines
                if r["account_code"] == "499"
            ),
            _ZERO,
        )
        if on_499:
            found.append(
                Finding(
                    "todo",
                    f"the opening entry leaves {on_499} on 499: it did not balance, the mapping"
                    " is wrong",
                    f"komptine report balance-sheet --date {start}",
                )
            )
        has_assets = any(
            r["account_code"][:2] in ("21", "22", "23", "24", "25", "26", "27")
            and not r["account_code"].endswith("9")
            and Decimal(r["debit"]) > Decimal(r["credit"])
            for r in lines
        )
        if has_assets and not conn.execute("SELECT 1 FROM fixed_assets LIMIT 1").fetchone():
            found.append(
                Finding(
                    "todo",
                    "the opening balance holds fixed assets (rubrics 21–27) but the register is"
                    " empty: this year's depreciation cannot be computed",
                    "komptine fa add --label … --asset-account … --cost … --life …",
                )
            )
    if books_only:
        return _step("02", found)
    # The N-1 column is the deposit's: a year that owes none (art. 3:9 CSA) imports none.
    comparatives = conn.execute(
        "SELECT 1 FROM bnb_filing_data WHERE year = ? AND section_key = 'prior_override'",
        (first,),
    ).fetchone()
    if not comparatives and not _no_deposit(conn, exercise[-1]):
        found.append(_no_comparatives(conn, prior, exercise[-1]))
    return _step("02", found)


def _no_comparatives(conn: Connection, prior: int, end_year: int) -> Finding:
    if _is_partnership(conn):
        return Finding(
            "check",
            f"no comparatives for {prior}: an SNC/VOF or SComm/CommV that owes no deposit of its"
            " annual accounts (art. 3:9 CSA) records that decision and needs none; one that"
            " deposits imports last year's filed accounts",
            f"komptine bnb set-no-deposit --year {end_year} --ground <small|natural-persons>"
            ' --basis "…" --username <you>',
        )
    return Finding(
        "check",
        f"no comparatives for {prior}: import last year's filed accounts",
        "komptine bnb import-prior <file>.xbrl --username <you> --dry-run",
    )


def _months(numbers: list[int]) -> str:
    names = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    return ", ".join(names[m - 1] for m in numbers)


def _ledger_balance(conn: Connection, code: str, until: str) -> Decimal:
    total = _ZERO
    for r in conn.execute(
        "SELECT jel.debit, jel.credit FROM journal_entry_lines jel"
        " JOIN journal_entries je ON je.id = jel.entry_id"
        " WHERE jel.account_code = ? AND je.entry_date <= ?",
        (code, until),
    ):
        total += Decimal(r["debit"]) - Decimal(r["credit"])
    return total


def _statement_months(conn: Connection, account: tuple[str, str], start: str, end: str) -> set[int]:
    """The months from ``start`` to ``end`` the account's imported statements cover, with
    movements or without (``bank_statements``).

    A statement lists every movement after its opening balance up to its closing date, so a
    month it covers had no movement it does not list: a quiet month, not a missing statement.
    Its opening date is the previous statement's closing date (CODA) and belongs to that
    statement; a statement that opens and closes on the same day covers that day.
    """
    iban, currency = account
    months: set[int] = set()
    for row in conn.execute(
        "SELECT opening_date, closing_date FROM bank_statements WHERE bank_account = ?"
        " AND currency = ? AND closing_date >= ? AND opening_date <= ?",
        (iban, currency, start, end),
    ):
        first = datetime.date.fromisoformat(row["opening_date"])
        last = datetime.date.fromisoformat(row["closing_date"])
        if last > first:
            first += datetime.timedelta(days=1)
        since, until = max(first.isoformat(), start), min(last.isoformat(), end)
        if since <= until:
            count = (int(until[:4]) - int(since[:4])) * 12 + int(until[5:7]) - int(since[5:7])
            months.update((int(since[5:7]) - 1 + i) % 12 + 1 for i in range(count + 1))
    return months


def _calendar_year(closing: Closing, year: int, month: int) -> int:
    """The calendar year ``month`` falls in within the exercise closing in ``year``."""
    return year if month <= closing.month else year - 1


def _bank(conn: Connection, year: int, today: datetime.date) -> list[Finding]:
    accounts = conn.execute(
        "SELECT iban, currency, account_code FROM bank_accounts ORDER BY account_code, iban"
    ).fetchall()
    if not accounts:
        return [
            Finding(
                "todo",
                "no bank account registered",
                'komptine bank add-account <IBAN> 550 --label "…"',
            )
        ]
    start, end = exercise_start(conn, year), exercise_end(conn, year)
    closing = load_closing(conn)
    # The months that are over, in the exercise's order: all of them once it has ended.
    first_of_month = today.replace(day=1).isoformat()
    in_order = [(closing.month + i) % 12 + 1 for i in range(12)]
    months_over = [
        month
        for month in in_order
        if f"{_calendar_year(closing, year, month)}-{month:02d}-01" < first_of_month
    ]
    named = str(year) if closing.is_calendar else f"of the year closing on {end}"
    found = []
    for acc in accounts:
        label = f"{acc['account_code']} {acc['iban']}"
        if acc["currency"] != "EUR":
            label += f" {acc['currency']}"
        command = f"komptine import bank <file> --bank-account {acc['iban']} --format <format>"
        dates = [
            r["tx_date"]
            for r in conn.execute(
                "SELECT tx_date FROM bank_transactions WHERE bank_account = ? AND currency = ?"
                " AND tx_date >= ? AND tx_date <= ?",
                (acc["iban"], acc["currency"], start, end),
            )
        ]
        # A month counts once a movement or a statement of it is in: a statement without
        # movements is a quiet month, not a missing one.
        seen = {int(d[5:7]) for d in dates}
        seen |= _statement_months(conn, (acc["iban"], acc["currency"]), start, end)
        if not seen:
            if months_over:
                found.append(Finding("todo", f"{label}: no movement imported for {year}", command))
            continue
        missing = [m for m in months_over if m not in seen]
        if missing:
            found.append(
                Finding(
                    "check",
                    f"{label}: no movement in {_months(missing)} {named} — a statement"
                    " missing, or a quiet month?",
                    command,
                )
            )
    if today.isoformat() > end:
        for code in sorted({a["account_code"] for a in accounts if a["currency"] == "EUR"}):
            balance = _ledger_balance(conn, code, end)
            found.append(
                Finding(
                    "info",
                    f"{code}: {balance:.2f} in {display_name()} on {end}, to compare with the"
                    " bank's"
                    " statement",
                    f"komptine report ledger {code} --from {start} --to {end}",
                )
            )
    return found


def _documents(conn: Connection, year: int) -> list[Finding]:
    from komptine.documents import list_unparsed_files

    start, end = exercise_start(conn, year), exercise_end(conn, year)
    found = []
    counts = {
        r["document_type"]: r["n"]
        for r in conn.execute(
            "SELECT document_type, COUNT(*) AS n FROM documents WHERE is_void = 0"
            " AND not_invoice_or_assimilated = 0 AND document_date >= ? AND document_date <= ?"
            " GROUP BY document_type",
            (start, end),
        )
    }
    purchases = sum(
        counts.get(kind, 0) for kind in ("purchase_invoice", "credit_note_purchase_reversal")
    )
    sales = sum(counts.get(kind, 0) for kind in ("sale_invoice", "credit_note_sale_reversal"))
    if purchases or sales:
        found.append(
            Finding("info", f"{purchases} purchase and {sales} sales document(s) dated {year}")
        )
    else:  # nothing read yet is work to do, never a step done
        found.append(
            Finding(
                "todo",
                f"no invoice or receipt dated {year} yet",
                "komptine doc ingest <folder> --plan",
            )
        )
    unread = list_unparsed_files(conn)
    if unread:
        found.append(
            Finding(
                "todo",
                f"{len(unread)} stored file(s) not read into a document yet",
                "read them and komptine doc record <batch.json>, or komptine doc ingest <folder>"
                " --read --max-usd <cap>",
            )
        )
        failed = {
            r["file_id"]
            for r in conn.execute("SELECT DISTINCT file_id FROM document_read_failures")
        }
        n_failed = sum(1 for f in unread if f["id"] in failed)
        if n_failed:
            found.append(
                Finding(
                    "todo",
                    f"{n_failed} of them failed a billed API reading, which --read never"
                    " repeats by itself",
                    "read them yourself and komptine doc record <batch.json>; or, with the"
                    " human's agreement, komptine doc ingest <folder> --read --retry-failed"
                    " --max-usd <cap> (billed again)",
                )
            )
    pending = conn.execute(
        "SELECT COUNT(*) AS n FROM documents WHERE is_void = 0 AND addressee_entity_id IS NULL"
        " AND document_date >= ? AND document_date <= ?",
        (start, end),
    ).fetchone()["n"]
    if pending:
        found.append(
            Finding(
                "todo",
                f"{pending} document(s) wait for their addressee to be confirmed",
                "dashboard /dashboard/documents/pending-addressee",
            )
        )
    off = _lines_not_adding_up(conn, start, end)
    if off:
        sample = ", ".join(off[:3])
        found.append(
            Finding(
                "check",
                f"{len(off)} document(s) whose VAT lines do not add up to their total"
                f" (e.g. {sample})",
            )
        )
    return found


def _lines_not_adding_up(conn: Connection, start: str, end: str) -> list[str]:
    """The documents whose lines (base + VAT) differ from their total by more than 0.02."""
    totals: dict[str, list[Decimal]] = {}
    for r in conn.execute(
        "SELECT d.id, d.amount_incl_vat, l.base_amount, l.vat_amount FROM documents d"
        " JOIN document_vat_lines l ON l.document_id = d.id"
        " WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0"
        " AND d.document_date >= ? AND d.document_date <= ?",
        (start, end),
    ):
        entry = totals.setdefault(r["id"], [Decimal(str(r["amount_incl_vat"])), _ZERO])
        entry[1] += Decimal(str(r["base_amount"])) + Decimal(str(r["vat_amount"]))
    return sorted(
        doc_id
        for doc_id, (total, lines) in totals.items()
        if abs(abs(total) - abs(lines)) > _LINE_TOLERANCE
    )


def _bookings(conn: Connection, year: int, coverage: dict) -> list[Finding]:
    found = []
    if not conn.execute(
        "SELECT 1 FROM bank_transactions WHERE tx_date >= ? AND tx_date <= ? LIMIT 1",
        (exercise_start(conn, year), exercise_end(conn, year)),
    ).fetchone():
        found.append(
            Finding(
                "todo",
                f"no bank movement of {year} to match and book yet",
                "import the statements first (step 03)",
            )
        )
    gaps = coverage["tx_gaps"]
    if gaps:
        found.append(
            Finding(
                "todo",
                f"{len(gaps)} booked movement(s) of {year} need a document and have none, or"
                " only part",
                "komptine match manual <bank_tx_id> <document_id>; a movement that never has one:"
                ' komptine bank set-doc-not-required <bank_tx_id> --reason "…" --username <you>',
            )
        )
    open_docs = coverage["doc_gaps"]
    if open_docs:
        found.append(
            Finding(
                "check",
                f"{len(open_docs)} document(s) of {year} linked to no payment or entry: match"
                " those that were paid; the unpaid ones are booked at year end (step 07)",
                "komptine report unmatched",
            )
        )
    return found


def _year_end(
    conn: Connection, year: int, coverage: dict, *, linked_conn: Connection | None, books_only: bool
) -> list[Finding]:
    from komptine.biztax import exercise_for_year, load_small_company, load_sme_rate
    from komptine.biztax_fillsheet import compute_fill_sheet
    from komptine.bnb import bnb_identification_status

    found = []
    exercise = exercise_for_year(conn, year)
    unpaid = _unpaid_at_closing(conn, year) if exercise[-1] == year else []
    if unpaid:
        later = sum(1 for doc in unpaid if doc.later_payments)
        paid_since = f" ({later} paid since, and counted in the next year)" if later else ""
        found.append(
            Finding(
                "todo",
                f"{len(unpaid)} invoice(s) of {year} unpaid on {load_closing(conn).end_label(year)}"
                " are not booked in the"
                f" year{paid_since}: book them on 400 / 440 at the closing date",
                f"komptine year-end unpaid --year {year}, then komptine year-end book-unpaid"
                f" --year {year} --username <you>",
            )
        )
    listed = {doc.document_id for doc in unpaid}
    open_docs = [gap for gap in coverage["doc_gaps"] if gap["id"] not in listed]
    if open_docs:
        found.append(
            Finding(
                "todo",
                f"{len(open_docs)} document(s) of {year} still linked to no payment or entry:"
                " match each to its payment, or book it by hand and link it",
                "komptine match auto, or POST /journal/entries then POST"
                " /journal/entries/{id}/link-document",
            )
        )
    if exercise[-1] != year:
        if books_only:
            return found
        found.append(
            Finding(
                "info",
                f"{year} is a stub year of the exercise {exercise[0]}–{exercise[-1]}: its tax"
                f" return and annual accounts are those of {exercise[-1]}",
            )
        )
        return found
    found += _year_end_answers(conn, year)
    if books_only:
        return found
    if load_sme_rate(conn, year) is None:
        found.append(
            Finding(
                "todo",
                "the reduced-rate decision (art. 215 CIR92) is not recorded",
                "PUT /biztax/filing-data/sme_rate",
            )
        )
    if load_small_company(conn, year) is None:
        found.append(
            Finding(
                "todo",
                "the small-company decision (art. 1:24 CSA) is not recorded",
                "PUT /biztax/filing-data/small_company",
            )
        )
    try:
        sheet = compute_fill_sheet(conn, year, linked_conn=linked_conn)
    except (ValueError, KomptineError) as exc:
        found.append(Finding("todo", f"the BizTax fill sheet cannot be computed: {exc}"))
    else:
        for blocker in sheet.blockers:
            found.append(
                Finding(
                    "todo",
                    f"BizTax fill sheet: {blocker}",
                    f"komptine export biztax-fill-sheet --year {year}",
                )
            )
    approved_without_deposit = _no_deposit_year_end(conn, year)
    if approved_without_deposit is not None:
        return found + approved_without_deposit
    legal_form = conn.execute("SELECT value FROM company_info WHERE key = 'legal_form'").fetchone()
    try:
        status = bnb_identification_status(
            conn, year, legal_form=legal_form["value"] if legal_form else "kap"
        )
    except ValueError as exc:
        found.append(
            Finding("todo", f"annual accounts: {exc}", f"komptine bnb status --year {year}")
        )
        return found
    # The general meeting approves the accounts after the handover: its date is no work
    # of step 07, and recording one before the meeting is held would be false.
    missing = [m for m in status.missing if m != "identification.approval_date"]
    if missing:
        found.append(
            Finding(
                "todo",
                f"annual accounts: {len(missing)} item(s) missing for the filing:"
                f" {', '.join(missing)}",
                f"komptine bnb status --year {year}, then komptine bnb identity set / bnb"
                " directors add",
            )
        )
        if _is_partnership(conn):
            found.append(
                Finding(
                    "info",
                    "annual accounts: those items are the deposit's. An SNC/VOF or SComm/CommV"
                    " that owes none (art. 3:9 CSA: a small one, or one whose partners with"
                    " unlimited liability are all natural persons) records that instead",
                    f"komptine bnb set-no-deposit --year {year} --ground <small|natural-persons>"
                    ' --basis "…" --username <you>',
                )
            )
    if len(missing) < len(status.missing):
        found.append(
            Finding(
                "info",
                "annual accounts: the general meeting's approval date is recorded once the"
                " meeting has approved them; until then the iXBRL"
                f" (/dashboard/export/annual-accounts.html?year={year}) shows them for the"
                " meeting, and the deposit's XBRL waits for the date",
                f"komptine bnb identity set --year {year} --approval-date YYYY-MM-DD"
                " --username <you>",
            )
        )
    return found


def _is_partnership(conn: Connection) -> bool:
    from komptine.company import is_partnership

    return is_partnership(conn)


def _no_deposit(conn: Connection, year: int) -> bool:
    """Whether ``year`` records that its annual accounts owe no deposit (art. 3:9 CSA)."""
    from komptine.bnb import load_no_deposit

    return load_no_deposit(conn, year) is not None


def _no_deposit_year_end(conn: Connection, year: int) -> list[Finding] | None:
    """The annual accounts' part of step 07 for a year that owes no deposit, or None.

    A partnership's recorded decision (``bnb.save_no_deposit``) takes the deposit's
    items out of the step: nothing asks for the XBRL export or its identification.
    What is left is the partners' approval, which comes after the handover like a
    general meeting's — information, never work of this step.
    """
    from komptine.bnb import load_no_deposit, no_deposit_contradiction
    from komptine.year_close import is_bnb_filed, no_deposit_approval

    decision = load_no_deposit(conn, year)
    if decision is None:
        return None
    found = []
    contradiction = no_deposit_contradiction(conn, year, decision.ground)
    if contradiction:
        found.append(
            Finding(
                "todo",
                f"annual accounts: {contradiction} — correct one of the two decisions",
                f"komptine bnb clear-no-deposit --year {year} --reason … --username <you>",
            )
        )
    approved_on = no_deposit_approval(conn, year)["approved_on"]
    why = f"no deposit with the National Bank is due (art. 3:9, {decision.limb} CSA)"
    if is_bnb_filed(conn, year):
        found.append(
            Finding(
                "info",
                f"annual accounts: {why}; approved by the partners on {approved_on}, recorded",
            )
        )
    elif approved_on:
        found.append(
            Finding(
                "info",
                f"annual accounts: {why}; approved by the partners on {approved_on} — once the"
                " year is closed, the Year End page records it (stage 1, « Record the"
                " approval »)",
            )
        )
    else:
        found.append(
            Finding(
                "info",
                f"annual accounts: {why}; the partners approve them within six months of the"
                " closing date (art. 3:1 CSA) — record the date once they have",
                f"komptine bnb identity set --year {year} --approval-date YYYY-MM-DD"
                " --username <you>",
            )
        )
    return found


def _unpaid_at_closing(conn: Connection, year: int) -> list:
    """The invoices unpaid at the closing date that no entry holds — of an open year only:
    a closed year takes no entry, so there is nothing to ask of it."""
    from komptine.open_items import unpaid_at_closing
    from komptine.year_close import is_year_closed

    if is_year_closed(conn, year):
        return []
    return unpaid_at_closing(conn, year)


def _year_end_answers(conn: Connection, year: int) -> list[Finding]:
    """The three questions of a closing date no document answers: the stock, the
    provisions, the customers who may not pay. Asked of an open year only."""
    from komptine import year_end
    from komptine.year_close import is_year_closed

    if is_year_closed(conn, year):
        return []
    found = []
    closing_day = load_closing(conn).end_label(year)
    if year_end.get_answer(conn, year, "stock") is None and year_end.stock_question_due(conn, year):
        found.append(
            Finding(
                "todo",
                f"the stock on {closing_day} is not recorded: the books show purchases of"
                " goods or a stock, ask the human for the inventory (or that there is none)",
                f"komptine year-end set-stock --year {year} --goods <value> --basis <text>"
                " --username <you>",
            )
        )
    if year_end.get_answer(conn, year, "provisions") is None:
        asked = (
            f"the provisions on {closing_day} are not recorded: ask the human which"
            " risks and charges call for one (a dispute, a warranty, a major repair), or"
            " that none does"
        )
        books_only = is_sole_proprietor(conn)
        if not books_only:
            asked += (
                ", and how each is taxed: exempt only for an obligation the company"
                " contracted or a legal one other than accounting law (art. 194 CIR92), never for"
                " a repair that is only planned"
            )
        command = f"komptine year-end set-provisions --year {year} --none --basis <text>"
        opening = None if books_only else year_end.provisions_opening(conn, year)
        if opening is not None:
            # A provision taxed when it was booked must not be taxed again: the first
            # answer says where the taxed reserve starts.
            asked += (
                f". The books open the exercise with provisions of {opening}: ask too how much"
                " of them was taxed when booked (the code 1009 of the last return filed; 0"
                " when they were exempt, form 204.3)"
            )
            command = (
                f"komptine year-end set-provisions --year {year} --file <file>"
                " --opening-taxed <amount> --opening-basis <text> --basis <text>"
            )
        found.append(Finding("todo", asked, command + " --username <you>"))
    doubtful = year_end.receivables_to_review(conn, year)
    if doubtful:
        found.append(
            Finding(
                "todo",
                f"{len(doubtful)} customer invoice(s) still open on {closing_day}, more than"
                f" {year_end.OVERDUE_DAYS} days after they fell due or already written down: ask"
                " the human what will not be paid, and record the answer for each (0 = nothing"
                " lost)",
                f"komptine year-end doubtful --year {year}, then komptine year-end write-down"
                f" <document_id> --year {year} --amount <amount> --reason <text> --username <you>",
            )
        )
    return found


def _tax_advice(conn: Connection, year: int) -> list[Finding]:
    from komptine.tax_advice import load_advice

    advice = load_advice(conn, year)
    if advice is not None:
        return [
            Finding("info", f"published by {advice.published_by} on {advice.published_at[:10]}")
        ]
    return [
        Finding(
            "todo",
            f"no tax advice published for {year}",
            f"komptine tax facts --year {year} --json, then komptine advice publish <file> --year"
            f" {year} --username <you>",
        )
    ]


def _vat(conn: Connection, year: int, today: datetime.date) -> tuple[Step, list[tuple[int, int]]]:
    """The VAT step, and the quarters (year, quarter) whose return is due within two weeks or
    overdue."""
    from komptine.company import FRANCHISE_VAT_REMINDER, load_company
    from komptine.vat_filing import filing_mode, quarters_overview

    company = load_company(conn)
    regime = company["vat_regime"]
    if regime == "franchise" and not company["vat_number"]:
        return _step("10", [Finding("todo", FRANCHISE_VAT_REMINDER)]), []
    if regime in ("franchise", "exempt"):
        return (
            _step(
                "10",
                [Finding("info", f"VAT regime {regime}: the company files no periodic return")],
                "not_applicable",
            ),
            [],
        )
    if not company["vat_number"]:
        return (
            _step("10", [Finding("info", "no VAT number recorded")], "not_applicable"),
            [],
        )
    mode = filing_mode(conn)
    if mode is None:
        who = {
            "monthly": (
                f"the company files monthly returns, which {display_name()} does not prepare"
            ),
            "mixed": f"the company deducts on a pro-rata, which {display_name()} does not prepare",
        }.get(regime, "an accountant files the VAT returns")
        return (
            _step(
                "10",
                [
                    Finding(
                        "check",
                        f"{who}: compare them with the books",
                        "komptine vat import-submission <file>, then komptine vat reconcile",
                    )
                ],
            ),
            [],
        )
    closing = load_closing(conn)
    # The returns follow the calendar: the quarters closing inside the exercise.
    found: list[Finding] = []
    quarters = closing.quarters_ending_in(year)
    for vat_year in sorted({y for y, _ in quarters}):
        own = [q for y, q in quarters if y == vat_year]
        found += _accountant_quarters(conn, vat_year, own, mode, today)
    urgent: list[tuple[int, int]] = []
    for q in quarters_overview(conn, today):
        label = f"{q.year}-Q{q.quarter}"
        command = f"komptine vat prepare --period {label}"
        if q.state in ("to_file", "blocked"):
            days = (datetime.date.fromisoformat(q.due_date) - today).days
            if days <= _VAT_URGENT_DAYS:
                urgent.append((q.year, q.quarter))
            when = f"overdue since {q.due_date}" if q.overdue else f"due by {q.due_date}"
            what = f"{q.blockers} blocker(s) to resolve" if q.state == "blocked" else "to export"
            found.append(
                Finding("todo", f"the {label} return is not filed ({when}): {what}", command)
            )
        elif q.state == "current":
            so_far = f"; {q.blockers} blocker(s) so far" if q.blockers else ""
            found.append(
                Finding("info", f"{label} is in progress, due by {q.due_date}{so_far}", command)
            )
    listing_year = year if closing.is_calendar else year - 1  # its 31 December is in the exercise
    if today.year > listing_year and mode.covers(listing_year, 4, "quarter"):
        found.append(
            Finding(
                "info",
                f"the {listing_year} client listing is due by {listing_year + 1}-03-31"
                f" ({display_name()} does not record it: say in decisions.md when it is filed)",
                f"komptine vat client-listing --year {listing_year}",
            )
        )
    return _step("10", found), urgent


def _quarter_has_statements(conn: Connection, year: int, quarter: int) -> bool:
    """Whether a bank statement of the quarter is imported: a movement dated in it, or a
    statement without movements whose dates reach into it."""
    start = f"{year}-{quarter * 3 - 2:02d}-01"
    end = f"{year}-{quarter * 3:02d}-31"  # compared as text: every day of the month is before
    return bool(
        conn.execute(
            "SELECT 1 FROM bank_transactions WHERE tx_date >= ? AND tx_date <= ? LIMIT 1",
            (start, end),
        ).fetchone()
        or conn.execute(
            "SELECT 1 FROM bank_statements WHERE opening_date <= ? AND closing_date >= ? LIMIT 1",
            (end, start),
        ).fetchone()
    )


def _accountant_quarters(
    conn: Connection, year: int, quarters: list[int], mode: FilingMode, today: datetime.date
) -> list[Finding]:
    """Those of ``year``'s ``quarters`` komptine does not prepare: the accountant filed them.

    Those before komptine's returns start, and those from the end of its filing on
    (``vat end-filing``). They are examined like the returns of a company whose
    accountant files them all: imported (``vat_submissions``, quarterly or, once the
    company files monthly, the quarter's three months), then compared with the books (the
    payment-linked computation of ``vat.reconciliation_summary``, the one
    ``komptine vat reconcile`` shows).
    """
    from komptine.vat import reconciliation_summary, submission_is_filed

    def over(q: int) -> bool:
        return today >= datetime.date(year + q // 4, q % 4 * 3 + 1, 1)

    ended = [q for q in quarters if not mode.covers(year, q, "quarter") and over(q)]
    if not ended:
        return []
    command = "komptine vat import-submission <file>, then komptine vat reconcile"
    imported: set[int] = set()
    months: set[int] = set()
    for r in conn.execute(
        "SELECT period_type, period, grid_data, submission_date FROM vat_submissions WHERE year = ?"
        " AND period_type IN ('quarter', 'month')",
        (year,),
    ):
        if submission_is_filed(r["grid_data"], submission_date=r["submission_date"]):
            (imported if r["period_type"] == "quarter" else months).add(r["period"])
    monthly = [q for q in ended if q not in imported and {3 * q - 2, 3 * q - 1, 3 * q} <= months]
    found = []
    missing = [q for q in ended if q not in imported and q not in monthly]
    before = [q for q in missing if (year, q) < mode.start]
    after = [q for q in missing if (year, q) >= mode.start]
    if before:
        found.append(
            Finding(
                "check",
                f"{', '.join(f'{year}-Q{q}' for q in before)}: filed by the accountant, before"
                f" {display_name()}'s returns (from {mode.start_label}), and not imported: import"
                " them to"
                " compare them with the books",
                command,
            )
        )
    if after:
        found.append(
            Finding(
                "check",
                f"{', '.join(f'{year}-Q{q}' for q in after)}: filed outside {display_name()} again,"
                " since"
                f" {display_name()}'s filing ended (from {mode.end_label}), and not imported:"
                " import them"
                " to compare them with the books",
                command,
            )
        )
    for q in monthly:
        found.append(
            Finding(
                "info",
                f"{year}-Q{q}: filed by the accountant month by month, imported: compare them"
                " with the books",
                "komptine vat reconcile",
            )
        )
    present = [q for q in ended if q in imported]
    if present:
        rows = {
            r.period: r
            for r in reconciliation_summary(conn, year_from=year, year_to=year)
            if r.year == year
        }
        for q in present:
            delta = rows[q].period_delta
            if delta:
                found.append(
                    Finding(
                        "check",
                        f"{year}-Q{q} as the accountant filed it differs from the books by"
                        f" {delta:.2f}: explain it or correct the books",
                        command,
                    )
                )
            else:
                found.append(
                    Finding("info", f"{year}-Q{q}: filed by the accountant, agrees with the books")
                )
    return found


def _audit_findings(conn: Connection, year: int) -> dict[str, list[Finding]]:
    """The audit's failures of ``year``, by playbook step.

    An error is a fact to change (``todo``): it holds ``next`` until it is fixed. A
    warning is to examine (``check``), except the two facts of ``_AUDIT_TODO``.
    """
    from komptine.audit import run_audit

    by_step: dict[str, list[Finding]] = {}
    for check in run_audit(conn, year).checks:
        if check.passed:
            continue
        other_years = check.years and str(year) not in check.years and "?" not in check.years
        if check.scope == "global" and other_years:
            continue  # it is another year's finding
        step = _AUDIT_STEP.get(check.key, "05" if check.scope == "annual" else "07")
        level = "todo" if check.key in _AUDIT_TODO or check.severity == "error" else "check"
        by_step.setdefault(step, []).append(
            Finding(
                level, f"audit {check.severity}: {check.name} — {check.details}", "komptine audit"
            )
        )
    return by_step


def _coverage(conn: Connection, year: int) -> dict:
    """The bank page's document coverage of ``year`` — the same derivation, never a copy."""
    from komptine.dashboard import _coverage_data

    return _coverage_data(conn, year)


def diagnose(
    conn: Connection,
    year: int,
    *,
    today: datetime.date,
    linked_conn: Connection | None,
) -> Diagnosis:
    """Where the books of ``year`` stand, step by step, and the step to work on now.

    ``linked_conn`` is the linked company's database for the BizTax fill sheet of step
    07 (``biztax_fillsheet.linked_company_connection``, as every fill sheet's caller
    opens it), or None.
    """
    from komptine.company import load_company

    settings = load_company(conn)
    books_only = settings["legal_form"] == "pp"
    audit = _audit_findings(conn, year)
    coverage = _coverage(conn, year)
    exercise, _, last_day = _exercise_span(conn, year)
    exercise_over = today.isoformat() > last_day
    year_over = today.isoformat() > exercise_end(conn, year)
    not_over = Finding("info", f"{year} is not over")
    digests: dict[str, str] = {}

    def fingerprint(step: str) -> str:
        """The digest a step's mark covers, read once, and only when a mark needs it."""
        if step not in digests:
            digests[step] = books_fingerprint(conn, year, step)
        return digests[step]

    def with_audit(number: str, findings: list[Finding]) -> Step:
        return _step(number, findings + audit.get(number, []))

    # Before the year is over its accounts' findings still show, without a status —
    # unless one is an error: that one is to fix now.
    early = audit.get("07", [])
    if year_over:
        year_end = with_audit(
            "07", _year_end(conn, year, coverage, linked_conn=linked_conn, books_only=books_only)
        )
    else:
        early_todo = any(f.level == "todo" for f in early)
        year_end = _step("07", [not_over, *early], "todo" if early_todo else "not_yet")
    if books_only:
        year_end.findings.append(
            Finding(
                "info",
                "Sole proprietor (books only). BNB annual accounts, BizTax, 275F and the"
                " CSA alarm bell are not applicable.",
            )
        )
        advice = _step(
            "08",
            [Finding("info", "Personal income tax (IPP/PB) is outside the scope of these books.")],
            "not_applicable",
        )
    elif not year_over:
        advice = _step("08", [not_over], "not_yet")
    elif exercise[-1] != year:
        advice = _step(
            "08",
            [Finding("info", f"the tax advice of the exercise is written for {exercise[-1]}")],
            "not_applicable",
        )
    else:
        advice = _step("08", _tax_advice(conn, year))
    steps = [
        with_audit("01", _setup(conn, settings)),
        _prior_year(conn, year, books_only=books_only),
        with_audit("03", _bank(conn, year, today)),
        with_audit("04", _documents(conn, year)),
        with_audit("05", _bookings(conn, year, coverage)),
        _manual(conn, year, "06", exercise, ready=exercise_over, fingerprint=fingerprint),
        year_end,
        advice,
        _manual(conn, year, "09", exercise, ready=exercise_over, fingerprint=fingerprint),
    ]
    vat, urgent = _vat(conn, year, today)
    steps.append(vat)
    status = {s.step: s.status for s in steps}
    # A return due soon or overdue comes first once there are books to prepare it from; an
    # empty past quarter (a new workspace whose VAT starts before today) waits for them.
    vat_first = bool(urgent) and (
        (status["01"] != "todo" and status["03"] != "todo")
        or any(_quarter_has_statements(conn, y, q) for y, q in urgent)
    )
    nxt = (
        "10" if vat_first else next((s.step for s in steps if s.status in ("todo", "manual")), None)
    )
    return Diagnosis(
        schema=SCHEMA,
        company=settings["name"],
        year=year,
        today=today.isoformat(),
        steps=steps,
        next=nxt,
        earlier_pending=_earliest_pending(conn, today, before=year),
    )


def _manual(
    conn: Connection,
    year: int,
    number: str,
    exercise: tuple[int, ...],
    *,
    ready: bool,
    fingerprint: Callable[[str], str],
) -> Step:
    """A judgment step: not yet, to do, done — or done over books that changed since."""
    command = f'komptine doctor done {number} --year {year} --note "…" --username <you>'
    if not ready:
        what = (
            f"{year} is not over"
            if len(exercise) == 1
            else (f"the exercise {_exercise_label(exercise)} is not over")
        )
        return _step(number, [Finding("info", what)], "not_yet")
    record = done_step(conn, year, number)
    if record is None:
        return _step(number, [Finding("info", _MANUAL_HINT[number], command)], "manual")
    when = record.done_at[:10]
    if record.books is None:
        stale = (
            f"marked done on {when} ({record.note}), before {display_name()} kept what a mark"
            " covers"
        )
    elif record.books != fingerprint(number) and not (
        # A review marked before it covered the books alone keeps the handover's digest.
        number == "06" and record.books == fingerprint("09")
    ):
        what = "the books" if number == "06" else "the books or the year's tax data"
        stale = f"{what} changed since it was marked done on {when} ({record.note})"
    else:
        return _step(
            number,
            [Finding("info", f"done by {record.done_by} on {when}: {record.note}")],
            "done",
        )
    return _step(number, [Finding("todo", f"{stale}: {_STALE_HINT[number]}", command)], "manual")


def default_year(conn: Connection, today: datetime.date) -> int:
    """The year ``komptine doctor`` diagnoses when it is given none.

    First the earliest year whose year end is pending (:func:`_earliest_pending`): komptine
    keeps its books, its exercise is over, and it is neither closed nor handed over. Its
    year end comes before the next year's work, so the compass never moves on while it
    waits. Otherwise :func:`busiest_open_year`.
    """
    current = load_closing(conn).year_of(today.isoformat())
    pending = _earliest_pending(conn, today, before=current)
    if pending is not None:
        return pending
    return busiest_open_year(conn, today)


def busiest_open_year(conn: Connection, today: datetime.date) -> int:
    """The open year with the most bank movements: the year the dashboard opens on.

    The first statement of the next year is imported too (it holds the last movements
    of the year), so the latest year with data is not it. Without any movement, the open
    year with the most documents; without any document either, the current year for a
    company constituted in it, else the previous one. Two queries, and no playbook rule:
    a company whose books komptine keeps without the playbook (no handover marks) opens on
    the year it works in, not on an old year never closed in komptine.
    """
    from komptine.biztax import load_constitution_date

    closed = {
        r["year"]
        for r in conn.execute("SELECT year FROM year_snapshots WHERE superseded_at IS NULL")
    }
    closing = load_closing(conn)
    current = closing.year_of(today.isoformat())
    # Bank movements first: they define the year; without any, the documents.
    for query in (
        f"SELECT {closing.sql_year('tx_date')} AS y, COUNT(*) AS n FROM bank_transactions"
        " GROUP BY y",
        f"SELECT {closing.sql_year('document_date')} AS y, COUNT(*) AS n FROM documents"
        " WHERE is_void = 0 GROUP BY y",
    ):
        counts = {
            int(r["y"]): r["n"]
            for r in conn.execute(query)
            if r["y"] and int(r["y"]) not in closed and int(r["y"]) <= current
        }
        if counts:
            return max(counts, key=lambda y: (counts[y], -y))  # a tie goes to the earlier year
    constituted = load_constitution_date(conn)
    if constituted is not None and closing.year_of(constituted) == current:
        return current
    return current - 1


def diagnosis_text(diagnosis: Diagnosis) -> str:
    """The diagnosis as lines for the terminal."""
    marks = {"todo": "!", "check": "?", "info": "·"}
    lines = [
        f"komptine doctor · {diagnosis.company or '(no name)'} · {diagnosis.year}"
        f" (today {diagnosis.today})"
    ]
    for step in diagnosis.steps:
        lines.append(f"  {step.step} {step.status.replace('_', ' '):<14} {step.title}")
        for finding in step.findings:
            lines.append(f"       {marks[finding.level]} {finding.message}")
            if finding.command:
                lines.append(f"         {finding.command}")
    earlier = diagnosis.earlier_pending
    if earlier is not None:
        lines.append(
            f"First: the year end of {earlier} is not finished — komptine doctor --year {earlier}."
        )
    if diagnosis.next is None and earlier is not None:
        lines.append(f"Nothing else to do for {diagnosis.year} until then.")
    elif diagnosis.next is None and any(s.status == "not_yet" for s in diagnosis.steps):
        lines.append(f"Up to date: the year-end steps wait for the end of {diagnosis.year}.")
    elif diagnosis.next is None:
        lines.append(f"Nothing left for {diagnosis.year}.")
    else:
        step = next(s for s in diagnosis.steps if s.step == diagnosis.next)
        lines.append(f"Next: {step.step} {step.title} — {step.playbook}")
    lines.append(
        "Run the komptine commands through `compta <slug>` (with uv, from the"
        f" {display_name()} checkout: `uv run compta <slug>`)."
    )
    return "\n".join(lines) + "\n"
