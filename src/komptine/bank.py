"""Bank statement import and transaction management."""

from __future__ import annotations

import contextlib
import csv
import hashlib
import json
import logging
import re
import uuid as _uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date as _date
from datetime import datetime as _datetime
from decimal import Decimal
from pathlib import Path

from komptine.db import Connection, Row
from komptine.exceptions import ValidationError
from komptine.exercise import load_closing
from komptine.locked_years import holds, years_read_through
from komptine.statements import (
    STATEMENT_FORMATS,
    ImportPlan,
    load_statements,
    plan_import,
    record_statements,
    statement_rows,
)
from komptine.utils import looks_like_iban, parse_date, parse_decimal, parse_structured_comm

logger = logging.getLogger("komptine.bank")


@dataclass(frozen=True)
class BankTransaction:
    """A bank statement transaction."""

    id: int
    bank_account: str
    tx_date: str
    booking_date: str
    amount: Decimal
    currency: str
    counterparty_name: str | None
    counterparty_account: str | None
    structured_comm: str | None
    free_comm: str | None
    bank_ref: str | None
    account_locked: bool
    doc_not_required: bool
    raw_data: str | None
    entity_id: int | None
    notes: str | None
    booked_account: str | None


@dataclass(frozen=True)
class ImportResult:
    """Result of a bank CSV import."""

    inserted: int
    skipped: int
    import_batch: str
    entities_linked: int = 0
    # CODA and statement-file imports: one line per statement checked
    statements: tuple[str, ...] = ()
    # Held movements removed because the human replaced a statement's reading
    replaced: int = 0


def _row_to_transaction(row: Row) -> BankTransaction:
    """Convert a database row to a BankTransaction."""
    return BankTransaction(
        id=row["id"],
        bank_account=row["bank_account"],
        tx_date=row["tx_date"],
        booking_date=row["booking_date"],
        amount=Decimal(row["amount"]),
        currency=row["currency"],
        counterparty_name=row["counterparty_name"],
        counterparty_account=row["counterparty_account"],
        structured_comm=row["structured_comm"],
        free_comm=row["free_comm"],
        bank_ref=row["bank_ref"],
        account_locked=bool(row["account_locked"]) if "account_locked" in dict(row) else False,
        doc_not_required=(
            bool(row["doc_not_required"]) if "doc_not_required" in dict(row) else False
        ),
        raw_data=row["raw_data"] if "raw_data" in dict(row) else None,
        entity_id=row["entity_id"] if "entity_id" in dict(row) else None,
        notes=row["notes"] if "notes" in dict(row) else None,
        booked_account=row["booked_account"] if "booked_account" in dict(row) else None,
    )


_AION_FEE_COMMS = {"subscription fee"}


def _parse_aion_row(
    fields: list[str], bank_account: str, import_batch: str, expected_currency: str
) -> dict:
    """Parse an AION/Unicredit bank CSV row (no header, 16 comma-separated fields).

    Columns:
      0=timestamp, 1=entity_name, 2=enterprise_nr, 3=own_iban,
      4=counterparty_name (city for card payments),
      5=counterparty_account (Aion internal ref `EUR…` for card payments, else IBAN),
      6=counterparty_name2 (duplicate of 4), 7=unused,
      8=communication (OGM/free comm, OR merchant name for card payments),
      9=uuid, 10=amount, 11=currency, 12=fee_amount, 13=fee_currency, 14=_, 15=balance

    For card payments (col 5 starts with ``EUR``), col 4 is the city and
    col 8 is the merchant — the merchant is surfaced as ``counterparty_name``
    and keep the city in ``free_comm`` as context.
    """
    # Communication field (col 8) may contain commas, producing extra fields.
    expected = 16
    if len(fields) > expected:
        extra = len(fields) - expected
        fields[8] = ",".join(fields[8 : 8 + extra + 1])
        del fields[9 : 9 + extra]

    tx_date = fields[0][:10]
    raw_counterparty = fields[4].strip() or None
    counterparty_account = fields[5].strip() or None
    col8 = fields[8].strip() or None
    bank_ref = fields[9].strip()  # UUID — always unique

    try:
        _uuid.UUID(bank_ref)
    except ValueError:
        msg = f"AION column realignment failed: field 9 is not a valid UUID: {bank_ref!r}"
        raise ValidationError(msg) from None
    amount = parse_decimal(fields[10])
    currency = fields[11].strip() or "EUR"
    if currency != expected_currency:
        msg = (
            f"Currency mismatch: row has {currency!r} "
            f"but bank account expects {expected_currency!r}"
        )
        raise ValidationError(msg)

    # Card payment: field 5 is either an internal EUR ref or empty (no IBAN).
    # Field 4 carries the city, field 8 carries the merchant — swap them.
    has_iban = counterparty_account is not None and not counterparty_account.startswith("EUR")
    is_card_payment = not has_iban and raw_counterparty is not None
    if is_card_payment:
        counterparty_name = col8
        counterparty_account = None
        structured = None
        free_comm = raw_counterparty
    else:
        counterparty_name = raw_counterparty
        structured = parse_structured_comm(col8) if col8 else None
        free_comm = col8 if col8 and not structured else None

    # Bank-own fees: no counterparty, communication is a subscription label
    if counterparty_name is None and free_comm and free_comm.lower() in _AION_FEE_COMMS:
        counterparty_name = "Unicredit"

    if not bank_ref:
        msg = "AION row missing UUID reference"
        raise ValidationError(msg)

    return {
        "bank_account": bank_account,
        "tx_date": tx_date,
        "booking_date": tx_date,
        "amount": str(amount),
        "currency": currency,
        "counterparty_name": counterparty_name,
        "counterparty_account": counterparty_account,
        "structured_comm": structured,
        "free_comm": free_comm,
        "bank_ref": bank_ref,
        "raw_data": json.dumps(fields, ensure_ascii=False),
        "import_batch": import_batch,
    }


# BNP French→Dutch header mapping (the parser uses Dutch keys internally)
_BNP_FR_TO_NL: dict[str, str] = {
    "Nº de séquence": "Volgnummer",
    "N° de séquence": "Volgnummer",
    "Date d'exécution": "Uitvoeringsdatum",
    "Date valeur": "Valutadatum",
    "Montant": "Bedrag",
    "Devise du compte": "Valuta rekening",
    "Numéro de compte": "Rekeningnummer",
    "Type de transaction": "Type verrichting",
    "Contrepartie": "Tegenpartij",
    "Nom de la contrepartie": "Naam van de tegenpartij",
    "Communication": "Mededeling",
    "Détails": "Details",
    "Statut": "Status",
    "Motif du refus": "Reden van weigering",
}


def _normalise_bnp_row(row: dict) -> dict:
    """Normalise a BNP CSV row to Dutch keys (handles French exports)."""
    return {_BNP_FR_TO_NL.get(k, k): v for k, v in row.items()}


_BNP_FEE_TYPES = {
    "frais liés au compte",
    "coûts opérations diverses",
    "kosten in verband met de rekening",
    "kosten diverse verrichtingen",
}


def _parse_bnp_row(row: dict, bank_account: str, import_batch: str, expected_currency: str) -> dict:
    """Parse a BNP Paribas Fortis CSV row (semicolon-separated).

    Accepts both Dutch and French headers (French is normalised to Dutch).
    """
    row = _normalise_bnp_row(row)

    tx_date = parse_date(row["Uitvoeringsdatum"].strip())
    booking_date_raw = row.get("Valutadatum", "").strip()
    booking_date = parse_date(booking_date_raw) if booking_date_raw else tx_date

    # BNP uses comma as decimal separator inside semicolon-delimited CSV
    amount_str = row["Bedrag"].strip().replace(",", ".")
    amount = parse_decimal(amount_str)
    currency = row.get("Valuta rekening", "EUR").strip() or "EUR"
    if currency != expected_currency:
        msg = (
            f"Currency mismatch: row has {currency!r} "
            f"but bank account expects {expected_currency!r}"
        )
        raise ValidationError(msg)

    counterparty_account = row.get("Tegenpartij", "").strip() or None
    counterparty_name = row.get("Naam van de tegenpartij", "").strip() or None
    comm = row.get("Mededeling", "").strip() or None

    structured = parse_structured_comm(comm) if comm else None
    free_comm = comm if comm and not structured else None

    # Bank-own fees: no counterparty, transaction type indicates bank charges
    if counterparty_name is None:
        tx_type = row.get("Type verrichting", "").strip().lower()
        if tx_type in _BNP_FEE_TYPES:
            counterparty_name = "BNP Paribas Fortis"
            if not free_comm:
                details = row.get("Details", "").strip()
                if details:
                    free_comm = details

    bank_ref = row.get("Volgnummer", "").strip()
    if not bank_ref:
        msg = "BNP row missing Volgnummer/Nº de séquence (reference)"
        raise ValidationError(msg)

    return {
        "bank_account": bank_account,
        "tx_date": tx_date,
        "booking_date": booking_date,
        "amount": str(amount),
        "currency": currency,
        "counterparty_name": counterparty_name,
        "counterparty_account": counterparty_account,
        "structured_comm": structured,
        "free_comm": free_comm,
        "bank_ref": bank_ref,
        "raw_data": json.dumps(dict(row), ensure_ascii=False),
        "import_batch": import_batch,
    }


_SEPA_CREANCIER_RE = re.compile(
    r"CREANCIER\s*:\s*(.+?)\s+(?:REF\.\s*CREANCIER|REFERENCE\s+MANDAT)",
    re.IGNORECASE,
)

# KBC card-payment line shape:
#   "PAIEMENT PAR (BANCONTACT|MAESTRO)  DD-MM DD-MM-YYYY A HH.MM HEURES
#    <MERCHANT NAME (often suffixed with a city)>  AVEC CARTE DE DEBIT KBC ..."
# The merchant name is whatever sits between "HEURES" and "AVEC CARTE DE DEBIT".
# The merchant string usually carries a trailing city — kept verbatim so the
# existing substring-based counterparty_rules can match.
_CARD_MERCHANT_RE = re.compile(
    r"PAIEMENT\s+PAR\s+(?:BANCONTACT|MAESTRO).*?HEURES\s+(.+?)\s+AVEC\s+CARTE\s+DE\s+DEBIT",
    re.IGNORECASE | re.DOTALL,
)

_KBC_FEE_RE = re.compile(
    r"^(?:ABONNEMENT|FORFAIT|FRAIS\s+DE\s|CONSOMMATION\s)",
    re.IGNORECASE,
)


def _extract_creancier_name(description: str | None) -> str | None:
    """Extract the creditor name from a KBC SEPA direct-debit description.

    KBC SEPA domiciliation lines look like
    ``DOMICILIATION EUROPEENNE … CREANCIER : <NAME> REF. CREANCIER : …
    REFERENCE MANDAT: …``.  The counterparty column on such rows is usually
    empty — the creditor identity only appears in the description.  Returns
    the trimmed creditor name, or ``None`` if the pattern is absent.
    """
    if not description or "CREANCIER" not in description or "MANDAT" not in description:
        return None
    match = _SEPA_CREANCIER_RE.search(description)
    if match is None:
        return None
    name = " ".join(match.group(1).split())  # collapse internal whitespace
    return name or None


def _extract_card_merchant(description: str | None) -> str | None:
    """Extract the merchant name from a KBC Bancontact/Maestro card-payment
    description, or ``None`` if the line isn't a card payment.
    """
    if not description:
        return None
    match = _CARD_MERCHANT_RE.search(description)
    if match is None:
        return None
    name = " ".join(match.group(1).split())
    return name or None


def _parse_kbc_row(
    fields: list[str],
    bank_account: str,
    import_batch: str,
    row_index: int,
    expected_currency: str,
) -> dict:
    """Parse a KBC CSV row (semicolon-separated, French headers, latin-1).

    Columns (18): Numéro de compte, Nom de la rubrique, Nom, Devise,
    Numéro de l'extrait, Date, Description, Valeur, Montant, Solde,
    crédit, débit, numéro de compte contrepartie, BIC contrepartie,
    Nom contrepartie, Adresse contrepartie, communication structurée,
    Communication libre
    """
    tx_date = parse_date(fields[5].strip())
    booking_date_raw = fields[7].strip()
    booking_date = parse_date(booking_date_raw) if booking_date_raw else tx_date

    amount_str = fields[8].strip().replace(",", ".")
    amount = parse_decimal(amount_str)
    currency = fields[3].strip() or "EUR"
    if currency != expected_currency:
        msg = (
            f"Currency mismatch: row has {currency!r} "
            f"but bank account expects {expected_currency!r}"
        )
        raise ValidationError(msg)

    counterparty_account = fields[12].strip() or None
    counterparty_name = fields[14].strip() or None

    structured_raw = fields[16].strip() if len(fields) > 16 else ""
    free_comm_raw = fields[17].strip() if len(fields) > 17 else ""
    description = fields[6].strip()

    # SEPA direct debits leave "Nom contrepartie" blank; the creditor is only
    # named in the description.  Extract it there as a fallback.
    if counterparty_name is None:
        counterparty_name = _extract_creancier_name(description)

    # Bancontact / Maestro card payments also leave "Nom contrepartie" empty;
    # the merchant name sits in the description between "HEURES" and "AVEC
    # CARTE DE DEBIT".
    if counterparty_name is None:
        counterparty_name = _extract_card_merchant(description)

    # Bank-own fees: no counterparty, description starts with fee keywords
    if counterparty_name is None and _KBC_FEE_RE.match(description):
        counterparty_name = "KBC"

    # Try structured comm field first, then free comm, then description
    structured = None
    free_comm = None
    if structured_raw:
        structured = parse_structured_comm(structured_raw) or structured_raw
    if free_comm_raw:
        free_comm = free_comm_raw
    if not structured and not free_comm and description:
        # Check if description contains a structured comm
        structured = parse_structured_comm(description)
        if not structured:
            free_comm = description

    # Composite reference: extract_number:date:amount:row_index
    extract_num = fields[4].strip()
    bank_ref = f"KBC:{extract_num}:{fields[5].strip()}:{amount_str}:{row_index}"

    raw_dict = {
        "Numéro de compte": fields[0].strip(),
        "Nom": fields[2].strip(),
        "Devise": currency,
        "Numéro de l'extrait": extract_num,
        "Date": fields[5].strip(),
        "Description": description,
        "Valeur": booking_date_raw,
        "Montant": fields[8].strip(),
        "Solde": fields[9].strip(),
        "crédit": fields[10].strip(),
        "débit": fields[11].strip(),
        "Contrepartie": counterparty_account or "",
        "BIC contrepartie": fields[13].strip(),
        "Nom contrepartie": counterparty_name or "",
        "Adresse contrepartie": fields[15].strip(),
        "Communication structurée": structured_raw,
        "Communication libre": free_comm_raw,
    }

    return {
        "bank_account": bank_account,
        "tx_date": tx_date,
        "booking_date": booking_date,
        "amount": str(amount),
        "currency": currency,
        "counterparty_name": counterparty_name,
        "counterparty_account": counterparty_account,
        "structured_comm": structured if structured else None,
        "free_comm": free_comm,
        "bank_ref": bank_ref,
        "raw_data": json.dumps(raw_dict, ensure_ascii=False),
        "import_batch": import_batch,
    }


def _parse_pleo_row(row: dict, bank_account: str, import_batch: str, currency: str = "EUR") -> dict:
    """Parse a Pleo CSV row (comma-separated, UTF-8, with header).

    Columns used: Date (DD-MM-YYYY), Amount (settlement amount in bank
    account currency), Source description (merchant), Expense Type
    (Card Purchase / Wallet Load / Pleo Invoice), Note,
    Expense ID (UUID, used as bank_ref).
    """
    date_raw = row["Date"].strip()
    # DD-MM-YYYY → YYYY-MM-DD
    parts = date_raw.split("-")
    if len(parts) != 3 or len(parts[2]) != 4:
        msg = f"Pleo: unexpected date format: {date_raw!r}"
        raise ValidationError(msg)
    tx_date = f"{parts[2]}-{parts[1]}-{parts[0]}"

    amount = parse_decimal(row["Amount"].strip())

    expense_type = row["Expense Type"].strip()
    source_desc = row["Source description"].strip() or None

    if expense_type == "Pleo Invoice":
        counterparty_name = "Pleo"
    elif expense_type == "Wallet Load":
        counterparty_name = None
    else:
        counterparty_name = source_desc

    note = row.get("Note", "").strip() or None
    # Build free_comm from expense type context and note
    comm_parts = []
    if expense_type == "Wallet Load":
        comm_parts.append("Wallet Load")
    if note:
        comm_parts.append(note)
    free_comm = " — ".join(comm_parts) if comm_parts else None

    bank_ref = row["Expense ID"].strip()
    if not bank_ref:
        msg = "Pleo row missing Expense ID"
        raise ValidationError(msg)

    return {
        "bank_account": bank_account,
        "tx_date": tx_date,
        "booking_date": tx_date,
        "amount": str(amount),
        "currency": currency,
        "counterparty_name": counterparty_name,
        "counterparty_account": None,
        "structured_comm": None,
        "free_comm": free_comm,
        "bank_ref": bank_ref,
        "raw_data": json.dumps(dict(row), ensure_ascii=False),
        "import_batch": import_batch,
    }


# Uppercase alphanumeric with at least one digit: IBANs plus the bare
# account numbers of non-IBAN countries (US, Australia, ...) that IbanFirst
# also puts in its counterparty-account column.
_IBANFIRST_ACCOUNT_RE = re.compile(r"[A-Z0-9]{6,34}")


def _ibanfirst_counterparty_account(fields: list[str]) -> str | None:
    """Validated counterparty account from an IbanFirst row, or None.

    Column 10 is nominally the counterparty account, but real exports also
    carry junk there: ``FRAIS`` on fee rows, ``Achat / vente de devises`` on
    FX conversions, and — in the 2026 "justificatifs" exports — the expense
    attachment's FILENAME, with the actual IBAN shifted right into the BIC
    column. Storing that junk poisons entity-IBAN learning downstream, so
    column 10 is only accepted when it looks like an account identifier;
    otherwise the IBAN is recovered from column 11 when unambiguous (a BIC
    is at most 11 chars and can never match the 14-char-minimum IBAN shape).
    """
    raw = fields[10].strip()
    if _IBANFIRST_ACCOUNT_RE.fullmatch(raw) and any(c.isdigit() for c in raw):
        return raw
    shifted = re.sub(r"[\s.\-]", "", fields[11].strip()).upper()
    if looks_like_iban(shifted):
        return shifted
    return None


def _parse_ibanfirst_row(
    fields: list[str],
    bank_account: str,
    import_batch: str,
    expected_currency: str,
    occurrence: int,
) -> dict:
    """Parse an IbanFirst CSV row (semicolon-separated, 13 positional columns).

    The export carries two identically-named ``Currency`` columns (one per
    amount side), so it is parsed positionally rather than by header. A single
    file mixes all currency sub-accounts of the same IBAN (COMPTE EUR/USD/GBP/
    CHF); the dispatch keeps only the rows whose currency matches the requested
    sub-account.

    Columns:
      0=Account name ("COMPTE EUR"), 1=Booking date, 2=Value date,
      3=Description, 4=Beneficiary communication, 5=Counterparty,
      6=Debited amount (signed negative), 7=Currency (debit side),
      8=Credit amount (positive), 9=Currency (credit side),
      10=Counterparty account, 11=BIC, 12=Bank name

    Column 10 is not always an account — see
    ``_ibanfirst_counterparty_account`` for the junk it can carry and how
    the IBAN is recovered from column 11 on shifted rows.

    IbanFirst statements carry no transaction reference, so ``bank_ref`` is a
    deterministic content hash plus an ``occurrence`` index that keeps
    genuinely identical same-day rows distinct. Re-importing the same export
    yields the same refs, so duplicates are skipped.
    """
    debited = fields[6].strip()
    credited = fields[8].strip()
    currency = (fields[7].strip() if debited else fields[9].strip()) or "EUR"
    if currency != expected_currency:
        msg = (
            f"Currency mismatch: row has {currency!r} "
            f"but bank account expects {expected_currency!r}"
        )
        raise ValidationError(msg)

    if debited:
        amount = parse_decimal(debited)
    elif credited:
        amount = parse_decimal(credited)
    else:
        msg = "IbanFirst row has neither a debit nor a credit amount"
        raise ValidationError(msg)

    tx_date = parse_date(fields[1].strip())
    value_raw = fields[2].strip()
    booking_date = parse_date(value_raw) if value_raw else tx_date

    counterparty_name = fields[5].strip() or None
    counterparty_account = _ibanfirst_counterparty_account(fields)
    comm = fields[4].strip() or None
    structured = parse_structured_comm(comm) if comm else None
    free_comm = comm if comm and not structured else None

    # The content hash uses the RAW column-10 value, not the validated
    # counterparty_account: rows imported before junk values were filtered
    # out already carry hashes of the raw value, and re-imports must keep
    # deduplicating against them.
    key = "|".join(
        [
            tx_date,
            booking_date,
            str(amount),
            currency,
            counterparty_name or "",
            structured or free_comm or "",
            fields[10].strip(),
        ]
    )
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]  # noqa: S324 (ref id, not security)
    bank_ref = f"IBF-{digest}-{occurrence}"

    return {
        "bank_account": bank_account,
        "tx_date": tx_date,
        "booking_date": booking_date,
        "amount": str(amount),
        "currency": currency,
        "counterparty_name": counterparty_name,
        "counterparty_account": counterparty_account,
        "structured_comm": structured,
        "free_comm": free_comm,
        "bank_ref": bank_ref,
        "raw_data": json.dumps(fields, ensure_ascii=False),
        "import_batch": import_batch,
    }


_BELFIUS_TX_RE = re.compile(
    r"^\s*(\d{4})\s+(\d{2}-\d{2}-\d{4})\s+\(VAL\.\s*(\d{2}-\d{2}-\d{4})\)\s+([+-])\s*([\d.,]+)\s*$"
)
_BELFIUS_BALANCE_RE = re.compile(r"^(?:SOLDE\s+AU|SALDO\s+OP)\b")
_BELFIUS_STMT_DATE_RE = re.compile(r"\b(?:DATE|DATUM)\s*:\s*(\d{2})-(\d{2})-(\d{4})")
# IBAN with digit-only groups (BE and most EU): avoids greedily swallowing a
# trailing counterparty name written as 4-letter words after the number.
_BELFIUS_IBAN_RE = re.compile(r"\b([A-Z]{2}\d{2}(?:\s?\d{4})+)\b")
# Page furniture of the bank's own PDF: its name, address and its own account in the footer.
_BELFIUS_NOISE_RE = re.compile(
    r"Belfius Ban|Place Charles|IBAN: BE23 0529|RPM Brux|Agent d'assur"
    r"|^\s*(?:(?:Karel\s+)?Rogierplein|RPR Brussel|Verzekeringsagent)\b"
    r"|Belfius (?:Contact|Connect)|^[0-9a-f]{40}$|PAGE :|DATE :|/[A-Z]{3}/\d"
    r"|^\s*(?:DATUM|PAGINA)\s*:|^\s*\d{2}-\d{2}-\d{4}\s+\d+\s*/\s*\d+\s*$"
    r"|BUSINESS PACK|COMMUNICATION PRODUIT|DECOMPTE GLOBAL|SOLDE/COMPART"
    r"|SOLDE INDICATIF|CONTRE-VALEUR|CE PRODUIT|PLUS D'INFOS|GARANTIE BANCAIRE"
    r"|ANNEXE AU MOUVEMENT|^\s*-+\s*BE|^\s*-+\s*$"
)
_BELFIUS_FEE_RE = re.compile(
    r"PARTICIPATION AUX FRAIS|CO[UÛ]T (?:GESTION|SERVICE)|FRAIS DE CONFECTION"
    r"|FRAIS (?:DE|D')|ABONNEMENT|COTISATION"
    r"|\b(?:DEELNEMING\s+IN\s+DE\s+KOSTEN|AANMAAKKOSTEN)\b",
    re.IGNORECASE,
)


def _belfius_iso(d: str) -> str:
    """``DD-MM-YYYY`` -> ``YYYY-MM-DD``."""
    day, month, year = d.split("-")
    return f"{year}-{month}-{day}"


def _belfius_amount(sign: str, raw: str) -> Decimal:
    """Parse a Belfius amount: ``12.345,67`` (``.`` thousands, ``,`` decimal)."""
    value = parse_decimal(raw.replace(".", "").replace(",", "."))
    return -value if sign == "-" else value


def _extract_belfius_counterparty(desc: str, own_iban: str) -> tuple[str | None, str | None]:
    """Best-effort (counterparty_name, counterparty_iban) from a Belfius narrative."""
    iban = None
    for m in _BELFIUS_IBAN_RE.finditer(desc):
        cand = m.group(1).replace(" ", "")
        if cand != own_iban and len(cand) >= 14:
            iban = cand
            break
    name = None
    # A direct debit names its creditor before the message or reference.
    sepa = re.search(
        r"\bPOUR\s+(.+?)\s+(?:COMMUNICATION|REFERENCE)\b", desc, re.IGNORECASE
    ) or re.search(r"\bVOOR\s+(.+?)\s+(?:MEDEDELING|REFERTE)\b", desc, re.IGNORECASE)
    if sepa:
        name = " ".join(sepa.group(1).split())
    elif _BELFIUS_FEE_RE.search(desc):
        name = "Belfius"
    return name or None, iban


def _parse_belfius_pdf(
    pdf_path: Path, bank_account: str, import_batch: str, expected_currency: str
) -> list[dict]:
    """Extract transactions from a Belfius PDF account statement.

    French and Dutch text PDFs use the same transaction layout between the
    opening and closing balances (``SOLDE AU`` or ``SALDO OP``). Each line starts
    with ``NNNN  DD-MM-YYYY  (VAL. DD-MM-YYYY)  ±amount``. Its description
    can continue on the next page. The balance lines delimit the movements.
    The caller must check the amounts against the printed balances.

    ``bank_ref`` = ``BLF-<statement issue date>-<line sequence>``, unique per
    account (statement numbers alone repeat across years).
    """
    from pypdf import PdfReader

    text = "\n".join((p.extract_text() or "") for p in PdfReader(str(pdf_path)).pages)
    fm = re.search(r"_(\d{8})_", pdf_path.name)
    return _parse_belfius_text(
        text, bank_account, import_batch, expected_currency, fm.group(1) if fm else "00000000"
    )


def _parse_belfius_text(
    text: str,
    bank_account: str,
    import_batch: str,
    expected_currency: str,
    fallback_stmt_date: str = "00000000",
) -> list[dict]:
    """Parse the extracted text of a Belfius statement (see ``_parse_belfius_pdf``)."""
    if expected_currency != "EUR":
        msg = f"Belfius statements are EUR-only; got currency {expected_currency!r}"
        raise ValidationError(msg)

    lines = text.splitlines()
    sd = _BELFIUS_STMT_DATE_RE.search(text)
    stmt_date = f"{sd.group(3)}{sd.group(2)}{sd.group(1)}" if sd else fallback_stmt_date

    own = bank_account.replace(" ", "")
    balances = [i for i, ln in enumerate(lines) if _BELFIUS_BALANCE_RE.match(ln.strip())]
    if len(balances) < 2:
        return []
    start, end = balances[0], balances[-1]

    rows: list[dict] = []
    i = start + 1
    while i < end:
        m = _BELFIUS_TX_RE.match(lines[i])
        if not m:
            i += 1
            continue
        seq, dt, val, sign, raw = m.groups()
        amount = _belfius_amount(sign, raw)

        parts: list[str] = []
        j = i + 1
        while j < end:
            nxt = lines[j]
            if _BELFIUS_TX_RE.match(nxt) or _BELFIUS_BALANCE_RE.match(nxt.strip()):
                break
            stripped = nxt.strip()
            if stripped and not _BELFIUS_NOISE_RE.search(nxt):
                parts.append(stripped)
            j += 1
        desc = " ".join(parts)
        structured = parse_structured_comm(desc) if desc else None
        name, cp_iban = _extract_belfius_counterparty(desc, own)
        free_comm = desc if desc and not structured else None

        rows.append(
            {
                "bank_account": bank_account,
                "tx_date": _belfius_iso(dt),
                "booking_date": _belfius_iso(val),
                "amount": str(amount),
                "currency": "EUR",
                "counterparty_name": name,
                "counterparty_account": cp_iban,
                "structured_comm": structured,
                "free_comm": free_comm,
                "bank_ref": f"BLF-{stmt_date}-{seq}",
                "raw_data": json.dumps({"desc": desc, "stmt_date": stmt_date}, ensure_ascii=False),
                "import_batch": import_batch,
            }
        )
        i = j
    return rows


def _pleo_generic_dedup_key(row: dict) -> str:
    """Stable content key for a Pleo GENERIC row.

    The GENERIC export's ``Receipt`` column is a receipt-image id, **not** a
    unique transaction reference — every receipt-less row carries the same
    placeholder value — so it cannot seed ``bank_ref`` (doing so collapses all
    receipt-less rows into one via INSERT OR IGNORE). The content key below
    (date, amount, merchant, text, original-currency amount, running balance) is
    instead identical for the same row across overlapping monthly exports (so
    re-imports deduplicate) yet differs between distinct transactions.
    """
    return "|".join(
        (row.get(k) or "").strip()
        for k in (
            "Date",
            "Amount",
            "Source description",
            "Text",
            "Orig. amount",
            "Orig. currency",
            "Current balance",
        )
    )


def _parse_pleo_generic_row(
    row: dict,
    bank_account: str,
    import_batch: str,
    expected_currency: str,
    occurrence: int = 0,
) -> dict:
    """Parse a Pleo "GENERIC" accounting-export CSV row.

    Distinct from the Pleo *expenses* export (``_parse_pleo_row``): the GENERIC
    export has columns ``Date`` (DD.MM.YYYY), ``Receipt`` (a receipt-image id,
    reused as a placeholder when none is attached — NOT a unique tx ref, see
    ``_pleo_generic_dedup_key``), ``Text``, ``Amount``, ``Currency``,
    ``Orig. amount``/``Orig. currency``, ``Source description`` (merchant),
    ``Current balance``, ...

    The ``Amount`` column is signed *opposite* to cash flow — a card purchase is
    a positive Amount that decreases the balance; a wallet load / refund is a
    negative Amount that increases it. So the bank-convention amount (negative =
    outgoing) is ``-Amount`` (verified: the running-balance delta equals
    ``-Amount`` on every row).
    """
    currency = (row.get("Currency") or "EUR").strip() or "EUR"
    if currency != expected_currency:
        msg = (
            f"Currency mismatch: row has {currency!r} "
            f"but bank account expects {expected_currency!r}"
        )
        raise ValidationError(msg)

    amount = -parse_decimal(row["Amount"])  # negate to bank convention
    tx_date = parse_date((row["Date"] or "").strip().replace(".", "/"))

    merchant = (row.get("Source description") or "").strip() or None
    text = (row.get("Text") or "").strip() or None
    free_comm = text if text and text != merchant else None
    orig_amt = (row.get("Orig. amount") or "").strip()
    orig_cur = (row.get("Orig. currency") or "").strip()
    if orig_cur and orig_cur != "EUR":
        note = f"{orig_amt} {orig_cur}"
        free_comm = f"{free_comm} ({note})" if free_comm else note

    digest = hashlib.sha1(  # noqa: S324 (ref id, not security)
        _pleo_generic_dedup_key(row).encode("utf-8")
    ).hexdigest()[:16]
    bank_ref = f"PLEO-{digest}-{occurrence}"

    return {
        "bank_account": bank_account,
        "tx_date": tx_date,
        "booking_date": tx_date,
        "amount": str(amount),
        "currency": currency,
        "counterparty_name": merchant,
        "counterparty_account": None,
        "structured_comm": None,
        "free_comm": free_comm,
        "bank_ref": bank_ref,
        "raw_data": json.dumps(
            {
                k: row.get(k)
                for k in (
                    "Date",
                    "Receipt",
                    "Amount",
                    "Currency",
                    "Orig. amount",
                    "Orig. currency",
                    "Source description",
                )
            },
            ensure_ascii=False,
        ),
        "import_batch": import_batch,
    }


# ---------------------------------------------------------------------------
# XLSX statement support
#
# Pleo and IbanFirst switched their exports from CSV to XLSX in 2026. The
# XLSX readers below map each workbook onto the exact row schema the existing
# CSV parsers consume (Pleo: DictReader-style dicts; IbanFirst: 13 positional
# columns), so parsing, bank_ref content-hashing and dedup are shared with the
# CSV path — importing the same export as CSV then XLSX yields identical
# bank_refs and the duplicates are skipped.
# ---------------------------------------------------------------------------

_XLSX_MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_XLSX_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def _xlsx_sheet_rows(xlsx_path: Path) -> list[tuple[str, list[tuple]]]:
    """All sheets of an ``.xlsx`` as ``(sheet_name, rows-of-cell-values)``.

    Tries openpyxl (read-only, values only) first; bank exports are often
    "unsized" streaming files, so dimensions are re-scanned per sheet. Some
    styled exports (e.g. Pleo monthly files carrying a 7-char ``tabColor``
    that violates openpyxl's aRGB validation) crash openpyxl outright — those
    fall back to a raw zip/XML read of the same workbook.
    """
    try:
        return _xlsx_sheet_rows_openpyxl(xlsx_path)
    except Exception as exc:
        logger.info(
            "openpyxl could not read %s (%s: %s) — falling back to raw XML",
            xlsx_path.name,
            type(exc).__name__,
            exc,
        )
        return _xlsx_sheet_rows_raw(xlsx_path)


def _xlsx_sheet_rows_openpyxl(xlsx_path: Path) -> list[tuple[str, list[tuple]]]:
    """Read every sheet with openpyxl in read-only mode."""
    from openpyxl import load_workbook

    wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        sheets: list[tuple[str, list[tuple]]] = []
        for ws in wb.worksheets:
            # Streaming exports omit the <dimension> element ("unsized");
            # force a re-scan so iter_rows works.
            ws.reset_dimensions()
            sheets.append((ws.title, [tuple(row) for row in ws.iter_rows(values_only=True)]))
        return sheets
    finally:
        wb.close()


def _xlsx_col_index(cell_ref: str) -> int:
    """0-based column index from a cell reference like ``AQ19``."""
    index = 0
    for ch in cell_ref:
        if not ch.isalpha():
            break
        index = index * 26 + (ord(ch.upper()) - ord("A") + 1)
    return index - 1


def _xlsx_raw_sheet_cells(xml_bytes: bytes, shared: list[str]) -> list[tuple]:
    """Parse one worksheet XML into rows of cell values (raw-XML fallback).

    Shared strings and inline strings become ``str``; booleans become
    ``bool``; every other ``<v>`` is numeric — returned as ``float``. Date
    cells therefore surface as Excel serial numbers; the format-specific
    normalisers convert them (they know which columns hold dates, so no
    styles.xml parsing is needed — which is the very part of the file that
    breaks openpyxl).
    """
    import xml.etree.ElementTree as ET

    ns = _XLSX_MAIN_NS
    rows: list[tuple] = []
    root = ET.fromstring(xml_bytes)
    for row_el in root.iter(f"{ns}row"):
        cells: dict[int, object] = {}
        for c in row_el.findall(f"{ns}c"):
            col = _xlsx_col_index(c.get("r") or "")
            if col < 0:
                continue
            ctype = c.get("t")
            value: object
            if ctype == "inlineStr":
                is_el = c.find(f"{ns}is")
                value = (
                    "".join(t.text or "" for t in is_el.iter(f"{ns}t"))
                    if is_el is not None
                    else None
                )
            else:
                v = c.find(f"{ns}v")
                if v is None or v.text is None:
                    value = None
                elif ctype == "s":
                    value = shared[int(v.text)]
                elif ctype == "str":
                    value = v.text
                elif ctype == "b":
                    value = v.text == "1"
                else:
                    value = float(v.text)
            cells[col] = value
        width = max(cells) + 1 if cells else 0
        rows.append(tuple(cells.get(i) for i in range(width)))
    return rows


def _xlsx_sheet_rows_raw(xlsx_path: Path) -> list[tuple[str, list[tuple]]]:
    """Raw zip/XML workbook reader for files openpyxl rejects."""
    import xml.etree.ElementTree as ET
    import zipfile

    ns = _XLSX_MAIN_NS
    with zipfile.ZipFile(xlsx_path) as zf:
        members = set(zf.namelist())

        shared: list[str] = []
        if "xl/sharedStrings.xml" in members:
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{ns}si"):
                # Concatenate rich-text runs into one string per entry.
                shared.append("".join(t.text or "" for t in si.iter(f"{ns}t")))

        rel_target = {
            rel.get("Id"): rel.get("Target")
            for rel in ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        }

        sheets: list[tuple[str, list[tuple]]] = []
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        sheets_el = wb_root.find(f"{ns}sheets")
        if sheets_el is None:
            raise ValidationError(f"{xlsx_path.name}: workbook has no sheets")
        for sheet_el in sheets_el:
            name = sheet_el.get("name") or ""
            target = (rel_target.get(sheet_el.get(f"{_XLSX_REL_NS}id")) or "").lstrip("/")
            member = target if target.startswith("xl/") else f"xl/{target}"
            if member not in members:
                continue
            sheets.append((name, _xlsx_raw_sheet_cells(zf.read(member), shared)))
        return sheets


def _xlsx_date_str(value, fmt: str) -> str:
    """Render an XLSX date cell as the string the CSV export carries.

    openpyxl yields ``datetime``; the raw-XML fallback yields the Excel
    serial number (1900 epoch — all supported exports come from Excel-style
    writers); a hand-typed cell may already be a string.
    """
    if value is None:
        return ""
    if isinstance(value, (_datetime, _date)):
        return value.strftime(fmt)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        from openpyxl.utils.datetime import from_excel

        return from_excel(value).strftime(fmt)
    return str(value).strip()


def _xlsx_money_str(value) -> str:
    """Render an XLSX amount cell exactly as the 2-decimal CSV string."""
    if value is None:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:.2f}"
    return str(value).strip()


def _xlsx_cell_str(value) -> str:
    """Render any other XLSX cell as its CSV string form."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))  # e.g. a numeric Receipt cell: 1000017.0 -> "1000017"
    return str(value).strip()


# The dedup-relevant Pleo money columns must render exactly like the CSV
# ("207.00", "-2000.00") so content-hash bank_refs match across formats.
_PLEO_XLSX_MONEY_COLUMNS = {"Amount", "Orig. amount", "Current balance"}


def _is_pleo_header_row(row: tuple) -> bool:
    """Whether a row looks like the header of a Pleo export sheet."""
    cells = {str(c).strip() for c in row if c is not None}
    return "Date" in cells and "Amount" in cells and ("Receipt" in cells or "Expense ID" in cells)


def _find_header_row(rows: list[tuple], predicate) -> int | None:
    """Index of the first row (within the first 10) matching ``predicate``."""
    for i, row in enumerate(rows[:10]):
        if predicate(row):
            return i
    return None


def _pleo_xlsx_rows(xlsx_path: Path) -> list[dict]:
    """Rows of a Pleo ``.xlsx`` export, mapped to the CSV DictReader row schema.

    The data sheet is picked by header detection: a sheet named "Pleo export"
    wins if its header matches; otherwise the first sheet with a detectable
    Pleo header is used (hand-curated copies often add extra sheets — e.g. a
    manual "à trouver" subset — that must not be imported alongside).

    Cell values are rendered to the exact strings the corresponding CSV
    export carries (dates ``DD.MM.YYYY`` for the GENERIC shape / ``DD-MM-YYYY``
    for the expenses shape, amounts 2-decimal), so ``bank_ref`` content hashes
    match across formats and re-imports deduplicate.
    """
    candidates: list[tuple[str, list[tuple], int]] = []
    for title, rows in _xlsx_sheet_rows(xlsx_path):
        header_idx = _find_header_row(rows, _is_pleo_header_row)
        if header_idx is not None:
            candidates.append((title, rows, header_idx))

    if not candidates:
        msg = (
            f"{xlsx_path.name}: no sheet with a Pleo export header "
            "(expected columns Date, Amount and Receipt/Expense ID)"
        )
        raise ValidationError(msg)

    preferred = [c for c in candidates if c[0].strip().lower() == "pleo export"]
    _title, rows, header_idx = (preferred or candidates)[0]

    headers = [str(h).strip() if h is not None else "" for h in rows[header_idx]]
    # GENERIC export dates are DD.MM.YYYY; the expenses export uses DD-MM-YYYY.
    date_fmt = "%d-%m-%Y" if "Expense ID" in headers else "%d.%m.%Y"

    out: list[dict] = []
    for row in rows[header_idx + 1 :]:
        if all(c is None or str(c).strip() == "" for c in row):
            continue
        rec: dict[str, str] = {}
        for i, header in enumerate(headers):
            if not header:
                continue
            value = row[i] if i < len(row) else None
            if header == "Date":
                rec[header] = _xlsx_date_str(value, date_fmt)
            elif header in _PLEO_XLSX_MONEY_COLUMNS:
                rec[header] = _xlsx_money_str(value)
            else:
                rec[header] = _xlsx_cell_str(value)
        out.append(rec)
    return out


# The 2026 IbanFirst XLSX layout matches the 13-column CSV except for one
# extra "Justificatif" column (attachment filename) that must be dropped to
# restore the positional mapping `_parse_ibanfirst_row` expects.
_IBANFIRST_XLSX_DROP_HEADERS = {"justificatif"}
_IBANFIRST_DATE_POSITIONS = (1, 2)  # booking date, value date
_IBANFIRST_MONEY_POSITIONS = (6, 8)  # debited amount, credited amount


def _is_ibanfirst_header_row(row: tuple) -> bool:
    """Whether a row looks like the header of an IbanFirst export sheet."""
    cells = {str(c).strip().lower() for c in row if c is not None}
    return ("montant débité" in cells or "debited amount" in cells) and len(cells) >= 10


def _ibanfirst_xlsx_fields(xlsx_path: Path) -> list[list[str]]:
    """Rows of an IbanFirst ``.xlsx`` export as the 13 positional CSV columns.

    Dates render as ISO (``parse_date``-native and deterministic, so the
    content-hash ``bank_ref`` is stable across re-imports); amounts render
    2-decimal; the extra ``Justificatif`` column is dropped.
    """
    for _title, rows in _xlsx_sheet_rows(xlsx_path):
        header_idx = _find_header_row(rows, _is_ibanfirst_header_row)
        if header_idx is None:
            continue
        headers = [str(h).strip() if h is not None else "" for h in rows[header_idx]]
        keep_idx = [
            i for i, h in enumerate(headers) if h.lower() not in _IBANFIRST_XLSX_DROP_HEADERS
        ][:13]

        out: list[list[str]] = []
        for row in rows[header_idx + 1 :]:
            if all(c is None or str(c).strip() == "" for c in row):
                continue
            fields: list[str] = []
            for pos, i in enumerate(keep_idx):
                value = row[i] if i < len(row) else None
                if pos in _IBANFIRST_DATE_POSITIONS:
                    fields.append(_xlsx_date_str(value, "%Y-%m-%d"))
                elif pos in _IBANFIRST_MONEY_POSITIONS:
                    fields.append(_xlsx_money_str(value))
                else:
                    fields.append(_xlsx_cell_str(value))
            out.append(fields)
        return out

    msg = (
        f"{xlsx_path.name}: no sheet with an IbanFirst export header "
        "(expected a 'Montant débité'/'Debited amount' column)"
    )
    raise ValidationError(msg)


_INSERT_COLUMNS = (
    "bank_account",
    "tx_date",
    "booking_date",
    "amount",
    "currency",
    "counterparty_name",
    "counterparty_account",
    "structured_comm",
    "free_comm",
    "bank_ref",
    "raw_data",
    "import_batch",
    "account_code",
)

_INSERT_PREFIX = f"INSERT OR IGNORE INTO bank_transactions ({', '.join(_INSERT_COLUMNS)}) VALUES "


#: Rows per INSERT statement: with 13 columns each, under SQLite's oldest limit of 999
#: bound values.
_INSERT_CHUNK = 60


def _insert_statements(rows: list[dict]) -> list[tuple[str, list[str | None]]]:
    """``(sql, values)`` that insert ``rows``: a few multi-row statements for a whole file.

    One statement is one round trip to Turso, where ``executemany`` makes one per row. The
    values are bound, never written into the SQL text: a bank file is outside input.
    """
    marks = "(" + ", ".join("?" * len(_INSERT_COLUMNS)) + ")"
    statements = []
    for start in range(0, len(rows), _INSERT_CHUNK):
        chunk = rows[start : start + _INSERT_CHUNK]
        values = [
            None if (value := row.get(col)) is None else str(value)
            for row in chunk
            for col in _INSERT_COLUMNS
        ]
        statements.append((_INSERT_PREFIX + ", ".join([marks] * len(chunk)), values))
    return statements


_BANK_FEE_NAMES = {"Unicredit", "BNP Paribas Fortis", "KBC", "Pleo"}


def _ensure_bank_fee_entities(conn: Connection, import_batch: str) -> None:
    """Create entities and aliases for bank-fee counterparty names, then link."""
    from komptine.entities import add_alias, create_entity

    fee_txs = conn.execute(
        "SELECT DISTINCT counterparty_name FROM bank_transactions "
        "WHERE import_batch = ? AND entity_id IS NULL "
        "AND counterparty_name IS NOT NULL",
        (import_batch,),
    ).fetchall()

    for row in fee_txs:
        name = row["counterparty_name"]
        if name not in _BANK_FEE_NAMES:
            continue
        existing = conn.execute(
            "SELECT entity_id FROM entity_aliases WHERE alias = ? COLLATE NOCASE",
            (name,),
        ).fetchone()
        if existing:
            entity_id = existing["entity_id"]
        else:
            entity = create_entity(conn, name)
            add_alias(conn, entity.id, name, "bank")
            entity_id = entity.id
        conn.execute(
            "UPDATE bank_transactions SET entity_id = ? "
            "WHERE import_batch = ? AND counterparty_name = ? AND entity_id IS NULL",
            (entity_id, import_batch, name),
        )


def _parse_all_rows(
    csv_path: Path,
    bank_account: str,
    fmt: str,
    import_batch: str,
    currency: str = "EUR",
) -> list[dict]:
    """Parse every row in the statement file upfront. Raises on any parse error.

    ``.xlsx`` statements are supported for the 'pleo' and 'ibanfirst' formats
    (both providers switched from CSV to XLSX exports in 2026); the XLSX
    readers normalise each workbook to the same row schema as the CSV export,
    so the per-row parsers and dedup behaviour are shared.
    """
    parsed: list[dict] = []

    is_xlsx = csv_path.suffix.lower() == ".xlsx"
    if is_xlsx and fmt not in ("pleo", "ibanfirst"):
        msg = f".xlsx statements are only supported for 'pleo' and 'ibanfirst' (got {fmt!r})"
        raise ValidationError(msg)

    if fmt == "aion":
        with open(csv_path, encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            for line_no, fields in enumerate(reader, 1):
                if not any(f.strip() for f in fields):
                    continue
                try:
                    parsed.append(_parse_aion_row(fields, bank_account, import_batch, currency))
                except Exception as exc:
                    raise ValidationError(f"Parse error on line {line_no} (aion): {exc}") from exc
    elif fmt == "bnp":
        with open(csv_path, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f, delimiter=";")
            for line_no, row in enumerate(reader, 2):
                normed = _normalise_bnp_row(row)
                if not normed.get("Volgnummer", "").strip():
                    continue
                status = normed.get("Status", "").strip().lower()
                if status not in ("accepté", "aanvaard"):
                    continue
                try:
                    parsed.append(_parse_bnp_row(normed, bank_account, import_batch, currency))
                except Exception as exc:
                    raise ValidationError(f"Parse error on line {line_no} (bnp): {exc}") from exc
    elif fmt == "kbc":
        with open(csv_path, encoding="latin-1", newline="") as f:
            reader = csv.reader(f, delimiter=";")
            next(reader, None)
            row_index = 0
            for line_no, fields in enumerate(reader, 2):
                if len(fields) < 18:
                    continue
                try:
                    parsed.append(
                        _parse_kbc_row(fields, bank_account, import_batch, row_index, currency)
                    )
                except Exception as exc:
                    raise ValidationError(f"Parse error on line {line_no} (kbc): {exc}") from exc
                row_index += 1
    elif fmt == "pleo":
        if is_xlsx:
            rows = _pleo_xlsx_rows(csv_path)
        else:
            with open(csv_path, encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                rows = list(reader)
        # Two Pleo export shapes: the "expenses" export (has Expense ID) and the
        # "GENERIC" accounting export (has Receipt). Detect by header.
        fields = set(rows[0].keys()) if rows else set()
        generic = "Receipt" in fields and "Expense ID" not in fields
        seen: dict[str, int] = {}
        for line_no, row in enumerate(rows, 2):
            try:
                if generic:
                    # The GENERIC export carries no per-row transaction id
                    # (``Receipt`` is a receipt-image id, reused as a placeholder
                    # when none is attached), so a real row is identified by
                    # Amount+Date, and ``bank_ref`` is a content hash plus an
                    # occurrence index that keeps genuinely identical rows
                    # distinct while deduplicating overlapping monthly exports.
                    if not (row.get("Amount") or "").strip():
                        continue
                    if not (row.get("Date") or "").strip():
                        continue
                    key = _pleo_generic_dedup_key(row)
                    occ = seen.get(key, 0)
                    seen[key] = occ + 1
                    parsed.append(
                        _parse_pleo_generic_row(row, bank_account, import_batch, currency, occ)
                    )
                else:
                    if not row.get("Expense ID", "").strip():
                        continue
                    parsed.append(_parse_pleo_row(row, bank_account, import_batch, currency))
            except Exception as exc:
                raise ValidationError(f"Parse error on line {line_no} (pleo): {exc}") from exc
    elif fmt == "ibanfirst":
        if is_xlsx:
            data_rows = _ibanfirst_xlsx_fields(csv_path)
        else:
            with open(csv_path, encoding="utf-8-sig", newline="") as f:
                reader = csv.reader(f, delimiter=";")
                next(reader, None)  # header
                data_rows = list(reader)
        seen: dict[str, int] = {}
        for line_no, fields in enumerate(data_rows, 2):
            if len(fields) < 11 or not any(c.strip() for c in fields):
                continue
            # One file mixes all currency sub-accounts; keep only the
            # rows whose currency matches the requested sub-account.
            row_ccy = (fields[7].strip() if fields[6].strip() else fields[9].strip()) or "EUR"
            if row_ccy != currency:
                continue
            # Occurrence index to disambiguate identical same-day rows
            # (IbanFirst exports carry no transaction reference).
            dedup_key = "|".join(
                [
                    fields[1].strip(),
                    fields[2].strip(),
                    fields[6].strip() or fields[8].strip(),
                    fields[5].strip(),
                    fields[4].strip(),
                    fields[10].strip(),
                ]
            )
            occ = seen.get(dedup_key, 0)
            seen[dedup_key] = occ + 1
            try:
                parsed.append(
                    _parse_ibanfirst_row(fields, bank_account, import_batch, currency, occ)
                )
            except Exception as exc:
                raise ValidationError(f"Parse error on line {line_no} (ibanfirst): {exc}") from exc
    elif fmt == "belfius":
        parsed.extend(_parse_belfius_pdf(csv_path, bank_account, import_batch, currency))
    elif fmt in STATEMENT_FORMATS:
        # CODA (every Belgian bank) or komptine's statement file (any bank's PDF, read into
        # JSON): every statement foots and chains before a row is returned.
        statements = load_statements(csv_path, fmt, bank_account, currency)
        parsed.extend(
            statement_rows(statements, bank_account=bank_account, import_batch=import_batch)
        )
    else:
        msg = (
            f"Unsupported bank format: {fmt!r}. Use 'aion', 'bnp', 'kbc', 'pleo', "
            f"'ibanfirst', 'belfius', 'coda' or 'statement'."
        )
        raise ValidationError(msg)

    return parsed


def parse_statement_rows(
    csv_path: Path,
    bank_account: str,
    fmt: str,
    currency: str = "EUR",
) -> list[dict]:
    """Parse a statement file into insert-ready row dicts without touching the DB.

    Same parsing (and therefore the same content-hash ``bank_ref``s) as
    ``import_bank_csv``; used by the pleo-pack importer to plan/pair receipts.
    """
    return _parse_all_rows(csv_path, bank_account, fmt, f"{csv_path.name}:{bank_account}", currency)


#: The export a held movement came from, by how its ``bank_ref`` starts (see each
#: parser). AION, BNP and Pleo's expenses export carry the bank's own reference.
_REF_SOURCES = (
    ("CODA-", "CODA"),
    ("STM-", "statement file"),
    ("BLF-", "Belfius PDF"),
    ("IBF-", "IbanFirst export"),
    ("PLEO-", "Pleo export"),
    ("KBC:", "KBC export"),
)
_BANK_REFERENCE = "export with the bank's references"
_STATEMENT_SOURCES = frozenset({"CODA", "statement file"})


def ref_source(bank_ref: str | None) -> str:
    """The kind of export a movement was imported from, read from its ``bank_ref``."""
    for prefix, source in _REF_SOURCES:
        if bank_ref and bank_ref.startswith(prefix):
            return source
    return _BANK_REFERENCE


def check_other_exports(
    conn: Connection, rows: list[dict], *, bank_account: str, currency: str
) -> None:
    """Refuse movements the account already holds, same day and amount, from another export.

    Each export names a movement its own way, so the same movement imported from the
    CSV and from the CODA (or the PDFs) would be stored twice under two references.
    Within one kind of export the reference decides; between two statement sources
    (CODA, statement file) the chain of statements does (``statements.plan_import``).
    """
    held = conn.execute(
        "SELECT bank_ref, tx_date, amount, import_batch FROM bank_transactions"
        " WHERE bank_account = ? AND currency = ? AND tx_date BETWEEN ? AND ?"
        " ORDER BY tx_date, id",
        (bank_account, currency, min(r["tx_date"] for r in rows), max(r["tx_date"] for r in rows)),
    ).fetchall()
    held_refs = {h["bank_ref"] for h in held}
    by_day: dict[tuple[str, Decimal], list[Row]] = defaultdict(list)
    for h in held:
        by_day[(h["tx_date"], Decimal(h["amount"]))].append(h)
    clashes: list[str] = []
    for row in rows:
        if row["bank_ref"] in held_refs:
            continue  # the same movement, from the same kind of export
        source = ref_source(row["bank_ref"])
        for h in by_day[(row["tx_date"], Decimal(row["amount"]))]:
            held_source = ref_source(h["bank_ref"])
            if held_source == source or {source, held_source} <= _STATEMENT_SOURCES:
                continue
            clashes.append(
                f"  {row['tx_date']} {row['amount']}: held as {h['bank_ref']}"
                f" ({held_source}, from {h['import_batch']})"
            )
    if clashes:
        shown = clashes[:20] + ([f"  … and {len(clashes) - 20} more"] if len(clashes) > 20 else [])
        raise ValidationError(
            f"{bank_account} ({currency}) already holds, from another export, movements of"
            f" the same day and amount as {len(clashes)} movement(s) of this file:\n"
            + "\n".join(shown)
            + "\nImporting would store the same movements twice. Nothing was imported."
            " Import each period from one export only. If these are different movements"
            " (checked one by one), import again with --allow-lookalikes"
            " (API: allow_lookalikes=true)."
        )


def check_before_opening(conn: Connection, rows: list[dict]) -> None:
    """Refuse a file whose every movement is dated before the opening of the books.

    The books open on their first OUV entry, the opening balance taken over from the
    previous year's accounts.  A file with nothing on or after that day is a statement
    of an earlier year imported by mistake, and an import cannot be undone (its
    open point 3).  A file that straddles the opening imports as before: the first
    statement often starts in December.  Books without an OUV entry refuse nothing.
    """
    opening = conn.execute(
        "SELECT MIN(entry_date) AS d FROM journal_entries WHERE journal_code = 'OUV'"
    ).fetchone()["d"]
    last = max(r["tx_date"] for r in rows)
    if opening is None or last >= opening:
        return
    first = min(r["tx_date"] for r in rows)
    raise ValidationError(
        f"Every movement of this file ({len(rows)}, from {first} to {last}) is dated before"
        f" the opening of the books on {opening} (the OUV entry). An import cannot be"
        " undone, so nothing was imported. If these movements belong in the books,"
        " import again with --allow-before-opening (API: allow_before_opening=true)."
    )


#: Every place that points at a bank movement: a movement referenced here is in use and
#: is never removed by a replaced statement reading. ``tests/test_statements.py`` checks
#: that every foreign key to ``bank_transactions`` in the schema is listed.
_MOVEMENT_USES = (
    ("journal_entries", "bank_transaction_id", "booked"),
    ("allocations", "bank_transaction_id", "matched to a document"),
    ("open_item_settlements", "bank_transaction_id", "settling an invoice booked unpaid"),
    ("bank_transaction_implied_vat", "bank_transaction_id", "given implied VAT"),
    ("bank_transaction_implied_vat", "source_bank_transaction_id", "a source of implied VAT"),
    ("bank_transaction_offsets", "bank_transaction_id", "offset"),
    ("bank_transaction_offsets", "offset_transaction_id", "offset"),
    ("fixed_assets", "bank_transaction_id", "linked to a fixed asset"),
    ("accruals", "bank_transaction_id", "linked to an accrual"),
    ("bank_transaction_notes", "tx_id", "annotated"),
    ("entry_deletions", "bank_transaction_id", "booked before"),
    ("ai_document_check_results", "bank_transaction_id", "reviewed"),
)


def _movements_in_use(conn: Connection, ids: list[int]) -> dict[int, list[str]]:
    """Why each of ``ids`` is in use, for the movements that are."""
    marks = ",".join("?" * len(ids))
    uses: dict[int, list[str]] = defaultdict(list)
    for table, column, why in _MOVEMENT_USES:
        for row in conn.execute(
            f"SELECT DISTINCT {column} AS id FROM {table} WHERE {column} IN ({marks})", ids
        ).fetchall():
            uses[row["id"]].append(why)
    for row in conn.execute(
        "SELECT id, account_locked, doc_not_required, notes FROM bank_transactions"
        f" WHERE id IN ({marks})",
        ids,
    ).fetchall():
        if row["account_locked"]:
            uses[row["id"]].append("locked")
        if row["doc_not_required"]:
            uses[row["id"]].append("marked as needing no document")
        if row["notes"]:
            uses[row["id"]].append("annotated")
    for row in conn.execute(
        "SELECT DISTINCT entity_id FROM audit_log WHERE entity_type = 'bank_transaction'"
        f" AND entity_id IN ({marks})",
        [str(i) for i in ids],
    ).fetchall():
        uses[int(row["entity_id"])].append("changed by hand (audit log)")
    return dict(uses)


def _rows_to_replace(conn: Connection, plan: ImportPlan, *, bank_account: str) -> list[dict]:
    """The held movements a replaced reading removes — each one unused, or refuse."""
    removed = [row for holding in plan.replaced for row in holding.unlisted]
    if not removed:
        return []
    ids = [row["id"] for row in removed]
    uses = _movements_in_use(conn, ids)
    if uses:
        lines = [
            f"  {r['tx_date']} {r['amount']} ({r['bank_ref']}): {', '.join(uses[r['id']])}"
            for r in removed
            if r["id"] in uses
        ]
        raise ValidationError(
            f"{bank_account}: the held reading cannot be replaced, these of its movements"
            " are in use:\n" + "\n".join(lines) + "\nNothing was imported. Undo that use"
            " first (unbook, unmatch, remove the offset or the note), then import again."
        )
    marks = ",".join("?" * len(ids))
    snapshots = conn.execute(
        f"SELECT * FROM bank_transactions WHERE id IN ({marks}) ORDER BY id", ids
    ).fetchall()
    return [{key: row[key] for key in row.keys()} for row in snapshots]  # noqa: SIM118


def import_bank_csv(
    conn: Connection,
    csv_path: Path,
    bank_account: str,
    fmt: str,
    currency: str = "EUR",
    *,
    allow_lookalikes: bool = False,
    allow_gap: bool = False,
    replace: bool = False,
    allow_before_opening: bool = False,
    username: str | None = None,
    reason: str | None = None,
) -> ImportResult:
    """Import bank transactions from a statement file.

    Atomic: the entire file is parsed and checked first, and written in one
    transaction. If any row fails to parse or any check fails, nothing is written.
    A movement already held under the same ``bank_ref`` is skipped.

    Supported formats: 'aion', 'bnp', 'kbc', 'pleo', 'ibanfirst' (CSV;
    'pleo' and 'ibanfirst' also accept ``.xlsx`` exports), 'belfius' (PDF),
    'coda' (Febelfin CODA, every Belgian bank) and 'statement' (komptine's statement
    file, for any bank's PDF statements — see ``komptine.statements``).

    Every format refuses movements the account holds already, with the same day and
    amount, from another kind of export (:func:`check_other_exports`) — unless
    ``allow_lookalikes``, the human's statement that they are different movements.
    'coda' and 'statement' also check every statement to the cent, chain it with
    the statements held (``allow_gap`` accepts a missing statement the human cannot
    get), refuse a period held from another export, and refuse a statement held
    already under another reading — unless ``replace``, which replaces the held
    reading by the file's (audited: ``username`` and ``reason`` are mandatory) when
    none of its movements is in use yet.

    Every format also refuses a file whose movements are all dated before the
    opening of the books (:func:`check_before_opening`) — unless
    ``allow_before_opening``, the human's statement that they belong in the books.
    """

    logger.info(
        "import_bank_csv: iban=…%s fmt=%s currency=%s file=%s",
        bank_account[-4:],
        fmt,
        currency,
        csv_path.name,
    )

    ba_row = conn.execute(
        "SELECT account_code FROM bank_accounts WHERE iban = ? AND currency = ?",
        (bank_account, currency),
    ).fetchone()
    if ba_row is None:
        msg = (
            f"No bank account registered for IBAN {bank_account} ({currency}). "
            f"Register it first with: komptine bank add-account {bank_account} <account_code>"
        )
        raise ValidationError(msg)
    resolved_account_code = ba_row["account_code"]
    logger.debug("resolved GL account_code=%s", resolved_account_code)

    if (replace or allow_gap) and fmt not in STATEMENT_FORMATS:
        raise ValidationError("replace and allow_gap apply to 'coda' and 'statement' imports only")
    if replace:
        from komptine.audit import require_audit_identity

        username, reason = require_audit_identity(
            "replace a statement's reading", username=username, reason=reason
        )

    import_batch = f"{csv_path.name}:{bank_account}"

    # Phase 1: parse every row and check it against what the account holds — no writes
    checked: tuple[str, ...] = ()
    plan: ImportPlan | None = None
    removed: list[dict] = []
    if fmt in STATEMENT_FORMATS:
        statements = load_statements(csv_path, fmt, bank_account, currency, allow_gap=allow_gap)
        parsed_rows = statement_rows(
            statements, bank_account=bank_account, import_batch=import_batch
        )
        plan = plan_import(
            conn,
            statements,
            bank_account=bank_account,
            currency=currency,
            allow_gap=allow_gap,
            replace=replace,
        )
        checked = tuple(st.summary + plan.status(st) for st in statements)
        removed = _rows_to_replace(conn, plan, bank_account=bank_account)
    else:
        parsed_rows = _parse_all_rows(csv_path, bank_account, fmt, import_batch, currency)
        if not parsed_rows:
            msg = (
                f"No transactions found in file (format: {fmt}). "
                f"Check that the file is a valid {fmt.upper()} bank export."
            )
            raise ValidationError(msg)
    logger.debug("parsed %d rows from %s", len(parsed_rows), csv_path.name)

    if parsed_rows and not allow_before_opening:
        check_before_opening(conn, parsed_rows)
    if parsed_rows and not allow_lookalikes:
        check_other_exports(conn, parsed_rows, bank_account=bank_account, currency=currency)

    # Reject if any transaction written or removed falls in a closed year
    from komptine.year_close import check_year_closed

    closing = load_closing(conn)
    for y in sorted({closing.year_of(r["tx_date"]) for r in parsed_rows + removed}):
        check_year_closed(conn, y)

    # Phase 2: one transaction. The rows go in one multi-row INSERT (one SQL statement
    # = one HTTP round-trip to Turso); executemany sends one round-trip per row and is
    # ~140x slower on a remote database.
    for params in parsed_rows:
        params["account_code"] = resolved_account_code
    total = len(parsed_rows)
    logger.info("inserting %d rows", total)
    inserted = 0
    conn.commit()
    conn.execute("BEGIN")
    try:
        if removed:
            marks = ",".join("?" * len(removed))
            conn.execute(
                f"DELETE FROM bank_transactions WHERE id IN ({marks})", [r["id"] for r in removed]
            )
        counted = True
        for sql, values in _insert_statements(parsed_rows):
            cursor = conn.execute(sql, values)
            counted = counted and cursor.rowcount >= 0
            inserted += max(cursor.rowcount, 0)
        if not counted:
            inserted = total
        if plan is not None:
            record_statements(
                conn,
                plan.to_record,
                bank_account=bank_account,
                currency=currency,
                import_batch=import_batch,
            )
            _audit_replaced(
                conn, plan, removed, username=username, reason=reason, file=import_batch
            )
        conn.commit()
    except Exception:
        with contextlib.suppress(Exception):
            conn.execute("ROLLBACK")
        raise
    skipped = total - inserted
    logger.info(
        "import_bank_csv done: inserted=%d skipped=%d replaced=%d file=%s iban=…%s",
        inserted,
        skipped,
        len(removed),
        csv_path.name,
        bank_account[-4:],
    )

    _ensure_bank_fee_entities(conn, import_batch)

    # Auto-link imported transactions to entities via IBAN and alias matching
    from komptine.entities import link_bank_transactions_to_entities

    entities_linked = link_bank_transactions_to_entities(conn, import_batch)

    return ImportResult(
        inserted=inserted,
        skipped=skipped,
        import_batch=import_batch,
        entities_linked=entities_linked,
        statements=checked,
        replaced=len(removed),
    )


def _audit_replaced(
    conn: Connection,
    plan: ImportPlan,
    removed: list[dict],
    *,
    username: str | None,
    reason: str | None,
    file: str,
) -> None:
    """One audit entry per replaced statement, with every movement it removed."""
    from komptine.audit import log_audit

    for holding in plan.replaced:
        st, record = holding.statement, holding.record
        ids = {row["id"] for row in holding.unlisted}
        log_audit(
            conn,
            username,
            "replace",
            "bank_statement",
            f"{st.account}:{st.currency}:{st.key}",
            {
                "reason": {"old": None, "new": reason},
                "file": {"old": record.imported_from if record else None, "new": file},
                "balances": {
                    "old": [str(v) for v in record.balances] if record else None,
                    "new": [str(v) for v in st.balances],
                },
                "movements": {
                    "old": [row for row in removed if row["id"] in ids],
                    "new": [m.ref for m in holding.unheld],
                },
            },
        )


def get_bank_transaction(conn: Connection, tx_id: int) -> BankTransaction | None:
    """Get a bank transaction by ID."""
    row = conn.execute(
        "SELECT bt.id, bt.bank_account, bt.tx_date, bt.booking_date, bt.amount, "
        "bt.currency, bt.counterparty_name, bt.counterparty_account, "
        "bt.structured_comm, bt.free_comm, bt.bank_ref, "
        "bt.account_locked, bt.doc_not_required, bt.raw_data, bt.entity_id, bt.notes, "
        "tgt.account_code AS booked_account "
        "FROM bank_transactions bt "
        "LEFT JOIN journal_entries je ON je.bank_transaction_id = bt.id "
        "LEFT JOIN journal_entry_lines tgt ON tgt.entry_id = je.id "
        "AND tgt.account_code NOT LIKE '55%' "
        "AND tgt.id = ("
        "  SELECT MIN(jel2.id) FROM journal_entry_lines jel2 "
        "  WHERE jel2.entry_id = je.id AND jel2.account_code NOT LIKE '55%'"
        ") "
        "WHERE bt.id = ?",
        (tx_id,),
    ).fetchone()
    if row is None:
        return None
    return _row_to_transaction(row)


_UPDATABLE_FIELDS = (
    "entity_id",
    "counterparty_name",
    "counterparty_account",
    "structured_comm",
    "free_comm",
)


def _years_a_party_change_reaches(
    conn: Connection, tx_id: int, updates: dict, *args, **kwargs
) -> frozenset[int]:
    """The years that read the line's entry, when its party changes to or from payroll.

    The payroll party's payments keep their documents' VAT out of the expansion and
    of the return, and a payment's documents can be dated in another year than the
    line (``locked_years``).
    """
    from komptine.journal import _payroll_entity_id

    if "entity_id" not in updates:
        return frozenset()
    payroll = _payroll_entity_id(conn)
    if payroll is None:
        return frozenset()
    row = conn.execute("SELECT entity_id FROM bank_transactions WHERE id = ?", (tx_id,)).fetchone()
    if row is None or payroll not in (row["entity_id"], updates["entity_id"]):
        return frozenset()
    return years_read_through(conn, bank_tx_ids=[tx_id])


@holds("Changing this bank line's party", years=_years_a_party_change_reaches)
def update_bank_transaction(
    conn: Connection,
    tx_id: int,
    updates: dict,
    *,
    username: str,
    force: bool = False,
) -> BankTransaction:
    """Give a bank line its party, or fill its parsed fields; audited.

    The one writer behind ``PATCH /bank/transactions/{tx_id}`` and
    ``komptine bank set-entity``. *updates* holds any of ``entity_id``,
    ``counterparty_name``, ``counterparty_account``, ``structured_comm`` and
    ``free_comm``. Without *force* (the superuser's override: the caller checks
    the role), a parsed field may only be filled while it is empty. A counterparty
    name given without an entity takes the entity whose alias it is. Once the line
    has an entity, its counterparty IBAN is learnt for that entity.

    Args:
        conn: Database connection. The caller commits.
        tx_id: Bank transaction id.
        updates: The fields to set.
        username: Who changes the line (audited) — required, never defaulted.
        force: Overwrite parsed fields that already hold a value.

    Returns:
        The line as it now reads.

    Raises:
        ValidationError: An unknown transaction, entity or field, no field, no
            username, or a parsed field already filled without *force*.
        YearClosedError: The line is dated in a closed year.
    """
    from komptine.audit import log_audit
    from komptine.entities import find_entity_by_alias, learn_iban
    from komptine.year_close import check_year_closed_for_date

    if not (username or "").strip():
        raise ValidationError("update_bank_transaction requires a username for the audit trail")
    unknown = sorted(set(updates) - set(_UPDATABLE_FIELDS))
    if unknown:
        raise ValidationError(f"Bank transaction fields that cannot be updated: {unknown}")
    tx = get_bank_transaction(conn, tx_id)
    if tx is None:
        raise ValidationError(f"Bank transaction {tx_id} not found")
    check_year_closed_for_date(conn, tx.tx_date)
    updates = dict(updates)
    if not updates:
        raise ValidationError("No fields to update")

    if updates.get("entity_id") is not None:
        ent = conn.execute(
            "SELECT id FROM entities WHERE id = ?", (updates["entity_id"],)
        ).fetchone()
        if not ent:
            raise ValidationError(f"Entity {updates['entity_id']} not found")

    if not force:
        # Only allow setting counterparty fields when they are currently empty
        if "counterparty_name" in updates and tx.counterparty_name:
            raise ValidationError(
                f"counterparty_name is already set to {tx.counterparty_name!r}; "
                "only empty counterparty fields can be updated"
            )
        if "counterparty_account" in updates and tx.counterparty_account:
            raise ValidationError(
                f"counterparty_account is already set to {tx.counterparty_account!r}; "
                "only empty counterparty fields can be updated"
            )
        if "structured_comm" in updates and tx.structured_comm:
            raise ValidationError(
                "structured_comm is already set; only empty fields can be updated"
            )
        if "free_comm" in updates and tx.free_comm:
            raise ValidationError("free_comm is already set; only empty fields can be updated")

    # Resolve the entity when counterparty_name is set without an explicit entity_id
    if "counterparty_name" in updates and "entity_id" not in updates:
        cp_name = updates["counterparty_name"]
        if cp_name:
            entity = find_entity_by_alias(conn, cp_name)
            if entity:
                updates["entity_id"] = entity.id

    old_values = {k: getattr(tx, k, None) for k in updates}
    changes = {
        k: {"old": old_values[k], "new": v}
        for k, v in updates.items()
        if str(old_values[k] or "") != str(v or "")
    }
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(
        f"UPDATE bank_transactions SET {set_clause} WHERE id = ?",
        [*updates.values(), tx_id],
    )
    if changes:
        log_audit(conn, username.strip(), "update", "bank_transaction", tx_id, changes)

    if updates.get("entity_id") is not None:
        cp_acct = updates.get("counterparty_account", tx.counterparty_account)
        if cp_acct:
            learn_iban(conn, updates["entity_id"], cp_acct, _commit=False)

    updated = get_bank_transaction(conn, tx_id)
    if updated is None:
        raise ValidationError(f"Bank transaction {tx_id} not found")
    return updated


def set_doc_not_required(
    conn: Connection,
    tx_id: int,
    *,
    value: bool,
    username: str,
    reason: str,
) -> bool:
    """Set the per-transaction "no documentation required" (N/A) flag.

    The flag makes the transaction's document status read ``N/A`` regardless of
    allocations or account-level exemption (see ``DocExemptInfo.is_exempt``).
    It is a *documentation decision*, so it is always audited together with the
    justification: the coverage page's N/A registry surfaces the latest audit
    entry per transaction, and a flag without a stated reason is indistinguishable
    from an unexplained gap.

    Args:
        conn: Database connection. The caller commits.
        tx_id: Bank transaction id.
        value: ``True`` to mark the transaction as needing no document.
        username: Who is making the decision — required, never defaulted.
        reason: Why no document is required. Required and non-empty.

    Returns:
        ``True`` when the stored flag changed, ``False`` when it already had
        the requested value (no write, no audit entry).

    Raises:
        ValidationError: If *username* or *reason* is empty, or the transaction
            does not exist.
    """
    from komptine.audit import log_audit, require_audit_identity

    username, reason = require_audit_identity(
        "set_doc_not_required", username=username, reason=reason
    )

    row = conn.execute(
        "SELECT doc_not_required FROM bank_transactions WHERE id = ?", (tx_id,)
    ).fetchone()
    if row is None:
        raise ValidationError(f"Bank transaction {tx_id} not found")

    old_val = 1 if row["doc_not_required"] else 0
    new_val = 1 if value else 0
    if old_val == new_val:
        return False

    conn.execute(
        "UPDATE bank_transactions SET doc_not_required = ? WHERE id = ?",
        (new_val, tx_id),
    )
    log_audit(
        conn,
        username,
        "update",
        "bank_transaction",
        tx_id,
        {
            "doc_not_required": {"old": old_val, "new": new_val},
            "reason": {"old": None, "new": reason},
        },
    )
    return True


def list_bank_transactions(
    conn: Connection,
    from_date: str | None = None,
    to_date: str | None = None,
    unmatched_only: bool = False,
    entity_id: int | None = None,
    bank_account: str | None = None,
    currency: str | None = None,
) -> list[BankTransaction]:
    """List bank transactions with optional filters."""
    query = (
        "SELECT bt.id, bt.bank_account, bt.tx_date, bt.booking_date, bt.amount, "
        "bt.currency, bt.counterparty_name, bt.counterparty_account, "
        "bt.structured_comm, bt.free_comm, bt.bank_ref, "
        "bt.account_locked, bt.doc_not_required, bt.raw_data, bt.entity_id, bt.notes, "
        "tgt.account_code AS booked_account "
        "FROM bank_transactions bt "
        "LEFT JOIN journal_entries je ON je.bank_transaction_id = bt.id "
        "LEFT JOIN journal_entry_lines tgt ON tgt.entry_id = je.id "
        "AND tgt.account_code NOT LIKE '55%' "
        "AND tgt.id = ("
        "  SELECT MIN(jel2.id) FROM journal_entry_lines jel2 "
        "  WHERE jel2.entry_id = je.id AND jel2.account_code NOT LIKE '55%'"
        ") "
        "WHERE 1=1"
    )
    params: list = []

    if bank_account:
        query += " AND bt.bank_account = ?"
        params.append(bank_account)
    if currency:
        query += " AND bt.currency = ?"
        params.append(currency)
    if from_date:
        query += " AND bt.tx_date >= ?"
        params.append(from_date)
    if to_date:
        query += " AND bt.tx_date <= ?"
        params.append(to_date)
    if unmatched_only:
        query += (
            " AND bt.id NOT IN ("
            "SELECT bank_transaction_id FROM journal_entries"
            " WHERE bank_transaction_id IS NOT NULL)"
        )
    if entity_id is not None:
        query += " AND bt.entity_id = ?"
        params.append(entity_id)

    query += " ORDER BY bt.tx_date, bt.id"
    rows = conn.execute(query, params).fetchall()
    return [_row_to_transaction(r) for r in rows]
