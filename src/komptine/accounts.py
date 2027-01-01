"""Chart of accounts CRUD and fiscal period management."""

from __future__ import annotations

import csv
import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import chain
from pathlib import Path

from komptine.db import Connection, IntegrityError, Row, shipped_path
from komptine.locked_years import FILED_PROVISION_WAY_OUT, holds

logger = logging.getLogger("komptine.accounts")


@dataclass(frozen=True)
class Account:
    """A PCMN chart of accounts entry."""

    code: str
    label: str
    account_type: str
    parent_code: str | None
    is_active: bool


def _row_to_account(row: Row) -> Account:
    """Convert a database row to an Account."""
    return Account(
        code=row["code"],
        label=row["label"],
        account_type=row["account_type"],
        parent_code=row["parent_code"],
        is_active=bool(row["is_active"]),
    )


# --- Chart of Accounts ---

# Balance-sheet accounts that still need a document. A customer's advance on an
# order (46) makes the VAT chargeable on receipt and calls for an advance invoice
# (art. 17 §1 and 22 CTVA; the invoice, art. 53 §2 CTVA), and komptine reads that
# invoice like a sale's: the receipt booked on 460 with its invoice declares the
# output VAT (54) and leaves the net advance on 460. Exempt, the receipt read N/A,
# its invoice was never asked for, and an invoice linked to it tripped the audit
# check "N/A transactions with VAT effects".
DOC_REQUIRED_BALANCE_SHEET_PREFIXES = ("46",)

# Account-code prefixes whose bank transactions never carry a per-payment
# supporting document, so their doc status is always "N/A".  Class 62 (staff
# costs — net wages, social secretariat/ONSS, précompte professionnel) is documented at
# the aggregate level via the wage-redistribution mechanism, not by attaching
# an invoice to each payroll payment.  Read-time only; the accounts table's
# doc_required flag is left untouched.
DOC_EXEMPT_PREFIXES = ("62",)


# --- Chart rules shared by every surface ---

#: Classes 69 and 79 are the appropriation of the result (affectations et
#: prélèvements): they move the year's result into the apport, the reserves,
#: the carried-forward result or a debt (dividends, tantièmes), and are not
#: part of the result. The P&L, the fiscal base and the BNB 9904/9905 leave
#: them out; section 5 of the annual accounts and the balance sheet read them.
APPROPRIATION_PREFIXES = ("69", "79")

#: Appropriation accounts whose counterpart leaves the results equity (13/14)
#: for the apport (691) or a debt (694–697), or enters it from the apport
#: (791) or from the partners (794). The others (690, 692x, 693, 790, 792,
#: 793) move an amount inside 13/14 and are booked against 13x/14x directly.
APPROPRIATION_OUTFLOW_PREFIXES = ("691", "694", "695", "696", "697")
APPROPRIATION_INFLOW_PREFIXES = ("791", "794")


def is_appropriation_account(code: str) -> bool:
    """Whether ``code`` appropriates the result (classes 69/79) instead of forming it."""
    return code.startswith(APPROPRIATION_PREFIXES)


def is_contra_account(code: str) -> bool:
    """Whether ``code`` is a contra account: a CREDIT is its natural balance on the asset side.

    The PCMN records depreciation, write-downs (amortissements / réductions de
    valeur actés) and uncalled amounts (montants non appelés) on sub-accounts
    of the asset they reduce. Such an account belongs netted under its asset:
    the wrong-side rule never moves it to the liabilities, and a debit on it is
    a disposal or a reversal, never an acquisition.

    - classes 20–27: the ``<asset>9`` accounts. Third digit 9 (``229`` in the
      older 2x9 charts), fourth digit 9 (``2409``, an Exact-style ``241900``)
      or last digit 9 (``24009``, the contra
      :func:`komptine.fixed_assets.depreciation_accounts_for` derives for a
      four-digit asset);
    - classes 28–29: fourth digit 9 (``2809``, ``2819`` … ``2909``, ``2919``),
      and for participations and shares (280, 282, 284) fourth digit 1
      (``2801``, ``2821``, ``2841``: montants non appelés);
    - classes 30–37, 40 and 41: third digit 9 (``309`` … ``379``, ``409``, ``419``).

    Class 5 is not covered: komptine's charts use no 519/529/539/559 write-down,
    and a bank account numbered ``5509`` is not one. :func:`contra_account_sql`
    is the same rule in SQL.
    """
    if len(code) < 3:
        return False
    cls = code[:2]
    if "20" <= cls <= "27":
        return code[2] == "9" or (len(code) >= 4 and (code[3] == "9" or code[-1] == "9"))
    if cls in ("28", "29"):
        if len(code) < 4:
            return False
        return code[3] == "9" or (cls == "28" and code[2] in "024" and code[3] == "1")
    if "30" <= cls <= "37" or cls in ("40", "41"):
        return code[2] == "9"
    return False


def contra_account_sql(column: str) -> str:
    """:func:`is_contra_account` as a SQL boolean expression over ``column``."""
    c = column
    cls = f"substr({c}, 1, 2)"
    return (
        "("
        f"({cls} BETWEEN '20' AND '27' AND (substr({c}, 3, 1) = '9' OR (length({c}) >= 4 "
        f"AND (substr({c}, 4, 1) = '9' OR substr({c}, -1, 1) = '9'))))"
        f" OR ({cls} IN ('28', '29') AND length({c}) >= 4 AND (substr({c}, 4, 1) = '9' "
        f"OR ({cls} = '28' AND substr({c}, 3, 1) IN ('0', '2', '4') "
        f"AND substr({c}, 4, 1) = '1')))"
        f" OR (({cls} BETWEEN '30' AND '37' OR {cls} IN ('40', '41')) "
        f"AND substr({c}, 3, 1) = '9')"
        ")"
    )


def depreciable_asset_sql(column: str) -> str:
    """SQL: ``column`` is a depreciable fixed-asset account (classes 20–27), not a contra.

    Class 28 (financial fixed assets) is never depreciated and never enters the
    register; class 29 is receivables.
    """
    return (
        f"substr({column}, 1, 2) IN ('20', '21', '22', '23', '24', '25', '26', '27') "
        f"AND NOT {contra_account_sql(column)}"
    )


def default_doc_required(code: str) -> int:
    """Default ``doc_required`` flag for a newly created account.

    Balance-sheet accounts in classes 1, 3, 4 and 5 settle already-documented
    payables/receivables, tax payments, internal transfers, loan principals,
    etc. — they need no supporting document, except the advances received on
    orders (46, :data:`DOC_REQUIRED_BALANCE_SHEET_PREFIXES`).  Class 2 (fixed
    assets) is excluded: the invoice is required for the VAT breakdown and net
    amount in the asset register.  Every P&L account needs one: a company whose
    payments on an account carry no pièce records that with
    :func:`set_doc_required`, audited (class 62 staff costs read N/A at read time
    whatever the flag, :data:`DOC_EXEMPT_PREFIXES`).  The default of every account
    :func:`seed_accounts` inserts and :func:`add_account` creates, as migrations
    074/078 set it on the databases of their time.
    """
    if code.startswith(DOC_REQUIRED_BALANCE_SHEET_PREFIXES):
        return 1
    if code and code[0] in {"1", "3", "4", "5"}:
        return 0
    return 1


#: The default chart ``komptine accounts seed`` and ``POST /accounts/seed`` load.
BUNDLED_PCMN_CSV = shipped_path("data", "pcmn_accounts.csv")
SOLE_PROPRIETOR_ACCOUNT = "109"

#: Labels an earlier bundled chart gave a code whose PCMN meaning differs from
#: the one the bundled chart now carries.
#: Seeding skips an existing code, so a database seeded with an earlier chart
#: keeps these rows, and a re-seed adds the new codes beside them (691 and 6920
#: both «à la réserve légale»). Pure rewordings (47, 694, 77) are not listed.
SUPERSEDED_SEED_LABELS: dict[str, str] = {
    "160": "Provisions pour risques et charges",
    "28": "Amortissements sur immobilisations",
    "2800": "Amort. frais d'établissement (-)",
    "2809": "Amort. immobilisations incorporelles (-)",
    "2810": "Amort. constructions (-)",
    "2811": "Amort. installations machines (-)",
    "2812": "Amort. mobilier et matériel roulant (-)",
    "34": "Stocks en cours de fabrication",
    "340": "Stocks en cours de fabrication",
    "349": "Réductions de valeur stocks (-)",
    "420": "Emprunts échéant dans l'année",
    "470": "Dividendes et tantièmes",
    "471": "Dividendes exercice précédent",
    "472": "Tantièmes exercice précédent",
    "6309": "Dotation amort. immobilisations en leasing",
    "6340": "Dotation réductions de valeur stocks",
    "6341": "Dotation réductions de valeur créances commerciales",
    # The non-recurring accounts as an earlier chart numbered them: the legal chart
    # reads 661 as write-downs on financial fixed assets, 662 as provisions and 663 as
    # losses on disposal of fixed assets (the fines of the earlier 663 are on 6640);
    # 761, 762 and 763 mirror them. 66, 660, 76 and 760 only changed their wording.
    "661": "Moins-values sur réalisations d'immobilisations",
    "662": "Autres charges exceptionnelles",
    "663": "Pénalités et amendes exceptionnelles",
    "673": "Impôts différés",
    "680": "Transferts aux réserves immunisées",
    "689": "Transfert aux impôts différés",
    "691": "Dotation à la réserve légale",
    "692": "Dotation aux autres réserves",
    "696": "Autres allocataires",
    "697": "Tantièmes",
    "706": "Remises ristournes et rabais accordés (-)",
    "708": "Produits accessoires",
    "715": "Variations des immobilisations produites",
    "761": "Plus-values sur réalisations d'immobilisations",
    "762": "Autres produits exceptionnels",
    "763": "Produits exceptionnels divers",
    "771": "Impôts étrangers - régularisations",
    "773": "Reprises de provisions fiscales",
    "780": "Transferts des réserves immunisées",
    "789": "Transfert des impôts différés",
    "791": "Prélèvements sur les réserves",
    "792": "Prélèvements sur les fonds propres",
}


@dataclass(frozen=True)
class StaleSeedLabel:
    """An account still labelled as an earlier bundled chart seeded it."""

    code: str
    label: str  # the superseded seed label the database still carries
    seeded_label: str | None  # what the bundled chart seeds for the code now; None = not seeded


def bundled_chart_labels() -> dict[str, str]:
    """``{code: label}`` of the bundled chart CSV."""
    with open(BUNDLED_PCMN_CSV, encoding="utf-8", newline="") as f:
        return {row["code"].strip(): row["label"].strip() for row in csv.DictReader(f)}


def superseded_seed_labels(conn: Connection) -> list[StaleSeedLabel]:
    """Accounts whose label is a superseded seed label (:data:`SUPERSEDED_SEED_LABELS`).

    Read-only: komptine never relabels an existing account (a label is the
    company's own wording, and an account with postings keeps what its
    postings meant). This only names them, so an existing company learns that
    the code means something else in the PCMN and in the bundled chart.
    """
    codes = sorted(SUPERSEDED_SEED_LABELS)
    ph = ",".join("?" for _ in codes)
    rows = conn.execute(
        f"SELECT code, label FROM accounts WHERE code IN ({ph}) ORDER BY code", codes
    ).fetchall()
    stale = [r for r in rows if (r["label"] or "").strip() == SUPERSEDED_SEED_LABELS[r["code"]]]
    if not stale:
        return []
    seeded = bundled_chart_labels()
    return [StaleSeedLabel(r["code"], r["label"], seeded.get(r["code"])) for r in stale]


def describe_stale_seed_label(stale: StaleSeedLabel) -> str:
    """One line naming a stale seed label and what the bundled chart gives the code."""
    if stale.seeded_label is None:
        now = "not in the chart"
    else:
        now = f"in the chart: «{stale.seeded_label}»"
    return f"{stale.code} «{stale.label}» ({now})"


def seed_accounts(conn: Connection, csv_path: Path) -> tuple[int, int]:
    """Load accounts from a CSV file: insert the missing codes, skip the others.

    Returns (inserted_count, skipped_count). A new account gets its default
    ``doc_required`` (:func:`default_doc_required`). An existing account is
    never changed: its label and its ``doc_required`` stay as they are, so a
    re-seed — the way an existing company gets the accounts the chart adds —
    keeps every policy the company set (``set_doc_required``). A database
    seeded with an earlier chart keeps the labels of codes whose meaning
    differs in the current chart, and those are logged as a warning
    (:func:`superseded_seed_labels`; the CLI and the API list them).
    """
    from komptine.company import is_sole_proprietor

    # A convention for personal movements in a PP workspace. As with all codes in
    # the bundled chart, an existing account (including its label) wins on reseed.
    extra = []
    if Path(csv_path) == BUNDLED_PCMN_CSV and is_sole_proprietor(conn):
        extra.append(
            {
                "code": SOLE_PROPRIETOR_ACCOUNT,
                "label": "Compte de l'exploitant",
                "account_type": "equity",
                "parent_code": "10",
            }
        )
    inserted = 0
    skipped = 0
    with open(csv_path, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in chain(reader, extra):
            code = row["code"].strip()
            label = row["label"].strip()
            account_type = row["account_type"].strip()
            parent_code = row.get("parent_code", "").strip() or None

            try:
                conn.execute(
                    "INSERT INTO accounts (code, label, account_type, parent_code, doc_required) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (code, label, account_type, parent_code, default_doc_required(code)),
                )
                inserted += 1
            except IntegrityError:
                skipped += 1
    conn.commit()
    stale = superseded_seed_labels(conn)
    if stale:
        logger.warning(
            "seed_accounts: %d account(s) keep a superseded seed label — the code means "
            "something else now; relabel them (or check their postings): %s",
            len(stale),
            "; ".join(describe_stale_seed_label(s) for s in stale),
        )
    return inserted, skipped


@dataclass(frozen=True)
class DocExemptInfo:
    """Accounts exempt from document requirement (doc_required = 0)."""

    codes: frozenset[str]

    def is_exempt(self, account_code: str | None, entity_id: int | None) -> bool:
        """Check if a bank tx booked to account_code is doc-exempt.

        Exempt when the booked account has ``doc_required = 0`` OR its code
        starts with a :data:`DOC_EXEMPT_PREFIXES` prefix (e.g. class 62 staff
        costs, documented via wage redistribution rather than per-payment).
        """
        if not account_code:
            return False
        if account_code in self.codes:
            return True
        return account_code.startswith(DOC_EXEMPT_PREFIXES)


def get_doc_exempt_info(conn: Connection) -> DocExemptInfo:
    codes = frozenset(
        r["code"]
        for r in conn.execute("SELECT code FROM accounts WHERE doc_required = 0").fetchall()
    )
    return DocExemptInfo(codes=codes)


def add_account(
    conn: Connection,
    code: str,
    label: str,
    account_type: str,
    parent_code: str | None = None,
) -> Account:
    """Add a single account to the chart of accounts."""
    from komptine.exceptions import ValidationError

    valid_types = ("asset", "liability", "equity", "income", "expense")
    if account_type not in valid_types:
        msg = f"Invalid account_type: {account_type!r}. Must be one of {valid_types}"
        raise ValidationError(msg)

    try:
        conn.execute(
            "INSERT INTO accounts (code, label, account_type, parent_code, doc_required) "
            "VALUES (?, ?, ?, ?, ?)",
            (code, label, account_type, parent_code, default_doc_required(code)),
        )
        conn.commit()
    except IntegrityError as e:
        from komptine.exceptions import DuplicateImportError

        raise DuplicateImportError(f"Account {code}") from e

    return Account(
        code=code, label=label, account_type=account_type, parent_code=parent_code, is_active=True
    )


def get_account(conn: Connection, code: str) -> Account | None:
    """Get an account by code, or None if not found."""
    row = conn.execute(
        "SELECT code, label, account_type, parent_code, is_active FROM accounts WHERE code = ?",
        (code,),
    ).fetchone()
    if row is None:
        return None
    return _row_to_account(row)


def list_accounts(
    conn: Connection,
    active_only: bool = True,
) -> list[Account]:
    """List all accounts, optionally filtered to active only."""
    if active_only:
        rows = conn.execute(
            "SELECT code, label, account_type, parent_code, is_active "
            "FROM accounts WHERE is_active = 1 ORDER BY code"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT code, label, account_type, parent_code, is_active FROM accounts ORDER BY code"
        ).fetchall()
    return [_row_to_account(r) for r in rows]


def _check_vat_decision_dependencies(
    conn: Connection, code: str, start: str, rate: Decimal
) -> None:
    """A later invoice can feed a locked acquisition, posting or booked VAT loss."""
    from komptine.exceptions import ValidationError
    from komptine.exercise import exercise_end
    from komptine.fixed_assets import _allocated_document_vat
    from komptine.journal import expansion_document_shares
    from komptine.vat import (
        DEDUCTION_WINDOW_YEARS,
        has_dated_vat_decision,
        load_company_vat_policy,
        load_vat_deductibility_overrides,
        resolve_vat_deductibility,
    )

    # A decision ends the day before the next one on this account. Only annual
    # locks freeze postings and depreciation. A filed VAT quarter alone does not.
    year, end, written_off = conn.execute(
        "SELECT (SELECT MAX(year) FROM ("
        " SELECT year FROM year_snapshots WHERE superseded_at IS NULL UNION ALL"
        " SELECT year FROM annual_filings WHERE bnb_filed_at IS NOT NULL"
        " OR biztax_filed_at IS NOT NULL)),"
        " COALESCE(date(MIN(effective_from), '-1 day'), '9999-12-31'),"
        " EXISTS(SELECT 1 FROM vat_write_offs)"
        " FROM account_vat_deductibility_periods WHERE account_code=? AND effective_from>?",
        (code, start),
    ).fetchone()
    if not year and not written_off:
        return
    overrides = load_vat_deductibility_overrides(conn)
    # The first dated decision on a capped account also brings the undeducted
    # VAT of a reverse charge into the cost, even at the same percentage.
    if resolve_vat_deductibility(code, overrides, on_date=start) == rate and (
        rate == 1 or has_dated_vat_decision(code, overrides, start)
    ):
        return
    cutoff = exercise_end(conn, year) if year else ""
    if year and code.startswith("2"):
        ids = [
            row[0]
            for row in conn.execute(
                "SELECT bank_transaction_id FROM fixed_assets WHERE asset_account=?"
                " AND is_void=0 AND acquisition_date<=? AND bank_transaction_id IS NOT NULL"
                " AND recoverable_vat_override IS NULL",
                (code, cutoff),
            ).fetchall()
        ]
        if any(start <= day <= end for _, _, day, _ in _allocated_document_vat(conn, ids)):
            raise ValidationError(f"Account {code} affects a fixed asset locked through {year}")

    # The implied branch uses the payment date, already covered by the cutoff.
    # Follow the two other paths at their own recognition dates. A split payment
    # holds only the accounts to which this invoice actually contributes.
    rows = conn.execute(
        "WITH entries AS (SELECT j.id, j.entry_date, j.bank_transaction_id"
        " FROM journal_entries j JOIN journal_entry_lines l ON l.entry_id=j.id"
        " WHERE l.account_code=? AND j.journal_code<>'OUV'),"
        " links(entry_id, posted, doc, day) AS ("
        " SELECT j.id,j.entry_date,a.document_id,d.document_date FROM entries j"
        " JOIN allocations a ON a.bank_transaction_id=j.bank_transaction_id"
        " JOIN documents d ON d.id=a.document_id UNION ALL"
        " SELECT j.id,j.entry_date,e.document_id,e.vat_date FROM entries j"
        " JOIN entry_document_links e ON e.entry_id=j.id)"
        " SELECT DISTINCT l.entry_id,l.doc,l.day,w.expiry_year FROM links l"
        " JOIN documents d ON d.id=l.doc AND d.is_void=0"
        " LEFT JOIN vat_write_offs w ON w.expiry_year=CAST(substr(d.document_date,1,4) AS INT)+?"
        " AND (json_array_length(w.breakdown_json)=0 OR EXISTS"
        " (SELECT 1 FROM json_each(w.breakdown_json) i"
        " WHERE json_extract(i.value,'$.document_id')=l.doc))"
        " WHERE l.day BETWEEN ? AND ? AND (l.posted<=? OR w.id IS NOT NULL)"
        " AND d.document_type IN ('purchase_invoice','credit_note_purchase_reversal')"
        " AND EXISTS (SELECT 1 FROM document_vat_lines v WHERE v.document_id=l.doc"
        " AND (CAST(v.vat_amount AS NUMERIC)<>0 OR v.vat_grid_code IN ('86','87','88')))",
        (code, DEDUCTION_WINDOW_YEARS, start, end, cutoff),
    ).fetchall()
    if not rows:
        return
    shares = (
        expansion_document_shares(
            conn, {r["entry_id"] for r in rows}, owner_account=SOLE_PROPRIETOR_ACCOUNT
        )
        if code == SOLE_PROPRIETOR_ACCOUNT
        else expansion_document_shares(conn, {r["entry_id"] for r in rows})
    )
    policy = load_company_vat_policy(conn)
    for row in rows:
        parts = shares.get((row["entry_id"], row["doc"]), ())
        if not policy.deductible_on(row["day"]) or (parts and not any(a == code for _, a in parts)):
            continue
        # Older bookings may have no expandable bank leg. The write-off still
        # rests on the expense line linked to the document in that case.
        if row["expiry_year"]:
            raise ValidationError(
                f"Account {code} affects the VAT write-off for {row['expiry_year']}. "
                "Delete the write-off first or choose a later date."
            )
        if parts:
            raise ValidationError(f"Account {code} affects a journal entry locked through {year}")


@holds("Changing this account's income deduction", filed_way_out=FILED_PROVISION_WAY_OUT)
def set_income_deductibility(
    conn: Connection, account_code: str, rate: Decimal, note: str | None
) -> None:
    """Record the share of an account's charges the corporate tax deducts.

    The override has no date: the tax of every year reads it, so one that would
    change the provision of a closed or BNB-filed year is refused
    (``locked_years.hold``). The caller commits.
    """
    conn.execute(
        "INSERT INTO account_income_deductibility (account_code, rate, note) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT(account_code) DO UPDATE SET "
        "rate = excluded.rate, note = excluded.note, "
        "updated_at = datetime('now')",
        (account_code, str(rate), note),
    )


def set_vat_deductibility(
    conn: Connection,
    account_code: str,
    rate: Decimal,
    *,
    effective_from: str,
    basis: str,
    username: str,
) -> bool:
    """Record the deductible share of a purchase account's input VAT from a date.

    An earlier undated decision remains the baseline. A correction at the same
    date replaces just that decision, with both versions in the audit trail.
    Return False if the recorded rate and basis already match.
    """
    from komptine.audit import log_audit, require_audit_identity
    from komptine.company import _latest_locked_vat_date
    from komptine.exceptions import ValidationError
    from komptine.vat import is_vat_capped

    username, basis = require_audit_identity(
        "set_vat_deductibility", username=username, reason=basis
    )
    if not isinstance(rate, Decimal) or not rate.is_finite() or not 0 <= rate <= 1:
        raise ValidationError("VAT deduction rate must be a finite number between 0 and 1")
    try:
        if date.fromisoformat(effective_from).isoformat() != effective_from:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ValidationError("effective_from must be a calendar date in YYYY-MM-DD") from exc

    # Check locks and write the decision and audit entry in one transaction,
    # preserving any work the caller already has in progress.
    conn.execute("SAVEPOINT account_vat_decision")
    try:
        if get_account(conn, account_code) is None:
            raise ValidationError(f"Unknown account {account_code}")
        if not account_code.startswith(("2", "6")) and not is_vat_capped(account_code):
            raise ValidationError(f"Account {account_code} is not a purchase account")
        locked_through = _latest_locked_vat_date(conn)
        if locked_through and effective_from <= locked_through:
            raise ValidationError(f"VAT is locked through {locked_through}. Choose a later date.")
        previous = conn.execute(
            "SELECT rate, basis FROM account_vat_deductibility_periods "
            "WHERE account_code = ? AND effective_from = ?",
            (account_code, effective_from),
        ).fetchone()
        if previous and Decimal(previous["rate"]) == rate and previous["basis"] == basis:
            return False
        _check_vat_decision_dependencies(conn, account_code, effective_from, rate)
        conn.execute(
            "INSERT INTO account_vat_deductibility_periods "
            "(account_code, effective_from, rate, basis, username) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(account_code, effective_from) DO UPDATE SET "
            "rate = excluded.rate, basis = excluded.basis, username = excluded.username, "
            "updated_at = datetime('now')",
            (account_code, effective_from, str(rate), basis, username),
        )
        log_audit(
            conn,
            username,
            "update" if previous else "create",
            "account_vat_deductibility",
            account_code,
            {
                "effective_from": effective_from,
                "rate": {"old": previous["rate"] if previous else None, "new": str(rate)},
                "basis": {"old": previous["basis"] if previous else None, "new": basis},
            },
        )
    except BaseException:
        conn.execute("ROLLBACK TO account_vat_decision")
        raise
    finally:
        conn.execute("RELEASE account_vat_decision")
    return True


def set_doc_required(
    conn: Connection, code: str, *, value: bool, username: str, reason: str
) -> bool:
    """Set an account's ``doc_required`` flag, audited with who and why.

    The flag decides whether bank transactions booked to this account need a
    supporting document, or read ``N/A`` on the coverage page (see
    :class:`DocExemptInfo`). It is a *documentation policy* per account, not a
    financial figure: no report reads it, so flipping it moves nothing in the
    ledger, the VAT return or the annual accounts — it only changes which
    payments are presented as gaps.

    Exempting an account that does receive per-payment invoices hides a whole
    family of documented payments behind ``N/A``, which is what the
    "N/A transactions with VAT effects" audit check flags: a payment driving
    input or output VAT normally has a pièce, so declaring it undocumentable
    contradicts the VAT it carries.

    Because one call can put a whole family of payments behind ``N/A``, the change
    is a decision: ``username`` and ``reason`` are mandatory and recorded in the
    audit log (action ``update``, entity ``account``).

    Args:
        conn: Database connection. Commits on write.
        code: Account code (must exist).
        value: ``True`` when transactions on this account need a document.
        username: Who decides.
        reason: Why payments on this account do (or do not) need a document.

    Returns:
        ``True`` when the stored flag changed, ``False`` when it already held
        the requested value (no write, nothing audited).

    Raises:
        ValidationError: If ``username`` or ``reason`` is missing or blank.
        AccountNotFoundError: If *code* is not in the chart of accounts.
    """
    from komptine.audit import log_audit, require_audit_identity
    from komptine.exceptions import AccountNotFoundError

    username, reason = require_audit_identity("set_doc_required", username=username, reason=reason)
    row = conn.execute("SELECT doc_required FROM accounts WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise AccountNotFoundError(code)

    target = 1 if value else 0
    if int(row["doc_required"]) == target:
        return False

    conn.execute("UPDATE accounts SET doc_required = ? WHERE code = ?", (target, code))
    log_audit(
        conn,
        username,
        "update",
        "account",
        code,
        {"doc_required": {"old": not value, "new": value}, "reason": reason},
    )
    conn.commit()
    return True


def deactivate_account(conn: Connection, code: str) -> bool:
    """Deactivate an account. Returns True if found and deactivated."""
    from komptine.exceptions import AccountNotFoundError

    account = get_account(conn, code)
    if account is None:
        raise AccountNotFoundError(code)

    conn.execute("UPDATE accounts SET is_active = 0 WHERE code = ?", (code,))
    conn.commit()
    return True
