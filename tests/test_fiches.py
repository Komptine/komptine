"""Tests for the 281.50 / 325.50 Belcotax fee-fiches generator (komptine.fiches)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.db import get_memory_connection, init_db
from komptine.exceptions import KomptineError, ValidationError
from komptine.fiches import (
    ISO_TO_NIS,
    NIS_TO_ISO,
    BeneficiaryIdentity,
    FeeAccounts,
    Fiche,
    FichesResult,
    FiledFiche,
    compute_fiches,
    fee_accounts,
    is_fee_account,
    is_fiches_filed,
    load_all_fiches_filing_data,
    load_fiches_filing_data,
    mark_fiches_filed,
    parse_belcotax_xml,
    save_fiches_filing_data,
    seed_beneficiaries_from_belcotax_xml,
    write_belcotax_xml,
    write_fiches_xml,
)
from komptine.journal import JournalEntryLine, create_journal_entry
from tests.synthetic import fake_vat

YEAR = 2025
#: The filing company's enterprise number (synthetic, tests/synthetic.py).
FILER_KBO = fake_vat(3).removeprefix("BE")

_ACCOUNTS = [
    ("550000", "Banque EUR", "asset"),
    ("550300", "Banque USD", "asset"),
    ("550400", "Banque GBP", "asset"),
    ("550500", "Banque NOK", "asset"),
    ("603000", "Sous-traitance", "expense"),
    ("613910", "Honoraires", "expense"),
    ("616000", "Assurances", "expense"),
    ("618000", "Rémunération administrateur", "expense"),
    ("618200", "Honoraires consultants", "expense"),
    ("416100", "Créances refacturation", "asset"),
]


@pytest.fixture
def fdb(db_conn):
    """Accounts + company identity; entities/txs are created per test."""
    for code, label, typ in _ACCOUNTS:
        add_account(db_conn, code, label, typ)
    for key, value in [
        ("name", "Gamma SA"),
        ("vat_number", f"BE{FILER_KBO[:4]}.{FILER_KBO[4:7]}.{FILER_KBO[7:]}"),
        ("address_street", "Rue de l'Exemple 1"),
        ("address_postal", "1000"),
        ("address_city", "Bruxelles"),
        ("contact_phone", "0470000000"),
        ("contact_first", "Jean"),
        ("contact_last", "Exemple"),
        ("contact_email", "jean.exemple@exemple.test"),
        # The chart of these tests books fees on 613910 and the director on 618000.
        ("fiche_fee_accounts", "613910"),
        ("fiche_non_fee_accounts", "618000"),
    ]:
        db_conn.execute("INSERT INTO company_info (key, value) VALUES (?, ?)", (key, value))
    db_conn.commit()
    return db_conn


def _entity(conn, eid: int, name: str) -> None:
    conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (?, ?, 'supplier')", (eid, name)
    )


_TX_SEQ = iter(range(1000, 100000))


def _tx(
    conn,
    date: str,
    amount: str,
    entity_id: int | None,
    account: str,
    *,
    currency: str = "EUR",
    cash: str = "550000",
    extra_legs: list[tuple[str, Decimal]] | None = None,
) -> int:
    """Insert a bank tx + its (gross, 2-line) journal entry.

    ``amount`` is the signed bank amount (outflow negative). ``extra_legs``
    adds further nature legs [(account, signed_native)] for mixed entries.
    """
    txid = next(_TX_SEQ)
    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
        "currency, entity_id, account_code, import_batch) "
        "VALUES (?, 'BE00 TEST', ?, ?, ?, ?, ?, ?, 'test')",
        (txid, date, date, amount, currency, entity_id, cash),
    )
    paid = -Decimal(amount)
    legs = [(account, paid)] + (extra_legs or [])

    def _line(code: str, debit: Decimal, credit: Decimal) -> JournalEntryLine:
        if currency != "EUR":
            return JournalEntryLine(
                code, debit, credit, original_currency=currency, original_amount=debit or credit
            )
        return JournalEntryLine(code, debit, credit)

    lines = []
    cash_net = Decimal(0)
    for code, net in legs:
        debit = net if net > 0 else Decimal(0)
        credit = -net if net < 0 else Decimal(0)
        lines.append(_line(code, debit, credit))
        cash_net += net
    if cash_net >= 0:
        lines.append(_line(cash, Decimal(0), cash_net))
    else:
        lines.append(_line(cash, -cash_net, Decimal(0)))
    create_journal_entry(conn, date, "FIN", f"tx {txid}", lines, bank_transaction_id=txid)
    return txid


def _identity(conn, entity_id: int, **kw) -> None:
    row = {
        "entity_id": entity_id,
        "is_individual": 0,
        "first_name": None,
        "last_name": None,
        "address": None,
        "city": None,
        "postcode": None,
        "nis_country_code": None,
        "fiscal_id": None,
        "fiscal_id_country": None,
        "dispense_override": None,
        "fiche_code_override": None,
        "notes": None,
    }
    row.update(kw)
    conn.execute(
        "INSERT INTO fiche_beneficiaries (entity_id, is_individual, first_name, last_name, "
        "address, city, postcode, nis_country_code, fiscal_id, fiscal_id_country, "
        "dispense_override, fiche_code_override, notes) "
        "VALUES (:entity_id, :is_individual, :first_name, :last_name, :address, :city, "
        ":postcode, :nis_country_code, :fiscal_id, :fiscal_id_country, :dispense_override, "
        ":fiche_code_override, :notes)",
        row,
    )


def _invoice(
    conn, entity_id: int, date: str, doc_id: str, *, excl: str = "100", vat: str = "0"
) -> None:
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, 'purchase_invoice', 'x', 'INV-1', ?, ?, ?, ?, 'f.pdf', ?)",
        (doc_id, doc_id, date, excl, vat, str(Decimal(excl) + Decimal(vat)), entity_id),
    )


def _allocate(conn, tx_id: int, doc_id: str, amount: str) -> None:
    """Link a payment to the invoice it pays, as matching does."""
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, ?)",
        (tx_id, doc_id, amount),
    )


def _all_names(items) -> set[str]:
    return {x.name for x in items}


# ---------------------------------------------------------------------------
# Constants / gates
# ---------------------------------------------------------------------------


def test_fee_account_gate():
    """komptine's rule: 603x subcontracting and 618x fees, nothing else."""
    generic = FeeAccounts()
    assert is_fee_account("603000", generic)
    assert is_fee_account("6182", generic)  # komptine's chart: honoraires consultants
    assert is_fee_account("618200", generic)
    assert is_fee_account("618000", generic)  # no company exception recorded
    assert is_fee_account("615000", generic)  # the chart's « sous-traitants »
    # Directors' remuneration goes on a 281.20, never on a 281.50.
    assert not is_fee_account("6185", generic)
    assert not is_fee_account("618500", generic)
    assert is_fee_account("618500", FeeAccounts(fee=frozenset({"618500"})))  # said otherwise
    assert not is_fee_account("613910", generic)  # 613 is « frais de représentation »
    assert not is_fee_account("6131", generic)
    assert not is_fee_account("616000", generic)  # insurance
    assert not is_fee_account("416100", generic)  # intercompany recharge
    assert not is_fee_account("550000", generic)  # cash


def test_fee_account_gate_with_the_company_accounts():
    """A chart that books fees elsewhere, or a non-fee under 603/618, records them."""
    company = FeeAccounts(fee=frozenset({"613910", "613950"}), non_fee=frozenset({"618000"}))
    assert is_fee_account("613910", company)
    assert is_fee_account("613950", company)
    assert not is_fee_account("613930", company)  # only the accounts recorded
    assert not is_fee_account("618000", company)  # director remuneration → 281.20
    assert is_fee_account("618200", company)
    assert is_fee_account("603000", company)


def test_fee_accounts_reads_the_company_settings(db_conn):
    from komptine.company import set_company

    assert fee_accounts(db_conn) == FeeAccounts()
    set_company(
        db_conn,
        {"fiche_fee_accounts": "613910,613950", "fiche_non_fee_accounts": "6185"},
        username="tester",
    )
    assert fee_accounts(db_conn) == FeeAccounts(
        fee=frozenset({"613910", "613950"}), non_fee=frozenset({"6185"})
    )


def test_compute_follows_the_company_fee_accounts(fdb):
    """Without its setting, a chart's own fee account is no fee: the setting brings it in."""
    from komptine.company import set_company

    _entity(fdb, 1, "Lambda Conseil SRL")
    _entity(fdb, 2, "Mu Avocats SRL")
    _tx(fdb, f"{YEAR}-02-01", "-1000", 1, "613910")
    _tx(fdb, f"{YEAR}-02-01", "-2000", 2, "618200")
    _tx(fdb, f"{YEAR}-03-01", "-3000", 2, "618000")
    res = compute_fiches(fdb, YEAR)
    assert _all_names(res.unresolved) == {"Lambda Conseil SRL", "Mu Avocats SRL"}
    assert {f.name: f.amount_eur for f in res.unresolved}["Mu Avocats SRL"] == Decimal("2000.00")
    set_company(
        fdb, {"fiche_fee_accounts": None, "fiche_non_fee_accounts": None}, username="tester"
    )
    res = compute_fiches(fdb, YEAR)
    assert _all_names(res.unresolved) == {"Mu Avocats SRL"}
    assert res.unresolved[0].amount_eur == Decimal("5000.00")  # 618000 counts again


def test_iso_nis_map():
    assert ISO_TO_NIS["BE"] == 0
    assert ISO_TO_NIS["GB"] == 112
    assert ISO_TO_NIS["US"] == 402  # official ONSS list
    assert ISO_TO_NIS["BM"] == 485
    assert NIS_TO_ISO[485] == "BM"
    assert NIS_TO_ISO[150] == "BE"
    assert NIS_TO_ISO[399] == "US"  # older filings used 399
    assert NIS_TO_ISO[112] == "GB"


def test_nature_gate_and_cash_paid_netting(fdb):
    from komptine.matching import create_offset

    _entity(fdb, 1, "Kappa Ltd")
    _entity(fdb, 2, "Lambda Management")
    paid = _tx(fdb, f"{YEAR}-02-01", "-45000", 1, "613910")
    back = _tx(fdb, f"{YEAR}-03-01", "9000", 1, "613910")
    create_offset(fdb, back, paid, username="tester")  # the refund nets against its payment
    _tx(fdb, f"{YEAR}-04-01", "-250000", 2, "416100")  # intercompany: no fiche
    _tx(fdb, f"{YEAR}-05-01", "-5000", 2, "618000")  # director remuneration: no fiche
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    assert len(res.unresolved) == 1  # no identity table rows → unresolved
    fiche = res.unresolved[0]
    assert fiche.name == "Kappa Ltd"
    assert fiche.amount_eur == Decimal("36000.00")
    assert fiche.accounts == ["613910"]
    assert fiche.payments == 2
    assert "Lambda Management" not in _all_names(res.unresolved)
    assert res.total_eur == Decimal("36000.00")


def test_negative_net_floored_and_de_minimis(fdb):
    from komptine.matching import create_offset

    _entity(fdb, 1, "Refundo GmbH")
    _entity(fdb, 2, "Smallfry Ltd")
    _entity(fdb, 3, "Boundary Ltd")
    paid = _tx(fdb, f"{YEAR}-02-01", "-1000", 1, "613910")
    back = _tx(fdb, f"{YEAR}-03-01", "1500", 1, "613910")  # net −500 → floored at 0
    create_offset(fdb, back, paid, username="tester")
    _tx(fdb, f"{YEAR}-02-01", "-249.99", 2, "603000")  # below €250
    _tx(fdb, f"{YEAR}-02-01", "-250", 3, "603000")  # exactly €250 → fiche due
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    by_name = {b.name: b for b in res.below_threshold}
    assert by_name["Refundo GmbH"].amount_eur == Decimal("0.00")
    assert "floored" in by_name["Refundo GmbH"].reason
    assert by_name["Smallfry Ltd"].amount_eur == Decimal("249.99")
    assert "de-minimis" in by_name["Smallfry Ltd"].reason
    assert _all_names(res.unresolved) == {"Boundary Ltd"}


def test_grouping_merges_duplicate_entities(fdb):
    _entity(fdb, 5, "Sigma Solutions")
    _entity(fdb, 6, "SIGMA SOLUTIONS")  # same name, different case
    _entity(fdb, 7, "Omega Studio")
    _entity(fdb, 8, "SIA Omega")
    fdb.execute(
        "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (8, 'Omega Studio', 'manual')"
    )  # entity 7's name is an alias of entity 8 → same beneficiary
    _tx(fdb, f"{YEAR}-02-01", "-1000", 5, "613910")
    _tx(fdb, f"{YEAR}-03-01", "-2000", 6, "613910")
    _tx(fdb, f"{YEAR}-04-01", "-700", 7, "603000")
    _tx(fdb, f"{YEAR}-05-01", "-600", 8, "603000")
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    by_name = {f.name: f for f in res.unresolved}
    assert len(res.unresolved) == 2
    sigma = by_name["Sigma Solutions"]
    assert sigma.amount_eur == Decimal("3000.00")
    assert sigma.entity_ids == [5, 6]
    omega = by_name["Omega Studio"]
    assert omega.amount_eur == Decimal("1300.00")
    assert omega.entity_ids == [7, 8]


def test_mixed_nature_entry_uses_fee_portion(fdb):
    _entity(fdb, 1, "Mixed Ltd")
    _tx(
        fdb,
        f"{YEAR}-02-01",
        "-150",
        1,
        "613910",
        extra_legs=[("616000", Decimal("50"))],
    )
    # entry: 613910 D 150, 616000 D 50, cash C 200... adjust: amount −150 books
    # fee 150 + insurance 50 → cash 200 ≠ tx amount; the fee-leg portion rules.
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    assert len(res.below_threshold) == 1  # 150 < 250
    assert res.below_threshold[0].amount_eur == Decimal("150.00")
    assert any("mixed-nature" in w for w in res.warnings)


def test_dispense_eea_invoice_matrix(fdb):
    _entity(fdb, 1, "EEA Invoiced BV")  # EEA + invoice → dispensed
    _entity(fdb, 2, "EEA Bare BV")  # EEA, no invoice → fiche due
    _entity(fdb, 3, "Offshore Invoiced Ltd")  # non-EEA + invoice → fiche due
    _entity(fdb, 4, "Unknown Country Ltd")  # unknown country → fiche due
    for eid, cc in [(1, "NL"), (2, "NL"), (3, "AE")]:
        fdb.execute(
            "INSERT INTO entity_vat_numbers (entity_id, vat_number, country_code) VALUES (?, ?, ?)",
            (eid, f"VAT{eid}", cc),
        )
    _invoice(fdb, 1, f"{YEAR}-02-01", "doc1", excl="1000")
    _invoice(fdb, 3, f"{YEAR}-02-01", "doc3", excl="1000")
    for eid in (1, 2, 3, 4):
        tx = _tx(fdb, f"{YEAR}-02-01", "-1000", eid, "613910")
        if eid in (1, 3):
            _allocate(fdb, tx, f"doc{eid}", "1000")
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    assert _all_names(res.dispensed) == {"EEA Invoiced BV"}
    assert res.dispensed[0].country_code == "NL"
    assert res.dispensed[0].invoice_count == 1
    assert _all_names(res.unresolved) == {
        "EEA Bare BV",
        "Offshore Invoiced Ltd",
        "Unknown Country Ltd",
    }


def _nl_payee(conn, eid: int, name: str) -> None:
    _entity(conn, eid, name)
    conn.execute(
        "INSERT INTO entity_vat_numbers (entity_id, vat_number, country_code) VALUES (?, ?, 'NL')",
        (eid, f"VAT{eid}"),
    )


def test_the_exemption_is_per_payment_not_per_payee(fdb):
    """Art. 57 al. 3 CIR92 exempts the supplies an invoice was issued for. One invoice
    used to exempt every payment to the same payee; the uncovered ones stay reportable."""
    _nl_payee(fdb, 1, "Half Invoiced BV")
    _invoice(fdb, 1, f"{YEAR}-02-01", "doc1", excl="1000")
    paid = _tx(fdb, f"{YEAR}-02-01", "-1000", 1, "613910")
    _allocate(fdb, paid, "doc1", "1000")
    _tx(fdb, f"{YEAR}-03-01", "-600", 1, "613910")  # no invoice for this one
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    assert res.dispensed == []
    (fiche,) = res.unresolved
    assert fiche.name == "Half Invoiced BV"
    assert fiche.amount_eur == Decimal("600.00")
    assert fiche.covered_eur == Decimal("1000.00")
    assert res.total_eur == Decimal("600.00")


def test_an_invoice_on_file_that_pays_nothing_exempts_nothing(fdb):
    """The invoice must be the payment's: one that is linked to no payment proves nothing
    about this one, and the result says so."""
    _nl_payee(fdb, 1, "Unlinked BV")
    _invoice(fdb, 1, f"{YEAR}-02-01", "doc1", excl="1000")
    _tx(fdb, f"{YEAR}-02-01", "-1000", 1, "613910")
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    assert res.dispensed == []
    assert [f.amount_eur for f in res.unresolved] == [Decimal("1000.00")]
    assert any("Unlinked BV" in w and "linked to no payment" in w for w in res.warnings)


def test_a_small_uncovered_rest_stays_under_the_threshold(fdb):
    _nl_payee(fdb, 1, "Mostly Invoiced BV")
    _invoice(fdb, 1, f"{YEAR}-02-01", "doc1", excl="1000")
    paid = _tx(fdb, f"{YEAR}-02-01", "-1000", 1, "613910")
    _allocate(fdb, paid, "doc1", "1000")
    _tx(fdb, f"{YEAR}-03-01", "-120", 1, "613910")
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    assert res.unresolved == [] and res.fiches == []
    (kept_out,) = res.dispensed
    assert kept_out.amount_eur == Decimal("1120.00")
    assert "120.00" in kept_out.reason and "250" in kept_out.reason


def test_the_amounts_are_excluding_vat(fdb):
    """Cadre 3 of the slip takes amounts excluding VAT: the VAT of the invoice a payment
    settles is taken out; a payment with no invoice has none to take out."""
    _entity(fdb, 1, "Forced Fiche SRL")
    _identity(
        fdb,
        1,
        last_name="Forced Fiche SRL",
        address="a",
        city="c",
        nis_country_code=ISO_TO_NIS["BE"],
        dispense_override=0,
    )
    _invoice(fdb, 1, f"{YEAR}-02-01", "doc1", excl="1000", vat="210")
    paid = _tx(fdb, f"{YEAR}-02-01", "-1210", 1, "613910")
    _allocate(fdb, paid, "doc1", "1210")
    _tx(fdb, f"{YEAR}-03-01", "-500", 1, "613910")
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    (fiche,) = res.fiches
    assert fiche.amount_eur == Decimal("1500.00")  # 1.000 excluding VAT + 500
    assert fiche.native_totals == {"EUR": Decimal("1710")}  # what left the bank


def _credit_note(conn, entity_id: int, date: str, doc_id: str, *, excl: str, vat: str) -> None:
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, 'credit_note_purchase_reversal', 'x', 'CN-1', ?, ?, ?, ?, 'f.pdf', ?)",
        (doc_id, doc_id, date, excl, vat, str(Decimal(excl) + Decimal(vat)), entity_id),
    )


def test_a_refund_takes_the_vat_of_its_credit_note_out(fdb):
    """1,000.00 + 210.00 paid, a credit note of 100.00 + 21.00 refunded: 900.00 of fees."""
    _entity(fdb, 1, "Forced Fiche SRL")
    _identity(
        fdb,
        1,
        last_name="Forced Fiche SRL",
        address="a",
        city="c",
        nis_country_code=ISO_TO_NIS["BE"],
        dispense_override=0,
    )
    _invoice(fdb, 1, f"{YEAR}-02-01", "doc1", excl="1000", vat="210")
    paid = _tx(fdb, f"{YEAR}-02-01", "-1210", 1, "613910")
    _allocate(fdb, paid, "doc1", "1210")
    _credit_note(fdb, 1, f"{YEAR}-03-01", "cn1", excl="100", vat="21")
    back = _tx(fdb, f"{YEAR}-03-05", "121", 1, "613910")
    _allocate(fdb, back, "cn1", "121")
    fdb.commit()

    (fiche,) = compute_fiches(fdb, YEAR).fiches
    assert fiche.amount_eur == Decimal("900.00")
    assert fiche.native_totals == {"EUR": Decimal("1089")}  # what left the bank, net


def test_a_refund_of_an_invoiced_supply_leaves_the_uninvoiced_part_reportable(fdb):
    """Art. 57 al. 3: the refund reduces the invoiced supplies, not the others."""
    _nl_payee(fdb, 1, "Half Invoiced BV")
    _invoice(fdb, 1, f"{YEAR}-02-01", "doc1", excl="1000")
    paid = _tx(fdb, f"{YEAR}-02-01", "-1000", 1, "613910")
    _allocate(fdb, paid, "doc1", "1000")
    _tx(fdb, f"{YEAR}-03-01", "-1000", 1, "613910")  # no invoice for this one
    _credit_note(fdb, 1, f"{YEAR}-04-01", "cn1", excl="100", vat="0")
    back = _tx(fdb, f"{YEAR}-04-05", "100", 1, "613910")
    _allocate(fdb, back, "cn1", "100")
    _tx(fdb, f"{YEAR}-05-05", "50", 1, "613910")  # money back tied to nothing: not netted
    fdb.commit()

    result = compute_fiches(fdb, YEAR)
    (fiche,) = result.unresolved
    assert fiche.covered_eur == Decimal("900.00")
    assert fiche.amount_eur == Decimal("1000.00")
    assert any("50.00 EUR refunded" in w and "NOT taken off" in w for w in result.warnings)


def _match(conn, tx_id, doc_id):
    """What the human does: the matcher's own checks, not a raw allocation."""
    from komptine.matching import manual_match

    conn.commit()
    manual_match(conn, tx_id, doc_id, username="tester")
    conn.commit()


def test_a_refund_the_matcher_cannot_link_cancels_no_fee_of_the_year(fdb):
    """A 2024 invoice paid in full; in 2025, 500.00 back and 600.00 paid without an invoice.
    The matcher refuses the refund on the invoice it reverses (nothing left to allocate), and
    the refund left unmatched took 500.00 off the 600.00: 100.00, under the threshold, no
    slip. Linked to nothing, a refund is now named in a warning, not netted; matched to the
    credit note it refunds, it takes back from the invoiced part only."""
    _nl_payee(fdb, 1, "Earlier Invoice BV")
    _invoice(fdb, 1, f"{YEAR - 1}-10-01", "doc1", excl="1000")
    _match(fdb, _tx(fdb, f"{YEAR - 1}-10-05", "-1000", 1, "613910"), "doc1")
    back = _tx(fdb, f"{YEAR}-02-05", "500", 1, "613910")
    with pytest.raises(ValidationError, match="0 unallocated"):
        _match(fdb, back, "doc1")
    fdb.rollback()
    _tx(fdb, f"{YEAR}-03-01", "-600", 1, "613910")  # no invoice for this one
    fdb.commit()

    result = compute_fiches(fdb, YEAR)
    (fiche,) = result.unresolved
    assert fiche.amount_eur == Decimal("600.00")
    (warning,) = [w for w in result.warnings if "NOT taken off" in w]
    assert f"500.00 EUR refunded on {YEAR}-02-05 (tx {back})" in warning

    _credit_note(fdb, 1, f"{YEAR}-02-01", "cn1", excl="500", vat="0")
    _match(fdb, back, "cn1")
    result = compute_fiches(fdb, YEAR)
    (fiche,) = result.unresolved
    assert fiche.amount_eur == Decimal("600.00")
    assert not [w for w in result.warnings if "NOT taken off" in w]


def test_a_refund_linked_to_nothing_is_not_netted_for_a_payee_without_the_exemption(fdb):
    """The same for a payee outside the exemption: 600.00 paid, 500.00 back tied to
    nothing. Paired with the payment it returns, the refund nets."""
    from komptine.matching import create_offset

    _entity(fdb, 1, "Far Away Ltd")
    paid = _tx(fdb, f"{YEAR}-03-01", "-600", 1, "613910")
    back = _tx(fdb, f"{YEAR}-04-01", "500", 1, "613910")
    fdb.commit()

    result = compute_fiches(fdb, YEAR)
    assert [f.amount_eur for f in result.unresolved] == [Decimal("600.00")]
    assert any("NOT taken off" in w for w in result.warnings)

    create_offset(fdb, back, paid, username="tester")
    fdb.commit()
    result = compute_fiches(fdb, YEAR)
    assert not result.unresolved
    assert [b.amount_eur for b in result.below_threshold] == [Decimal("100.00")]
    assert not any("NOT taken off" in w for w in result.warnings)


def test_a_refund_nets_only_the_amount_it_is_paired_for(fdb):
    """100.00 and 600.00 paid; 500.00 back, paired with the 100.00 payment, which takes
    100.00 of it. Netted whole, the refund left 200.00, under the threshold, and no slip: the
    400.00 it is not paired for stays out of the amounts, and is named."""
    from komptine.matching import create_offset

    _entity(fdb, 1, "Far Away Ltd")
    small = _tx(fdb, f"{YEAR}-03-01", "-100", 1, "613910")
    _tx(fdb, f"{YEAR}-04-01", "-600", 1, "613910")
    back = _tx(fdb, f"{YEAR}-05-01", "500", 1, "613910")
    fdb.commit()
    assert create_offset(fdb, back, small, username="tester")["amount"] == "100"
    fdb.commit()

    result = compute_fiches(fdb, YEAR)
    assert [f.amount_eur for f in result.unresolved] == [Decimal("600.00")]
    (warning,) = [w for w in result.warnings if "NOT taken off" in w]
    assert f"400.00 EUR of the 500.00 EUR refunded on {YEAR}-05-01 (tx {back})" in warning


def test_a_refund_nets_only_the_amount_its_credit_note_is_allocated(fdb):
    """600.00 paid; 500.00 back, matched to a credit note of 100.00, which takes 100.00 of
    it: 500.00 reportable, and the 400.00 the credit note does not cover is named."""
    _entity(fdb, 1, "Far Away Ltd")
    _tx(fdb, f"{YEAR}-03-01", "-600", 1, "613910")
    _credit_note(fdb, 1, f"{YEAR}-04-01", "cn1", excl="100", vat="0")
    back = _tx(fdb, f"{YEAR}-04-05", "500", 1, "613910")
    _match(fdb, back, "cn1")

    result = compute_fiches(fdb, YEAR)
    assert [f.amount_eur for f in result.unresolved] == [Decimal("500.00")]
    (warning,) = [w for w in result.warnings if "NOT taken off" in w]
    assert f"400.00 EUR of the 500.00 EUR refunded on {YEAR}-04-05 (tx {back})" in warning


def test_a_refund_paired_with_an_earlier_year_s_payment_is_that_year_s(fdb):
    """500.00 paid in 2024, returned in 2025 and paired with it; 600.00 paid in 2025. The
    refund is 2024's: the 600.00 is reportable, and the warning names 2024's slip."""
    from komptine.matching import create_offset

    _entity(fdb, 1, "Far Away Ltd")
    old = _tx(fdb, f"{YEAR - 1}-10-01", "-500", 1, "613910")
    _tx(fdb, f"{YEAR}-04-01", "-600", 1, "613910")
    back = _tx(fdb, f"{YEAR}-05-01", "500", 1, "613910")
    fdb.commit()
    create_offset(fdb, back, old, username="tester")
    fdb.commit()

    result = compute_fiches(fdb, YEAR)
    assert [f.amount_eur for f in result.unresolved] == [Decimal("600.00")]
    (warning,) = [w for w in result.warnings if "returns a payment" in w]
    assert f"500.00 EUR refunded on {YEAR}-05-01 (tx {back})" in warning
    assert f"check the slip of {YEAR - 1}" in warning
    assert not [w for w in result.warnings if "NOT taken off the fees, as" in w]


def test_a_refund_is_paired_with_a_payment_of_a_closed_year(fdb):
    """The slips are done once the earlier year is closed: the pair the warning asks for
    must be possible then. It moves none of 2024's figures (judged against its snapshot),
    while a pair inside the closed year would change its slip and is refused."""
    from komptine.exceptions import YearClosedError
    from komptine.matching import create_offset, delete_offset
    from komptine.year_close import close_year, integrity_check

    _entity(fdb, 1, "Far Away Ltd")
    old = _tx(fdb, f"{YEAR - 1}-10-01", "-500", 1, "613910")
    old_back = _tx(fdb, f"{YEAR - 1}-11-01", "100", 1, "613910")
    _tx(fdb, f"{YEAR}-04-01", "-600", 1, "613910")
    back = _tx(fdb, f"{YEAR}-05-01", "500", 1, "613910")
    fdb.commit()
    close_year(fdb, YEAR - 1, closed_by="tester", force_warnings=True)

    with pytest.raises(YearClosedError):
        create_offset(fdb, old_back, old, username="tester")
    fdb.rollback()
    create_offset(fdb, back, old, username="tester")
    fdb.commit()
    assert integrity_check(fdb, YEAR - 1)["is_clean"]

    result = compute_fiches(fdb, YEAR)
    assert [f.amount_eur for f in result.unresolved] == [Decimal("600.00")]
    assert any(f"check the slip of {YEAR - 1}" in w for w in result.warnings)

    (offset_id,) = [r[0] for r in fdb.execute("SELECT id FROM bank_transaction_offsets")]
    delete_offset(fdb, offset_id, username="tester")
    fdb.commit()
    assert fdb.execute("SELECT COUNT(*) FROM bank_transaction_offsets").fetchone()[0] == 0


def test_an_earlier_year_s_credit_note_is_no_refund_of_this_year_s_fees(fdb):
    """Outside the exemption every payment is reportable: 1,000.00 invoiced and paid in
    2024, credited 500.00 on 1 December 2024 and refunded in 2025, 600.00 paid in 2025. The
    refund matched to the 2024 credit note cut the 600.00 to 100.00, under the threshold:
    it is 2024's, named for that slip, and the 600.00 is reportable."""
    _entity(fdb, 1, "Far Away Ltd")
    _invoice(fdb, 1, f"{YEAR - 1}-10-01", "inv", excl="1000")
    _match(fdb, _tx(fdb, f"{YEAR - 1}-10-05", "-1000", 1, "613910"), "inv")
    _credit_note(fdb, 1, f"{YEAR - 1}-12-01", "cn1", excl="500", vat="0")
    _match(fdb, _tx(fdb, f"{YEAR}-02-05", "500", 1, "613910"), "cn1")
    _tx(fdb, f"{YEAR}-03-01", "-600", 1, "613910")
    fdb.commit()

    result = compute_fiches(fdb, YEAR)
    assert [f.amount_eur for f in result.unresolved] == [Decimal("600.00")]
    assert any(f"on cn1 of {YEAR - 1}: check the slip" in w for w in result.warnings)
    assert not [w for w in result.warnings if "NOT taken off the fees, as" in w]


def test_a_refund_paired_with_a_movement_never_booked_ties_nothing(fdb):
    """A pair ties a refund to a fee paid in the year only when that payment is one: paired
    with a movement imported and never booked, 500.00 back cut 600.00 to 100.00 silently."""
    from komptine.matching import create_offset

    _entity(fdb, 1, "Far Away Ltd")
    fdb.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount,"
        " currency, entity_id, account_code, import_batch)"
        " VALUES (99, 'BE00 TEST', ?, ?, '-500', 'EUR', 1, '550000', 'test')",
        (f"{YEAR}-02-01", f"{YEAR}-02-01"),
    )
    _tx(fdb, f"{YEAR}-03-01", "-600", 1, "613910")
    back = _tx(fdb, f"{YEAR}-04-01", "500", 1, "613910")
    fdb.commit()
    create_offset(fdb, back, 99, username="tester")
    fdb.commit()

    result = compute_fiches(fdb, YEAR)
    assert [f.amount_eur for f in result.unresolved] == [Decimal("600.00")]
    assert any(f"offsets no payment of {YEAR}" in w for w in result.warnings)


def test_a_payee_with_only_a_refund_left_out_is_listed_nowhere(fdb):
    """Nothing paid in the year, one refund tied to nothing: the warning names it, and the
    payee is no « net cash paid 0.00 » line under the threshold."""
    _entity(fdb, 1, "Far Away Ltd")
    _tx(fdb, f"{YEAR}-04-01", "500", 1, "613910")
    fdb.commit()

    result = compute_fiches(fdb, YEAR)
    assert not result.below_threshold and not result.unresolved and not result.fiches
    assert any("NOT taken off" in w for w in result.warnings)


def test_a_refund_of_an_earlier_year_leaves_this_year_s_other_payments_reportable(fdb):
    """2024 invoiced and paid, and credited for 500.00; in 2025, the 500.00 back, matched to
    that credit note, and 600.00 paid without an invoice: the 600.00 is reportable, and the
    refund is named for the 2024 slip."""
    _nl_payee(fdb, 1, "Earlier Invoice BV")
    _invoice(fdb, 1, f"{YEAR - 1}-10-01", "doc1", excl="1000")
    _match(fdb, _tx(fdb, f"{YEAR - 1}-10-05", "-1000", 1, "613910"), "doc1")
    _credit_note(fdb, 1, f"{YEAR - 1}-12-01", "cn1", excl="500", vat="0")
    _match(fdb, _tx(fdb, f"{YEAR}-02-05", "500", 1, "613910"), "cn1")
    _tx(fdb, f"{YEAR}-03-01", "-600", 1, "613910")  # no invoice for this one
    fdb.commit()

    result = compute_fiches(fdb, YEAR)
    (fiche,) = result.unresolved
    assert fiche.amount_eur == Decimal("600.00")
    assert any("Earlier Invoice BV" in w and f"of {YEAR - 1}" in w for w in result.warnings)


def test_a_payee_under_the_threshold_after_an_earlier_refund_shows_what_it_was_paid(fdb):
    """500.00 back on a 2024 invoice, 249.00 paid in 2025 without one: no slip, and the
    summaries show the 249.00 without an invoice, never the netted -251.00."""
    _nl_payee(fdb, 1, "Small Rest BV")
    _invoice(fdb, 1, f"{YEAR - 1}-10-01", "doc1", excl="1000")
    back = _tx(fdb, f"{YEAR}-02-05", "500", 1, "613910")
    _allocate(fdb, back, "doc1", "500")
    _tx(fdb, f"{YEAR}-03-01", "-249", 1, "613910")
    fdb.commit()

    result = compute_fiches(fdb, YEAR)
    assert not result.fiches and not result.unresolved
    (below,) = result.below_threshold
    assert below.amount_eur == Decimal("249.00")


def test_an_exempt_payee_never_shows_a_negative_total(fdb):
    """1000.00 paid on this year's invoice, 1200.00 refunded and linked to nothing: the
    exempt payee is listed at what its invoiced and uninvoiced parts come to, at least 0."""
    _nl_payee(fdb, 1, "Refunded BV")
    _invoice(fdb, 1, f"{YEAR}-02-01", "doc1", excl="1000")
    paid = _tx(fdb, f"{YEAR}-02-01", "-1000", 1, "613910")
    _allocate(fdb, paid, "doc1", "1000")
    _tx(fdb, f"{YEAR}-05-01", "1200", 1, "613910")
    fdb.commit()

    result = compute_fiches(fdb, YEAR)
    (dispensed,) = result.dispensed
    assert dispensed.amount_eur == Decimal("1000.00")


def test_a_refund_over_two_earlier_years_names_each_year_with_its_share(fdb):
    """One 500.00 refund on a 2023 invoice (200.00) and a 2024 invoice (300.00): both slips
    are to check, each for its own share."""
    _nl_payee(fdb, 1, "Two Years BV")
    _invoice(fdb, 1, f"{YEAR - 2}-06-01", "doc23", excl="1000")
    _invoice(fdb, 1, f"{YEAR - 1}-06-01", "doc24", excl="1000")
    back = _tx(fdb, f"{YEAR}-02-05", "500", 1, "613910")
    _allocate(fdb, back, "doc23", "200")
    _allocate(fdb, back, "doc24", "300")
    fdb.commit()

    (warning,) = [w for w in compute_fiches(fdb, YEAR).warnings if "Two Years BV" in w]
    assert f"200.00 EUR on doc23 of {YEAR - 2}" in warning
    assert f"300.00 EUR on doc24 of {YEAR - 1}" in warning


def test_a_refund_partly_of_fees_names_the_bank_refund_and_its_fee_part(fdb):
    """500.00 back on a 2024 invoice, 300.00 of it on a fee account and 200.00 on another
    cost: the warning gives both, and the 500.00 allocated to the invoice."""
    _nl_payee(fdb, 1, "Mixed Refund BV")
    _invoice(fdb, 1, f"{YEAR - 1}-06-01", "doc24", excl="1000")
    back = _tx(
        fdb,
        f"{YEAR}-02-05",
        "500",
        1,
        "613910",
        extra_legs=[("613910", Decimal("200")), ("616000", Decimal("-200"))],
    )
    _allocate(fdb, back, "doc24", "500")
    fdb.commit()

    (warning,) = [w for w in compute_fiches(fdb, YEAR).warnings if "reverses" in w]
    assert "500.00 EUR refunded" in warning and "300.00 EUR of it on fee accounts" in warning
    assert f"500.00 EUR on doc24 of {YEAR - 1}" in warning


def test_an_earlier_refund_does_not_hide_an_invoice_of_the_year_left_unmatched(fdb):
    """A 600.00 invoice of the year matched to nothing, its payment made without the link:
    a refund linked to a 2024 invoice is no invoice of this year, the warning stays."""
    _nl_payee(fdb, 1, "Unmatched BV")
    _invoice(fdb, 1, f"{YEAR}-03-01", "doc25", excl="600")
    _tx(fdb, f"{YEAR}-03-10", "-600", 1, "613910")
    _invoice(fdb, 1, f"{YEAR - 1}-06-01", "doc24", excl="1000")
    back = _tx(fdb, f"{YEAR}-02-05", "500", 1, "613910")
    _allocate(fdb, back, "doc24", "500")
    fdb.commit()

    warnings = compute_fiches(fdb, YEAR).warnings
    assert any(f"1 invoice(s) of {YEAR} on file are linked to no payment" in w for w in warnings)


def test_dispense_override_and_country_from_identity(fdb):
    _entity(fdb, 1, "Forced Dispense Ltd")  # non-EEA but override=1
    _entity(fdb, 2, "Forced Fiche BV")  # EEA + invoice but override=0
    _identity(
        fdb,
        1,
        last_name="Forced Dispense Ltd",
        address="a",
        city="c",
        nis_country_code=485,
        dispense_override=1,
    )
    _identity(
        fdb,
        2,
        last_name="Forced Fiche BV",
        address="a",
        city="c",
        nis_country_code=ISO_TO_NIS["NL"],
        dispense_override=0,
    )
    _invoice(fdb, 2, f"{YEAR}-02-01", "doc2")
    _tx(fdb, f"{YEAR}-02-01", "-1000", 1, "613910")
    _tx(fdb, f"{YEAR}-02-01", "-1000", 2, "613910")
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    assert _all_names(res.dispensed) == {"Forced Dispense Ltd"}
    assert res.dispensed[0].country_code == "BM"  # NIS 485 → BM, from identity
    assert _all_names(res.fiches) == {"Forced Fiche BV"}


def test_fx_payment_date_nearest_prior_year_end_and_missing(fdb):
    _entity(fdb, 1, "Sterling Ltd")
    _entity(fdb, 2, "Dollar LLC")
    _entity(fdb, 3, "Kroner AS")
    fdb.execute(
        "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate) "
        "VALUES ('GBP', 'EUR', ?, '1.20')",
        (f"{YEAR}-03-10",),
    )
    fdb.execute(
        "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate) "
        "VALUES ('USD', 'EUR', ?, '0.90')",
        (f"{YEAR}-12-31",),
    )
    # exact-date rate
    _tx(fdb, f"{YEAR}-03-10", "-1000", 1, "613910", currency="GBP", cash="550400")
    # no rate that day → nearest on-or-before (2 days earlier)
    _tx(fdb, f"{YEAR}-03-12", "-1000", 1, "613910", currency="GBP", cash="550400")
    # only a year-end rate exists → year_end fallback
    _tx(fdb, f"{YEAR}-02-01", "-1000", 2, "613910", currency="USD", cash="550300")
    # no rate at all → excluded + warning
    _tx(fdb, f"{YEAR}-02-01", "-1000", 3, "613910", currency="NOK", cash="550500")
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    by_name = {f.name: f for f in res.unresolved}
    sterling = by_name["Sterling Ltd"]
    assert sterling.amount_eur == Decimal("2400.00")  # both at 1.20
    assert sterling.fx_method == "nearest_prior+payment_date"
    assert sterling.native_totals == {"GBP": Decimal("2000")}
    dollar = by_name["Dollar LLC"]
    assert dollar.amount_eur == Decimal("900.00")
    assert dollar.fx_method == "year_end"
    assert "Kroner AS" in _all_names(res.below_threshold)  # all payments excluded → 0
    assert any("NOK" in w and "EXCLUDED" in w for w in res.warnings)


def test_fx_stale_prior_degrades_to_year_end(fdb):
    _entity(fdb, 1, "Dollar LLC")
    for rate_date, rate in [(f"{YEAR - 1}-12-31", "0.95"), (f"{YEAR}-12-31", "0.90")]:
        fdb.execute(
            "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate) "
            "VALUES ('USD', 'EUR', ?, ?)",
            (rate_date, rate),
        )
    # 2025-03-01: nearest prior is 2 months stale → year-end rate wins
    _tx(fdb, f"{YEAR}-03-01", "-1000", 1, "613910", currency="USD", cash="550300")
    # 2025-01-02: prior year-end is 2 days old → genuine payment-date basis
    _tx(fdb, f"{YEAR}-01-02", "-1000", 1, "613910", currency="USD", cash="550300")
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    fiche = res.unresolved[0]
    assert fiche.amount_eur == Decimal("900.00") + Decimal("950.00")
    assert fiche.fx_method == "nearest_prior+year_end"


def _a_company_an_individual_and_an_agent(fdb):
    """Three beneficiaries paid €1,000 each: a company and an individual paid fees,
    and a company paid commissions, whose override says 2.060."""
    _entity(fdb, 1, "Lawfirm LLP")
    _entity(fdb, 2, "Freelancer")
    _entity(fdb, 3, "Routed Ltd")
    _identity(fdb, 1, last_name="Lawfirm LLP", address="a", city="c", nis_country_code=112)
    _identity(
        fdb,
        2,
        is_individual=1,
        first_name="Jo",
        last_name="Freelancer",
        address="a",
        city="c",
        nis_country_code=112,
    )
    _identity(
        fdb,
        3,
        last_name="Routed Ltd",
        address="a",
        city="c",
        nis_country_code=112,
        fiche_code_override="2.060",
    )
    for eid in (1, 2, 3):
        _tx(fdb, f"{YEAR}-02-01", "-1000", eid, "613910")
    fdb.commit()


def test_the_box_follows_the_nature_of_the_sum_not_the_beneficiary(fdb):
    """A company's fees go in 2.061 like an individual's (cadre 3b, « honoraires ou
    vacations »); a beneficiary paid commissions carries 2.060 (cadre 3a)."""
    _a_company_an_individual_and_an_agent(fdb)

    res = compute_fiches(fdb, YEAR)
    by_name = {f.name: f for f in res.fiches}
    assert by_name["Lawfirm LLP"].code == "2.061"
    assert by_name["Freelancer"].code == "2.061"
    assert by_name["Routed Ltd"].code == "2.060"
    assert by_name["Routed Ltd"].code_overridden
    assert not by_name["Lawfirm LLP"].code_overridden
    assert not [w for w in res.warnings if "2.060" in w]


def test_the_strict_convention_is_refused_on_a_year_not_filed(fdb):
    """'strict' put every company in 2.060: a year still to file is refused, with the way
    out, rather than emitting a company's fees in the commissions box."""
    _a_company_an_individual_and_an_agent(fdb)
    save_fiches_filing_data(fdb, YEAR, "code_convention", {"convention": "strict"})
    fdb.commit()

    with pytest.raises(ValidationError, match="read only for a year filed with it") as refused:
        compute_fiches(fdb, YEAR)
    assert "fiche_code_override" in str(refused.value)

    save_fiches_filing_data(fdb, YEAR, "code_convention", {"convention": "all_2061"})
    fdb.commit()
    by_name = {f.name: f for f in compute_fiches(fdb, YEAR).fiches}
    assert by_name["Lawfirm LLP"].code == "2.061"


def test_a_filed_year_keeps_the_strict_convention_it_was_filed_with(fdb):
    """A year whose relevé is filed computes the slips it filed: under 'strict', a
    company without an override stays in 2.060."""
    _a_company_an_individual_and_an_agent(fdb)
    save_fiches_filing_data(fdb, YEAR, "code_convention", {"convention": "strict"})
    mark_fiches_filed(fdb, YEAR, reference="BOW-REF-STRICT")
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    by_name = {f.name: f for f in res.fiches}
    assert res.code_convention == "strict"
    assert by_name["Lawfirm LLP"].code == "2.060"
    assert by_name["Freelancer"].code == "2.061"
    assert by_name["Routed Ltd"].code == "2.060"


def test_an_unknown_convention_is_refused(fdb):
    _a_company_an_individual_and_an_agent(fdb)
    save_fiches_filing_data(fdb, YEAR, "code_convention", {"convention": "by_type"})
    fdb.commit()

    with pytest.raises(ValidationError, match="Unknown fiches code_convention"):
        compute_fiches(fdb, YEAR)


def test_missing_beneficiaries_table_tolerated(fdb):
    fdb.execute("DROP TABLE fiche_beneficiaries")
    _entity(fdb, 1, "Kappa Ltd")
    _tx(fdb, f"{YEAR}-02-01", "-1000", 1, "613910")
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    assert res.fiches == []
    assert len(res.unresolved) == 1
    assert "no confirmed identity" in res.unresolved[0].issues[0]
    assert any("unresolved" in w for w in res.warnings)


def test_tx_without_entity_is_unresolved(fdb):
    fdb.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
        "currency, counterparty_name, account_code, import_batch) "
        "VALUES (1, 'BE00 TEST', ?, ?, '-900', 'EUR', 'MYSTERY CO', '550000', 'test')",
        (f"{YEAR}-02-01", f"{YEAR}-02-01"),
    )
    create_journal_entry(
        fdb,
        f"{YEAR}-02-01",
        "FIN",
        "mystery",
        [
            JournalEntryLine("613910", Decimal("900"), Decimal("0")),
            JournalEntryLine("550000", Decimal("0"), Decimal("900")),
        ],
        bank_transaction_id=1,
    )
    fdb.commit()

    res = compute_fiches(fdb, YEAR)
    assert len(res.unresolved) == 1
    fiche = res.unresolved[0]
    assert fiche.name == "mystery co"
    assert fiche.entity_ids == []
    assert "no entity on bank transaction(s)" in fiche.issues


def test_filing_data_trio_and_filed_lock(fdb):
    assert load_fiches_filing_data(fdb, YEAR, "filer") is None
    save_fiches_filing_data(fdb, YEAR, "filer", {"phone": "02123456"})
    fdb.commit()
    assert load_fiches_filing_data(fdb, YEAR, "filer") == {"phone": "02123456"}
    assert load_all_fiches_filing_data(fdb, YEAR) == {"filer": {"phone": "02123456"}}

    with pytest.raises(ValidationError):
        save_fiches_filing_data(fdb, YEAR, "filed", {"filed_at": "x"})

    assert not is_fiches_filed(fdb, YEAR)
    mark_fiches_filed(fdb, YEAR, reference="BOW-REF-1")
    fdb.commit()
    assert is_fiches_filed(fdb, YEAR)
    with pytest.raises(KomptineError):
        save_fiches_filing_data(fdb, YEAR, "filer", {"phone": "override"})


def test_reconciliation_against_filed(fdb):
    _entity(fdb, 1, "Kappa Ltd")
    _entity(fdb, 2, "Komptine Only BV")
    _tx(fdb, f"{YEAR}-02-01", "-1000", 1, "613910")
    _tx(fdb, f"{YEAR}-02-01", "-2000", 2, "613910")
    fdb.commit()
    filed = [
        FiledFiche(
            volgnummer=1,
            name="Kappa",
            first_name=None,
            address="x",
            city="London",
            postcode="EC1",
            nis_country_code=112,
            is_individual=False,
            fiscal_id=None,
            amount_2060=Decimal(0),
            amount_2061=Decimal("900.00"),
            amount_2062=Decimal(0),
            amount_2063=Decimal(0),
            amount_total=Decimal("900.00"),
        ),
        FiledFiche(
            volgnummer=2,
            name="Filed Only Ltd",
            first_name=None,
            address="x",
            city="London",
            postcode="EC1",
            nis_country_code=112,
            is_individual=False,
            fiscal_id=None,
            amount_2060=Decimal(0),
            amount_2061=Decimal("500.00"),
            amount_2062=Decimal(0),
            amount_2063=Decimal(0),
            amount_total=Decimal("500.00"),
        ),
    ]

    res = compute_fiches(fdb, YEAR, filed_fiches=filed)
    rows = {r.name: r for r in res.reconciliation}
    kappa = rows["Kappa"]  # containment match: 'Kappa' ⊂ 'Kappa Ltd'
    assert kappa.komptine_eur == Decimal("1000.00")
    assert kappa.delta_eur == Decimal("100.00")
    assert kappa.komptine_status == "unresolved"
    assert rows["Filed Only Ltd"].komptine_status == "missing"
    assert rows["Komptine Only BV"].komptine_status == "komptine_only"


# ---------------------------------------------------------------------------
# Belcotax XML writer
# ---------------------------------------------------------------------------

_FICHE_TAGS_COMPANY = [
    "f2002_inkomstenjaar",
    "f2005_registratienummer",
    "f2008_typefiche",
    "f2009_volgnummer",
    "f2013_naam",
    "f2015_adres",
    "f2017_gemeente",
    "f2018_landwoonplaats",
    "f2027_taalcode",
    "f2028_typetraitement",
    "f2029_enkelopgave325",
    "f2112_buitenlandspostnummer",
    "f50_2030_aardpersoon",
    "f50_2031_nihil",
    "f50_2059_totaalcontrole",
    "f50_2060_commissies",
    "f50_2061_erelonenofvacatie",
    "f50_2062_voordelenaardbedrag",
    "f50_2063_kosten",
    "f50_2064_totaal",
]


@pytest.fixture
def xml_db(fdb):
    """Three identity-complete beneficiaries (2 companies + 1 individual)."""
    _entity(fdb, 1, "Alpha Consulting Ltd")
    _entity(fdb, 2, "Exemple")
    _entity(fdb, 3, "Beta LLC")
    _identity(
        fdb,
        1,
        last_name="Alpha Consulting Ltd",
        address="1 Example Street",
        city="London",
        postcode="EC1A 1AA",
        nis_country_code=112,
        fiscal_id="GB999 9999 99",
        fiscal_id_country="GB",
    )
    _identity(
        fdb,
        2,
        is_individual=1,
        first_name="Jean",
        last_name="Exemple",
        address="2 Example Road",
        city="Sheffield",
        postcode="S1 1AA",
        nis_country_code=112,
    )
    _identity(
        fdb,
        3,
        last_name="Beta LLC",
        address="3 Example Avenue",
        city="New York",
        postcode="10001",
        nis_country_code=402,
    )
    _tx(fdb, f"{YEAR}-02-01", "-2000.25", 1, "613910")
    _tx(fdb, f"{YEAR}-03-01", "-1000.10", 2, "618200")
    _tx(fdb, f"{YEAR}-04-01", "-3000.50", 3, "603000")
    fdb.commit()
    return fdb


def test_write_belcotax_xml_structure_and_invariants(xml_db, tmp_path):
    out = tmp_path / "fiches.xml"
    res = write_fiches_xml(xml_db, out, YEAR)
    assert len(res.fiches) == 3
    assert res.total_eur == Decimal("6000.85")

    raw = out.read_bytes()
    # UTF-8 no BOM, single-quoted declaration, CRLF-only line endings
    assert raw.startswith(b"<?xml version='1.0' encoding='UTF-8'?>\r\n")
    assert b"\r\n" in raw
    assert raw.replace(b"\r\n", b"").find(b"\n") == -1

    root = ET.parse(out).getroot()
    assert root.tag == "Verzendingen"
    verzending = root.find("Verzending")
    assert verzending.find("v0002_inkomstenjaar").text == str(YEAR)
    assert verzending.find("v0010_bestandtype").text == "BELCOTAX"
    assert verzending.find("v0024_nationaalnr").text == FILER_KBO
    aangifte = verzending.find("Aangiften/Aangifte")
    assert aangifte.find("a1005_registratienummer").text == FILER_KBO

    fiches = aangifte.findall("Opgaven/Opgave32550/Fiche28150")
    assert len(fiches) == 3

    # volgnummer contiguous 1..N, amounts DESC
    nums = [int(f.find("f2009_volgnummer").text) for f in fiches]
    assert nums == [1, 2, 3]
    totals = [int(f.find("f50_2064_totaal").text) for f in fiches]
    assert totals == sorted(totals, reverse=True)
    assert totals == [300050, 200025, 100010]
    names = [f.find("f2013_naam").text for f in fiches]
    assert names == ["Beta LLC", "Alpha Consulting Ltd", "Exemple"]

    for f in fiches:
        c2060 = int(f.find("f50_2060_commissies").text)
        c2061 = int(f.find("f50_2061_erelonenofvacatie").text)
        c2062 = int(f.find("f50_2062_voordelenaardbedrag").text)
        c2063 = int(f.find("f50_2063_kosten").text)
        c2064 = int(f.find("f50_2064_totaal").text)
        c2059 = int(f.find("f50_2059_totaalcontrole").text)
        assert c2064 == c2060 + c2061 + c2062 + c2063
        assert c2059 == 2 * c2064
        assert c2060 == 0 and c2061 == c2064  # all-2.061 convention

    # element order: company fiche exactly the canonical sequence (no f2114)
    beta = fiches[0]
    assert [c.tag for c in beta] == _FICHE_TAGS_COMPANY
    # individual: f2114 between f2112 and f50_2030; fiscal id omitted (none)
    exemple = fiches[2]
    tags = [c.tag for c in exemple]
    i = tags.index("f2112_buitenlandspostnummer")
    assert tags[i + 1] == "f2114_voornamen"
    assert tags[i + 2] == "f50_2030_aardpersoon"
    assert exemple.find("f50_2030_aardpersoon").text == "1"
    assert exemple.find("f50_2109_fiscaalidentificat") is None
    # fiscal id present and last for Alpha
    alpha = fiches[1]
    assert [c.tag for c in alpha][-1] == "f50_2109_fiscaalidentificat"
    assert alpha.find("f50_2109_fiscaalidentificat").text == "GB999 9999 99"
    assert alpha.find("f2114_voornamen") is None

    # control totals: r8010 = N+2, r8011 = N(N+1)/2, r8012 = Σ2059
    assert int(aangifte.find("r8010_aantalrecords").text) == 5
    assert int(aangifte.find("r8011_controletotaal").text) == 6
    sum_2059 = sum(int(f.find("f50_2059_totaalcontrole").text) for f in fiches)
    assert int(aangifte.find("r8012_controletotaal").text) == sum_2059
    assert int(verzending.find("r9010_aantallogbestanden").text) == 3
    assert int(verzending.find("r9011_totaalaantalrecords").text) == 7
    assert int(verzending.find("r9012_controletotaal").text) == 6
    assert int(verzending.find("r9013_controletotaal").text) == sum_2059


def test_writer_rejects_incomplete_identity(xml_db, tmp_path):
    res = compute_fiches(xml_db, YEAR)
    object.__setattr__(res.fiches[0].identity, "address", None)
    with pytest.raises(ValidationError, match="incomplete beneficiary identity"):
        write_belcotax_xml(
            res,
            {},
            tmp_path / "x.xml",
            filer={
                "name": "X",
                "address": "Y",
                "postcode": "1000",
                "city": "B",
                "phone": "0",
                "contact_person": "Z",
                "email": "a@example.com",
                "enterprise_number": FILER_KBO,
            },
        )


def test_writer_rejects_bad_kbo_and_empty(tmp_path):
    filer = {
        "name": "X",
        "address": "Y",
        "postcode": "1000",
        "city": "B",
        "phone": "0",
        "contact_person": "Z",
        "email": "a@example.com",
        "enterprise_number": fake_vat(3),
    }
    result = FichesResult(year=YEAR, fiches=[_dummy_fiche()])
    with pytest.raises(ValidationError, match="10 digits"):
        write_belcotax_xml(result, {}, tmp_path / "x.xml", filer=filer)
    filer["enterprise_number"] = FILER_KBO
    with pytest.raises(ValidationError, match="No emittable fiches"):
        write_belcotax_xml(FichesResult(year=YEAR), {}, tmp_path / "x.xml", filer=filer)


def _dummy_fiche() -> Fiche:
    identity = BeneficiaryIdentity(
        entity_id=1,
        is_individual=False,
        first_name=None,
        last_name="D",
        address="a",
        city="c",
        postcode=None,
        nis_country_code=112,
        fiscal_id=None,
        fiscal_id_country=None,
        dispense_override=None,
        fiche_code_override=None,
        notes=None,
    )
    return Fiche(
        name="D",
        entity_ids=[1],
        amount_eur=Decimal("1000.00"),
        native_totals={},
        accounts=["613910"],
        payments=1,
        fx_method="eur_only",
        country_code="GB",
        code="2.061",
        code_overridden=False,
        identity=identity,
    )


def test_writer_unresolved_warning(xml_db, tmp_path):
    _entity(xml_db, 9, "Nameless Ltd")
    _tx(xml_db, f"{YEAR}-06-01", "-999", 9, "613910")
    xml_db.commit()
    res = write_fiches_xml(xml_db, tmp_path / "f.xml", YEAR)
    assert any("Nameless Ltd" in w and "NOT on any fiche" in w for w in res.warnings)


# ---------------------------------------------------------------------------
# Parse + seeding round trip
# ---------------------------------------------------------------------------


def test_parse_and_seed_round_trip(xml_db, tmp_path):
    out = tmp_path / "fiches.xml"
    write_fiches_xml(xml_db, out, YEAR)

    filed = parse_belcotax_xml(out)
    assert [f.volgnummer for f in filed] == [1, 2, 3]
    by_name = {f.name: f for f in filed}
    assert by_name["Beta LLC"].amount_total == Decimal("3000.50")
    assert by_name["Beta LLC"].amount_2061 == Decimal("3000.50")
    assert by_name["Exemple"].is_individual
    assert by_name["Exemple"].first_name == "Jean"
    assert by_name["Alpha Consulting Ltd"].fiscal_id == "GB999 9999 99"
    assert by_name["Alpha Consulting Ltd"].nis_country_code == 112

    # Seed a fresh database: 2 matched (one via alias, case-insensitive),
    # 1 already-enriched (skipped), 1 unmatched.
    conn2 = get_memory_connection()
    init_db(conn2)
    try:
        _entity(conn2, 10, "ALPHA CONSULTING LTD")  # name match, different case
        _entity(conn2, 11, "Exemple Consulting")
        conn2.execute(
            "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (11, 'exemple', 'manual')"
        )
        _identity(conn2, 10, last_name="Already Confirmed")
        conn2.commit()

        report = seed_beneficiaries_from_belcotax_xml(conn2, out)
        conn2.commit()
        assert report.skipped_existing == [(10, "Alpha Consulting Ltd")]
        assert report.seeded == [(11, "Exemple")]
        assert report.unmatched == ["Beta LLC"]
        assert report.ambiguous == []

        row = conn2.execute("SELECT * FROM fiche_beneficiaries WHERE entity_id = 11").fetchone()
        assert row["is_individual"] == 1
        assert row["first_name"] == "Jean"
        assert row["last_name"] == "Exemple"
        assert row["address"] == "2 Example Road"
        assert row["city"] == "Sheffield"
        assert row["postcode"] == "S1 1AA"
        assert row["nis_country_code"] == 112
        assert row["fiscal_id_country"] == "GB"
        assert row["notes"] == "seeded from a filed relevé, confirm"
    finally:
        conn2.close()


def test_seed_ambiguous_reported_not_guessed(fdb, tmp_path):
    _entity(fdb, 1, "Twin Ltd")
    _entity(fdb, 2, "Tau BV")
    fdb.execute(
        "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (2, 'Twin Ltd', 'manual')"
    )
    fdb.commit()
    xml = tmp_path / "filed.xml"
    xml.write_bytes(
        b"<?xml version='1.0' encoding='UTF-8'?>\n<Verzendingen><Verzending>"
        b"<Aangiften><Aangifte><Opgaven><Opgave32550><Fiche28150>"
        b"<f2009_volgnummer>1</f2009_volgnummer><f2013_naam>Twin Ltd</f2013_naam>"
        b"<f2018_landwoonplaats>112</f2018_landwoonplaats>"
        b"<f50_2030_aardpersoon>2</f50_2030_aardpersoon>"
        b"<f50_2059_totaalcontrole>200</f50_2059_totaalcontrole>"
        b"<f50_2060_commissies>0</f50_2060_commissies>"
        b"<f50_2061_erelonenofvacatie>100</f50_2061_erelonenofvacatie>"
        b"<f50_2062_voordelenaardbedrag>0</f50_2062_voordelenaardbedrag>"
        b"<f50_2063_kosten>0</f50_2063_kosten><f50_2064_totaal>100</f50_2064_totaal>"
        b"</Fiche28150></Opgave32550></Opgaven></Aangifte></Aangiften>"
        b"</Verzending></Verzendingen>"
    )
    report = seed_beneficiaries_from_belcotax_xml(fdb, xml)
    assert report.ambiguous == [("Twin Ltd", [1, 2])]
    assert report.seeded == []


def test_write_fiches_xml_refuses_filed_year(xml_db, tmp_path):
    """A filed income year never gets a fresh deposit XML."""
    mark_fiches_filed(xml_db, YEAR, reference="BOW-REF-GUARD")
    xml_db.commit()
    with pytest.raises(ValidationError, match="already marked filed"):
        write_fiches_xml(xml_db, tmp_path / "refused.xml", YEAR)
    assert not (tmp_path / "refused.xml").exists()

    # Deliberate corrective re-emission stays possible.
    res = write_fiches_xml(xml_db, tmp_path / "corrective.xml", YEAR, allow_filed=True)
    assert (tmp_path / "corrective.xml").exists()
    assert len(res.fiches) == 3


def test_the_settings_accept_what_changes_the_rule():
    from komptine.exceptions import ValidationError
    from komptine.fiches import parse_fee_accounts

    # The director's 6185 is no fee by default: a chart that books fees there says so,
    # and books that recorded it as a non-fee keep doing so.
    assert parse_fee_accounts("fiche_fee_accounts", "618500") == {"618500"}
    assert parse_fee_accounts("fiche_non_fee_accounts", "6185") == {"6185"}
    assert parse_fee_accounts("fiche_non_fee_accounts", "615000") == {"615000"}
    with pytest.raises(ValidationError, match="fee account already"):
        parse_fee_accounts("fiche_fee_accounts", "618200")
    with pytest.raises(ValidationError, match="fee account already"):
        parse_fee_accounts("fiche_fee_accounts", "615000")
