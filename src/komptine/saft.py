"""OECD SAF-T 2.00 audit-file export (Belgian flavour).

komptine is a **native-multi-currency ledger**: journal lines are booked in their own
currency (``debit``/``credit`` hold the native amount; ``original_currency`` /
``original_amount`` tag non-EUR lines), and EUR values for non-EUR *accounts* are
derived from ``positions`` at period-end — never posted per transaction. The OECD
SAF-T format, by contrast, expects a single functional currency (EUR) with a per-line
FX translation (``Amount`` in EUR, ``CurrencyCode`` / ``CurrencyAmount`` for the
original, ``ExchangeRate``). komptine does not store a per-transaction EUR rate.

This exporter therefore makes these choices:

* **GL account balances** (``MasterFiles/GeneralLedgerAccounts``) are the trial
  balance's, in EUR: it values non-EUR accounts at their signed ``positions`` carrying
  (a liability stays a credit) — directly comparable to another system's SAF-T.
* **GL entry amounts** (``GeneralLedgerEntries``) are emitted in EUR (``Amount``), with the
  original currency/amount kept in ``CurrencyCode`` / ``CurrencyAmount`` and the rate in
  ``ExchangeRate``. Single-currency lines translate at the period-end rate. A *cross-currency*
  entry — one foreign leg against a EUR cash leg, e.g. an internal FX conversion — would not
  balance in EUR at one period-end rate, so it is **anchored on the EUR cash leg** (the real
  cash) and its foreign leg shown at the entry's *implied deal rate* (``EUR cash / foreign
  amount``). Every transaction then balances and ``TotalDebit == TotalCredit``. The period-end
  revaluation of the foreign balance is reflected in the account *balances* (via positions),
  not re-posted as a transaction, so the two sections stay consistent.
* **VAT** lives on the source documents (derived at read time), not on journal lines, so
  line-level ``TaxInformation`` is not emitted (komptine books gross 2-line entries).

The opening journal (``OUV``) is not emitted as transactions; its effect is carried in
the accounts' opening balances, matching how other SAF-T producers present openings.

A file covers one exercise. ``Period`` is the month of the exercise, 1 to 12, and
``PeriodYear`` the year it closes in: closing on 30 June 2026, July 2025 is period 1 of 2026.
"""

from __future__ import annotations

import datetime as _dt
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from komptine.branding import display_name
from komptine.db import Connection
from komptine.exceptions import ValidationError
from komptine.exercise import exercise_end, load_closing
from komptine.reports import trial_balance
from komptine.utils import decimal_or_zero as _d

SAFT_NS = "urn:OECD:StandardAuditFile-Taxation/2.00"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"

# komptine journal_code -> (SAF-T Journal Type, human description). OUV is intentionally
# absent: opening balances are represented in the account opening balances instead.
_JOURNAL_META: dict[str, tuple[str, str]] = {
    "ACH": ("22", "Achats / Purchases"),
    "VEN": ("91", "Ventes / Sales"),
    "FIN": ("12", "Banque / Bank"),
    "OD": ("90", "Opérations diverses"),
}

_BILAN_TYPES = {"asset", "liability", "equity"}


@dataclass
class SaftResult:
    """Summary of a SAF-T export, for CLI echo / tests."""

    accounts: int = 0
    customers: int = 0
    suppliers: int = 0
    transactions: int = 0
    lines: int = 0
    total_debit: Decimal = Decimal(0)
    total_credit: Decimal = Decimal(0)
    fx_lines: int = 0
    warnings: list[str] = field(default_factory=list)


def _money(d: Decimal) -> str:
    return f"{d.quantize(Decimal('0.01')):.2f}"


def _sub(parent: ET.Element, tag: str, text: object | None = None) -> ET.Element:
    el = ET.SubElement(parent, f"{{{SAFT_NS}}}{tag}")
    if text is not None:
        el.text = str(text)
    return el


def _company_info(conn: Connection) -> dict[str, str]:
    return {
        r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM company_info").fetchall()
    }


def _registration_number(value: str) -> str:
    """Keep the country prefix when supplied and strip separators."""
    return (value or "").replace(".", "").replace(" ", "")


def _build_header(
    root: ET.Element, ci: dict[str, str], period: tuple[str, str], warnings: list[str]
) -> None:
    h = _sub(root, "Header")
    _sub(h, "AuditFileVersion", "2.00")
    _sub(h, "AuditFileCountry", "BE")
    _sub(h, "AuditFileDateCreated", _dt.date.today().isoformat())
    # The software as the deployment names it (KOMPTINE_DISPLAY_NAME, branding.py).
    software = display_name()
    _sub(h, "SoftwareCompanyName", software)
    _sub(h, "SoftwareID", software)
    _sub(h, "SoftwareVersion", ci.get("software_version", software))

    company = _sub(h, "Company")
    # Keep VAT identification where recorded. Without it, use the enterprise
    # number as such, never adding a VAT prefix to an unregistered business.
    registration = _registration_number(ci.get("vat_number") or ci.get("enterprise_number", ""))
    if not ci.get("name") or not registration:
        warnings.append("Header identification incomplete. Missing name or registration number.")
    _sub(company, "RegistrationNumber", registration)
    _sub(company, "Name", ci.get("name", ""))
    addr = _sub(company, "Address")
    _sub(addr, "StreetName", ci.get("address_street", "n/a"))
    _sub(addr, "City", ci.get("address_city", "n/a"))
    _sub(addr, "PostalCode", ci.get("address_postal", "n/a"))
    if ci.get("address_region"):
        _sub(addr, "Region", ci["address_region"])
    _sub(addr, "Country", ci.get("address_country", "BE"))
    _sub(addr, "AddressType", "StreetAddress")
    contact = _sub(company, "Contact")
    cp = _sub(contact, "ContactPerson")
    _sub(cp, "FirstName", ci.get("contact_first", "n/a"))
    _sub(cp, "LastName", ci.get("contact_last", "n/a"))
    _sub(contact, "Telephone", ci.get("contact_phone", "n/a"))
    _sub(contact, "Email", ci.get("contact_email", "n/a"))
    if not ci.get("address_street"):
        warnings.append(
            "company_info has no address_* keys; emitted placeholders in Header/Company/Address"
        )

    _sub(h, "DefaultCurrencyCode", "EUR")
    sel = _sub(h, "SelectionCriteria")
    _sub(sel, "SelectionStartDate", period[0])
    _sub(sel, "SelectionEndDate", period[1])
    _sub(
        h,
        "HeaderComment",
        f"Generated by {display_name()}. GL account balances are in EUR (non-EUR accounts valued at"
        " "
        "period-end via the positions sub-ledger). GL entry amounts are in EUR: "
        "single-currency lines at the period-end rate; a cross-currency entry (a foreign "
        "leg against a EUR cash leg, e.g. an internal FX conversion) is anchored on the EUR "
        "cash leg and its foreign leg shown at the entry's implied deal rate, so every "
        "transaction balances and TotalDebit equals TotalCredit. The original currency and "
        "amount are kept in CurrencyCode/CurrencyAmount. The period-end revaluation of "
        "foreign balances is carried in the account balances (positions), not as "
        "transactions. Opening balances are carried in the account opening balances, not as "
        "transactions. VAT is derived at read time from the source documents (not posted as "
        "journal lines), so line-level TaxInformation is not emitted.",
    )
    _sub(h, "TaxAccountingBasis", "Comptabilité")


def _rate_map(conn: Connection, year: int) -> dict[str, Decimal]:
    """Latest known {currency: rate-to-EUR} at or before *year*-end.

    komptine stores period-end rates (the same basis ``positions`` uses to value FX
    accounts), not per-transaction rates, so the whole year is translated at the
    period-end rate. EUR is always 1.
    """
    rates: dict[str, Decimal] = {}
    # One row per currency, aggregated server-side: the unbounded ≤year-end
    # scan pulled the whole daily history and broke the libsql transport at
    # full-ECB row counts.
    for r in conn.execute(
        "SELECT e.from_currency f, e.rate, e.rate_date d FROM exchange_rates e "
        "JOIN (SELECT from_currency c, MAX(rate_date) d FROM exchange_rates "
        "      WHERE to_currency = 'EUR' AND rate_date <= ? "
        "      GROUP BY from_currency) latest "
        "ON e.from_currency = latest.c AND e.rate_date = latest.d "
        "AND e.to_currency = 'EUR'",
        (exercise_end(conn, year),),
    ).fetchall():
        rates[r["f"]] = _number(r["rate"], f"exchange_rates {r['f']}/EUR of {r['d']}, rate")
    rates["EUR"] = Decimal(1)
    return rates


def _build_gl_accounts(
    root_master: ET.Element, conn: Connection, year: int, warnings: list[str]
) -> int:
    acct_meta = {
        r["code"]: (r["label"], r["account_type"])
        for r in conn.execute("SELECT code, label, account_type FROM accounts").fetchall()
    }
    gl = _sub(root_master, "GeneralLedgerAccounts")
    count = 0
    # The trial balance already values position-carried accounts at their
    # signed EUR carrying, and raises when it cannot.
    from_date, to_date = load_closing(conn).bounds(year)
    for r in trial_balance(conn, from_date=from_date, to_date=to_date):
        code = r.account_code
        opening = r.opening_debit - r.opening_credit
        closing = r.closing_debit - r.closing_credit
        moved = (r.period_debit - r.period_credit) != 0
        if opening == 0 and closing == 0 and not moved:
            continue
        label, atype = acct_meta.get(code, (r.account_label, ""))
        acc = _sub(gl, "Account")
        _sub(acc, "AccountID", code)
        _sub(acc, "AccountDescription", label or code)
        # StandardAccountID is required by the OECD 2.00 schema. komptine's chart of accounts
        # IS the Belgian PCMN (the national standard chart), so the code is its own standard
        # mapping; emit it verbatim rather than a placeholder.
        _sub(acc, "StandardAccountID", code)
        _sub(acc, "AccountType", "Bilan" if atype in _BILAN_TYPES else "Compte de résultat")
        if opening >= 0:
            _sub(acc, "OpeningDebitBalance", _money(opening))
        else:
            _sub(acc, "OpeningCreditBalance", _money(-opening))
        if closing >= 0:
            _sub(acc, "ClosingDebitBalance", _money(closing))
        else:
            _sub(acc, "ClosingCreditBalance", _money(-closing))
        count += 1
    return count


def _build_parties(root_master: ET.Element, conn: Connection, role: str) -> set[int]:
    """``<Customers>`` (role ``customer``) or ``<Suppliers>`` (``supplier``), ``both`` in each.

    An entity's type comes from its documents (``entities.note_party_role``): a sale's
    party is a customer, any other document's a supplier.
    """
    tag, account = {"customer": ("Customer", "400000"), "supplier": ("Supplier", "440000")}[role]
    group = _sub(root_master, f"{tag}s")
    ids: set[int] = set()
    rows = conn.execute(
        "SELECT e.id, e.name, "
        "(SELECT vat_number FROM entity_vat_numbers v WHERE v.entity_id = e.id LIMIT 1) vat, "
        "(SELECT country_code FROM entity_vat_numbers v WHERE v.entity_id = e.id LIMIT 1) cc "
        "FROM entities e WHERE e.entity_type IN (?, 'both') ORDER BY e.name",
        (role,),
    ).fetchall()
    for r in rows:
        ids.add(r["id"])
        s = _sub(group, tag)
        _sub(s, "Name", r["name"])
        addr = _sub(s, "Address")
        _sub(addr, "Country", (r["cc"] or "BE"))
        _sub(addr, "AddressType", "StreetAddress")
        _sub(s, f"{tag}ID", r["id"])
        _sub(s, "AccountID", account)
        if r["vat"]:
            _sub(s, "RegistrationNumber", _registration_number(r["vat"]))
    return ids


def _party_tag(
    entity_id: int | None, amount: object, customer_ids: set[int], supplier_ids: set[int]
) -> str | None:
    """``CustomerID``, ``SupplierID`` or None for an entry's bank-line party.

    An entity on both sides is a customer for money received, a supplier for money paid.
    """
    if not entity_id:
        return None
    customer, supplier = entity_id in customer_ids, entity_id in supplier_ids
    if customer and supplier:
        received = _number(amount, f"bank_transactions of entity {entity_id}, amount") > 0
        return "CustomerID" if received else "SupplierID"
    if customer:
        return "CustomerID"
    if supplier:
        return "SupplierID"
    return None


def _number(value: object, where: str) -> Decimal:
    """``value`` as a Decimal; one that is not a number refuses the export, naming its row.

    The tax table reads every year's VAT lines, voided documents included, so one bad
    old row stops every year's export: the message must say where it is.
    """
    try:
        return _d(value)
    except ValidationError as e:
        raise ValidationError(f"SAF-T export: {where} is {value!r}, not a number") from e


def _tax_percentage(conn: Connection, row) -> Decimal:
    """A grid's VAT rate; a rate that is not a number names the documents carrying it."""
    try:
        return _d(row["vat_rate"])
    except ValidationError as e:
        documents = [
            d["document_id"]
            for d in conn.execute(
                "SELECT DISTINCT document_id FROM document_vat_lines "
                "WHERE vat_grid_code = ? AND vat_rate = ? ORDER BY document_id LIMIT 3",
                (row["vat_grid_code"], row["vat_rate"]),
            ).fetchall()
        ]
        where = f"document_vat_lines of document {', '.join(documents)}"
        raise ValidationError(
            f"SAF-T export: {where}, vat_rate {row['vat_rate']!r} (grid "
            f"{row['vat_grid_code']}) is not a number"
        ) from e


def _build_tax_table(root_master: ET.Element, conn: Connection) -> None:
    tt = _sub(root_master, "TaxTable")
    entry = _sub(tt, "TaxTableEntry")
    _sub(entry, "TaxType", "TVA")
    _sub(entry, "Description", "Taxe sur la valeur ajoutée")
    rates = conn.execute(
        "SELECT DISTINCT vat_grid_code, vat_rate FROM document_vat_lines "
        "WHERE vat_grid_code IS NOT NULL AND vat_grid_code <> '' ORDER BY vat_grid_code"
    ).fetchall()
    seen = set()
    for r in rates:
        code = str(r["vat_grid_code"])
        if code in seen:
            continue
        seen.add(code)
        det = _sub(entry, "TaxCodeDetails")
        _sub(det, "TaxCode", code)
        _sub(det, "Description", f"Grid {code}")
        _sub(det, "TaxPercentage", str(_tax_percentage(conn, r)))
        _sub(det, "Country", "BE")
    if not seen:  # fallback: standard Belgian rates
        for pct in ("0", "0.06", "0.12", "0.21"):
            det = _sub(entry, "TaxCodeDetails")
            _sub(det, "TaxCode", pct)
            _sub(det, "Description", f"BE {pct}")
            _sub(det, "TaxPercentage", pct)
            _sub(det, "Country", "BE")


def _build_gl_entries(
    root: ET.Element,
    conn: Connection,
    year: int,
    customer_ids: set[int],
    supplier_ids: set[int],
    rates: dict[str, Decimal],
    result: SaftResult,
) -> None:
    closing = load_closing(conn)
    entries = conn.execute(
        "SELECT j.id, j.entry_date, j.journal_code, j.description, j.created_at, bt.entity_id, "
        "bt.amount AS bt_amount "
        "FROM journal_entries j LEFT JOIN bank_transactions bt ON bt.id = j.bank_transaction_id "
        f"WHERE {closing.sql_year('j.entry_date')} = ? AND j.journal_code <> 'OUV' "
        "ORDER BY j.journal_code, j.entry_date, j.id",
        (year,),
    ).fetchall()

    by_journal: dict[str, list] = {}
    for e in entries:
        by_journal.setdefault(e["journal_code"], []).append(e)

    gle = _sub(root, "GeneralLedgerEntries")
    n_entries = _sub(gle, "NumberOfEntries")
    td = _sub(gle, "TotalDebit")
    tc = _sub(gle, "TotalCredit")

    for code, ents in by_journal.items():
        jtype, jdesc = _JOURNAL_META.get(code, ("90", code))
        jnl = _sub(gle, "Journal")
        _sub(jnl, "JournalID", code)
        _sub(jnl, "Description", jdesc)
        _sub(jnl, "Type", jtype)
        for e in ents:
            eid = e["id"]
            edate = e["entry_date"][:10]
            sysdate = (e["created_at"] or e["entry_date"])[:10]
            tx = _sub(jnl, "Transaction")
            _sub(tx, "TransactionID", f"{code}-{eid}")
            _sub(tx, "Period", closing.month_of(edate))
            _sub(tx, "PeriodYear", year)
            _sub(tx, "TransactionDate", edate)
            _sub(tx, "Description", e["description"] or jdesc)
            _sub(tx, "SystemEntryDate", sysdate)
            _sub(tx, "GLPostingDate", edate)
            party = _party_tag(e["entity_id"], e["bt_amount"], customer_ids, supplier_ids)
            if party:
                _sub(tx, party, e["entity_id"])
            lines = conn.execute(
                "SELECT id, account_code, debit, credit, original_currency, "
                "original_amount, description "
                "FROM journal_entry_lines WHERE entry_id = ? ORDER BY id",
                (eid,),
            ).fetchall()
            # Compute each line's EUR value first. komptine stores native amounts with only a
            # period-end rate, so a cross-currency entry (one foreign leg against a EUR cash
            # leg, e.g. an internal FX conversion) won't balance in EUR at the period-end
            # rate. Anchor such an entry on the EUR cash leg(s) — the real cash — and show the
            # single foreign leg at the entry's own implied (deal) rate, so the transaction
            # balances exactly and ExchangeRate is the actual conversion rate. The period-end
            # revaluation of the foreign balance lives in the account balances (positions).
            prepared = []  # [ln, side, native, cur, eur, rate]
            eur_debit = eur_credit = Decimal(0)
            foreign: list[list] = []
            for ln in lines:
                debit = _number(ln["debit"], f"journal_entry_lines {ln['id']}, debit")
                credit = _number(ln["credit"], f"journal_entry_lines {ln['id']}, credit")
                side = "DebitAmount" if debit and not credit else "CreditAmount"
                native = debit if side == "DebitAmount" else credit
                cur = ln["original_currency"] or "EUR"
                if cur == "EUR":
                    if side == "DebitAmount":
                        eur_debit += native
                    else:
                        eur_credit += native
                    prepared.append([ln, side, native, cur, native, Decimal(1)])
                else:
                    rate = rates.get(cur, Decimal(1))
                    row = [ln, side, native, cur, native * rate, rate]
                    prepared.append(row)
                    foreign.append(row)
            if len(foreign) == 1 and (eur_debit or eur_credit):
                row = foreign[0]
                fside, fnative = row[1], row[2]
                want = eur_credit - eur_debit if fside == "DebitAmount" else eur_debit - eur_credit
                if want > 0 and fnative > 0:  # the EUR equivalent that balances the entry
                    row[4] = want
                    row[5] = want / fnative
            for ln, side, native, cur, eur, rate in prepared:
                if cur != "EUR":
                    result.fx_lines += 1
                line_el = _sub(tx, "Line")
                _sub(line_el, "RecordID", ln["id"])
                _sub(line_el, "AccountID", ln["account_code"])
                if party:
                    _sub(line_el, party, e["entity_id"])
                _sub(line_el, "Description", ln["description"] or e["description"] or jdesc)
                amt_el = _sub(line_el, side)
                _sub(amt_el, "Amount", _money(eur))
                _sub(amt_el, "CurrencyCode", cur)
                _sub(amt_el, "CurrencyAmount", _money(native))
                _sub(amt_el, "ExchangeRate", f"{rate:.8f}")
                if side == "DebitAmount":
                    result.total_debit += eur
                else:
                    result.total_credit += eur
                result.lines += 1
            result.transactions += 1

    n_entries.text = str(result.transactions)
    td.text = _money(result.total_debit)
    tc.text = _money(result.total_credit)


def write_saft_xml(conn: Connection, output_path: str | Path, year: int) -> SaftResult:
    """Write an OECD SAF-T 2.00 audit file for the exercise *year* to *output_path*.

    Returns a :class:`SaftResult` summarising counts/totals and any warnings.
    """
    output_path = Path(output_path)
    result = SaftResult()
    ci = _company_info(conn)

    ET.register_namespace("", SAFT_NS)
    ET.register_namespace("xsi", XSI_NS)
    root = ET.Element(f"{{{SAFT_NS}}}AuditFile")

    _build_header(root, ci, load_closing(conn).bounds(year), result.warnings)
    master = _sub(root, "MasterFiles")
    result.accounts = _build_gl_accounts(master, conn, year, result.warnings)
    # The OECD schema's order: Customers, then Suppliers, then the TaxTable.
    customer_ids = _build_parties(master, conn, "customer")
    supplier_ids = _build_parties(master, conn, "supplier")
    result.customers = len(customer_ids)
    result.suppliers = len(supplier_ids)
    _build_tax_table(master, conn)
    _build_gl_entries(root, conn, year, customer_ids, supplier_ids, _rate_map(conn, year), result)

    ET.indent(root, space="  ")
    ET.ElementTree(root).write(output_path, encoding="utf-8", xml_declaration=True)
    return result
