"""Tests for the OECD SAF-T 2.00 audit-file export (komptine.saft)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.exceptions import ValidationError
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.saft import SAFT_NS, write_saft_xml


def _loc(tag: str) -> str:
    return tag.split("}")[-1]


def _find(el, tag):
    for c in el.iter():
        if _loc(c.tag) == tag:
            return c
    return None


def _all(root, tag):
    return [e for e in root.iter() if _loc(e.tag) == tag]


def test_rate_map_is_the_latest_rate_at_or_before_year_end(db_conn):
    """One bounded row per currency — never the whole daily history."""
    from komptine.saft import _rate_map

    for from_ccy, day, rate in [
        ("USD", "2025-03-01", "0.80"),
        ("USD", "2025-12-30", "0.95"),
        ("USD", "2026-01-05", "1.10"),  # after year-end — ignored
        ("GBP", "2024-11-11", "1.15"),  # prior-year rate carries forward
    ]:
        db_conn.execute(
            "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate) "
            "VALUES (?, 'EUR', ?, ?)",
            (from_ccy, day, rate),
        )
    db_conn.commit()

    rates = _rate_map(db_conn, 2025)
    assert rates["USD"] == Decimal("0.95")
    assert rates["GBP"] == Decimal("1.15")
    assert rates["EUR"] == Decimal(1)


@pytest.fixture
def saft_db(db_conn):
    """Company, accounts, a supplier, an FX rate, and EUR + GBP entries."""
    db_conn.execute("INSERT INTO company_info (key, value) VALUES ('name', 'Test Company NV')")
    db_conn.execute("INSERT INTO company_info (key, value) VALUES ('vat_number', 'BE0123.456.789')")

    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "440000", "Fournisseurs", "liability")
    add_account(db_conn, "550000", "Banque EUR", "asset")
    add_account(db_conn, "551000", "Banque GBP", "asset")
    add_account(db_conn, "611000", "Entretien", "expense")

    db_conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (1, 'Test Supplier BV', 'supplier')"
    )
    db_conn.execute(
        "INSERT INTO entity_vat_numbers (entity_id, vat_number, country_code) "
        "VALUES (1, 'BE0987654321', 'BE')"
    )
    db_conn.execute(
        "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate) "
        "VALUES ('GBP', 'EUR', '2025-12-31', '1.20')"
    )

    # Opening (OUV) — must NOT appear as a transaction in GeneralLedgerEntries.
    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550000", Decimal("10000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("10000")),
        ],
    )
    # EUR purchase.
    create_journal_entry(
        db_conn,
        "2025-01-15",
        "ACH",
        "Maintenance",
        [
            JournalEntryLine("611000", Decimal("500"), Decimal("0")),
            JournalEntryLine("440000", Decimal("0"), Decimal("500")),
        ],
    )
    # GBP purchase (native GBP both sides).
    create_journal_entry(
        db_conn,
        "2025-02-01",
        "ACH",
        "UK maintenance",
        [
            JournalEntryLine(
                "611000",
                Decimal("100"),
                Decimal("0"),
                original_currency="GBP",
                original_amount=Decimal("100"),
            ),
            JournalEntryLine(
                "551000",
                Decimal("0"),
                Decimal("100"),
                original_currency="GBP",
                original_amount=Decimal("100"),
            ),
        ],
    )
    # Payment.
    create_journal_entry(
        db_conn,
        "2025-02-15",
        "FIN",
        "Pay supplier",
        [
            JournalEntryLine("440000", Decimal("500"), Decimal("0")),
            JournalEntryLine("550000", Decimal("0"), Decimal("500")),
        ],
    )
    db_conn.commit()
    return db_conn


def test_saft_basic_structure_and_header(saft_db, tmp_path):
    out = tmp_path / "saft.xml"
    write_saft_xml(saft_db, out, 2025)

    assert out.exists()
    root = ET.parse(out).getroot()
    assert _loc(root.tag) == "AuditFile"
    assert root.tag == f"{{{SAFT_NS}}}AuditFile"

    header = _find(root, "Header")
    assert _find(header, "AuditFileVersion").text == "2.00"
    assert _find(header, "AuditFileCountry").text == "BE"
    assert _find(header, "DefaultCurrencyCode").text == "EUR"
    company = _find(header, "Company")
    assert _find(company, "Name").text == "Test Company NV"
    # 'BE0123.456.789' -> 'BE0123456789' (dots stripped)
    assert _find(company, "RegistrationNumber").text == "BE0123456789"
    assert _find(header, "SelectionStartDate").text == "2025-01-01"
    assert _find(header, "SelectionEndDate").text == "2025-12-31"


@pytest.mark.parametrize(("name", "shown"), [(None, "Komptine"), ("Exemple", "Exemple")])
def test_the_software_is_named_by_the_display_name(saft_db, tmp_path, monkeypatch, name, shown):
    """A deployment named otherwise writes its own name in the SAF-T's software fields."""
    if name is None:
        monkeypatch.delenv("KOMPTINE_DISPLAY_NAME", raising=False)
    else:
        monkeypatch.setenv("KOMPTINE_DISPLAY_NAME", name)
    out = tmp_path / "saft.xml"
    write_saft_xml(saft_db, out, 2025)
    header = _find(ET.parse(out).getroot(), "Header")
    for tag in ("SoftwareCompanyName", "SoftwareID", "SoftwareVersion"):
        assert _find(header, tag).text == shown, tag
    assert _find(header, "HeaderComment").text.startswith(f"Generated by {shown}. ")


def test_gl_accounts_and_type_mapping(saft_db, tmp_path):
    out = tmp_path / "saft.xml"
    write_saft_xml(saft_db, out, 2025)
    root = ET.parse(out).getroot()

    by_id = {_find(a, "AccountID").text: a for a in _all(root, "Account")}
    assert "100" in by_id and "611000" in by_id
    # equity -> Bilan, expense -> Compte de résultat
    assert _find(by_id["100"], "AccountType").text == "Bilan"
    assert _find(by_id["611000"], "AccountType").text == "Compte de résultat"
    # capital is a credit balance
    assert _find(by_id["100"], "ClosingCreditBalance") is not None


def test_suppliers_master(saft_db, tmp_path):
    out = tmp_path / "saft.xml"
    res = write_saft_xml(saft_db, out, 2025)
    root = ET.parse(out).getroot()

    suppliers = _all(root, "Supplier")
    assert res.suppliers == len(suppliers) == 1
    s = suppliers[0]
    assert _find(s, "Name").text == "Test Supplier BV"
    assert _find(s, "RegistrationNumber").text == "BE0987654321"


def test_opening_journal_excluded_from_entries(saft_db, tmp_path):
    out = tmp_path / "saft.xml"
    res = write_saft_xml(saft_db, out, 2025)
    root = ET.parse(out).getroot()

    journal_ids = {_find(j, "JournalID").text for j in _all(root, "Journal")}
    assert "OUV" not in journal_ids
    assert {"ACH", "FIN"} <= journal_ids
    # 2 ACH + 1 FIN transactions; opening excluded
    assert res.transactions == 3


def test_fx_line_translated_to_eur(saft_db, tmp_path):
    out = tmp_path / "saft.xml"
    res = write_saft_xml(saft_db, out, 2025)
    root = ET.parse(out).getroot()

    # find a GBP amount element
    gbp = None
    for amt in [*_all(root, "DebitAmount"), *_all(root, "CreditAmount")]:
        if _find(amt, "CurrencyCode").text == "GBP":
            gbp = amt
            break
    assert gbp is not None
    assert _find(gbp, "CurrencyAmount").text == "100.00"
    assert _find(gbp, "Amount").text == "120.00"  # 100 GBP * 1.20
    assert _find(gbp, "ExchangeRate").text.startswith("1.2")
    assert res.fx_lines == 2  # both legs of the GBP entry


def test_result_warns_on_missing_address(saft_db, tmp_path):
    res = write_saft_xml(saft_db, tmp_path / "saft.xml", 2025)
    assert any("address" in w.lower() for w in res.warnings)


def test_a_liability_position_closes_on_the_credit_side(db_conn, tmp_path):
    """Opening and closing are the trial balance's, signed: a USD loan is a credit.

    The export does not replace them with the position register's unsigned
    carrying: a liability position would land on the debit side and the
    file's balances would not net to zero.
    """
    from komptine.positions import create_position

    db_conn.execute("INSERT INTO company_info (key, value) VALUES ('name', 'Alpha NV')")
    add_account(db_conn, "174000", "Emprunt USD", "liability")
    add_account(db_conn, "551100", "Banque USD", "asset")
    db_conn.execute(
        "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate) "
        "VALUES ('USD', 'EUR', '2025-12-31', '0.95')"
    )
    usd = {"original_currency": "USD", "original_amount": Decimal("1000")}
    create_journal_entry(
        db_conn,
        "2025-03-01",
        "FIN",
        "USD loan received",
        [
            JournalEntryLine("551100", Decimal("1000"), Decimal("0"), **usd),
            JournalEntryLine("174000", Decimal("0"), Decimal("1000"), **usd),
        ],
    )
    for code in ("551100", "174000"):
        create_position(
            db_conn, code, "USD", "2025-03-01", Decimal("1000"), Decimal("0.90"), "mark_to_market"
        )
    db_conn.commit()

    out = tmp_path / "saft.xml"
    write_saft_xml(db_conn, out, 2025)
    closing = {
        _find(a, "AccountID").text: [(_loc(c.tag), c.text) for c in a if "Closing" in c.tag]
        for a in _all(ET.parse(out).getroot(), "Account")
    }
    assert closing["551100"] == [("ClosingDebitBalance", "950.00")]
    assert closing["174000"] == [("ClosingCreditBalance", "950.00")]


def test_a_later_year_opens_at_the_previous_closing(saft_db, tmp_path):
    """2026's bank opens at its 2025 closing (10 000 - 500 paid), not at the takeover OUV."""
    create_journal_entry(
        saft_db,
        "2026-03-01",
        "ACH",
        "Maintenance",
        [
            JournalEntryLine("611000", Decimal("200"), Decimal("0")),
            JournalEntryLine("550000", Decimal("0"), Decimal("200")),
        ],
    )
    saft_db.commit()
    out = tmp_path / "saft.xml"
    write_saft_xml(saft_db, out, 2026)
    bank = next(
        a
        for a in _all(ET.parse(out).getroot(), "Account")
        if _find(a, "AccountID").text == "550000"
    )
    assert _find(bank, "OpeningDebitBalance").text == "9500.00"
    assert _find(bank, "ClosingDebitBalance").text == "9300.00"


def test_decimal_conversion_rejects_invalid_values():
    from komptine.saft import _d

    assert _d(None) == Decimal(0)
    assert _d("") == Decimal(0)
    assert _d("12.50") == Decimal("12.50")
    for value in ("not a number", "21%", "NaN", "Infinity", "-Infinity", "sNaN"):
        with pytest.raises(ValidationError, match="Invalid decimal value"):
            _d(value)


def test_a_rate_that_is_not_a_number_names_its_document(saft_db, tmp_path):
    """A voided 2019 document refuses the 2025 export, and the message says which."""
    saft_db.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, is_void) VALUES ('doc_rate_2019', 'ch_rate_2019', 'purchase_invoice', "
        "'Alpha NV', 'F-2019-1', '2019-03-01', '100.00', '21.00', '121.00', 'f.pdf', 1)"
    )
    saft_db.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('doc_rate_2019', '21%', '100.00', '21.00', '81')"
    )
    saft_db.commit()

    expected = r"document_vat_lines of document doc_rate_2019, vat_rate '21%' \(grid 81\)"
    with pytest.raises(ValidationError, match=expected):
        write_saft_xml(saft_db, tmp_path / "saft.xml", 2025)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "12,50"])
def test_an_amount_that_is_not_a_number_names_its_line(saft_db, tmp_path, value):
    line = saft_db.execute(
        "SELECT jel.id FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE je.entry_date LIKE '2025%' AND je.journal_code != 'OUV' "
        "AND jel.debit NOT IN ('0', '0.00') ORDER BY jel.id LIMIT 1"
    ).fetchone()[0]
    saft_db.execute("UPDATE journal_entry_lines SET debit = ? WHERE id = ?", (value, line))
    saft_db.commit()

    with pytest.raises(ValidationError, match=rf"journal_entry_lines {line}, debit is '{value}'"):
        write_saft_xml(saft_db, tmp_path / "saft.xml", 2025)


def _bank_entry(conn, tx_id: int, entity_id: int, amount: str, day: str) -> None:
    """A FIN entry for a bank movement of *entity_id* (positive: money received)."""
    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, 'BE00', ?, ?, ?, ?, 'b1', '550000', ?)",
        (tx_id, day, day, amount, f"REF{tx_id}", entity_id),
    )
    value = Decimal(amount)
    other = "700000" if value > 0 else "611000"
    lines = [
        JournalEntryLine("550000", max(value, Decimal(0)), max(-value, Decimal(0))),
        JournalEntryLine(other, max(-value, Decimal(0)), max(value, Decimal(0))),
    ]
    create_journal_entry(conn, day, "FIN", f"Bank {tx_id}", lines, bank_transaction_id=tx_id)


def test_customers_come_before_suppliers_and_entries_name_their_party(saft_db, tmp_path):
    """The export has a <Customers> section, and customers are not written as suppliers."""
    add_account(saft_db, "700000", "Ventes", "income")
    saft_db.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES "
        "(2, 'Client Exemple SRL', 'customer'), (3, 'Alpha Deux NV', 'both')"
    )
    _bank_entry(saft_db, 101, 2, "1210.00", "2025-03-01")  # a customer pays
    _bank_entry(saft_db, 102, 3, "300.00", "2025-03-05")  # the both-sided party pays us
    _bank_entry(saft_db, 103, 3, "-50.00", "2025-03-09")  # and the company pays it
    saft_db.commit()

    out = tmp_path / "saft.xml"
    res = write_saft_xml(saft_db, out, 2025)
    root = ET.parse(out).getroot()

    master = [_loc(c.tag) for c in _find(root, "MasterFiles")]
    assert master.index("Customers") < master.index("Suppliers") < master.index("TaxTable")
    customers = {_find(c, "CustomerID").text: c for c in _all(root, "Customer")}
    assert set(customers) == {"2", "3"} and res.customers == 2
    assert _find(customers["2"], "AccountID").text == "400000"
    suppliers = {_find(s, "SupplierID").text for s in _all(root, "Supplier")}
    assert suppliers == {"1", "3"} and res.suppliers == 2

    def party(description):
        (tx,) = [
            t for t in _all(root, "Transaction") if _find(t, "Description").text == description
        ]
        tags = {_loc(c.tag): c.text for c in tx if _loc(c.tag) in ("CustomerID", "SupplierID")}
        line_tags = {
            _loc(c.tag) for ln in _all(tx, "Line") for c in ln if _loc(c.tag).endswith("ID")
        } - {"RecordID", "AccountID"}
        return tags, line_tags

    assert party("Bank 101") == ({"CustomerID": "2"}, {"CustomerID"})
    assert party("Bank 102") == ({"CustomerID": "3"}, {"CustomerID"})
    assert party("Bank 103") == ({"SupplierID": "3"}, {"SupplierID"})
