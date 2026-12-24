"""Tests for the Form 275F tax-haven-payments declaration (komptine.form275f)."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from komptine.accounts import add_account
from komptine.api import create_app
from komptine.db import init_db, migrate
from komptine.exceptions import KomptineError, ValidationError
from komptine.form275f import (
    DEFAULT_THRESHOLD,
    LISTED_JURISDICTIONS,
    check_275f_not_filed,
    company_275f_info,
    compute_275f,
    is_275f_filed,
    is_listed_jurisdiction,
    load_275f_filing_data,
    load_all_275f_filing_data,
    load_form275f_beneficiaries,
    load_payment_natures,
    mark_275f_filed,
    official_jurisdiction_name_fr,
    save_275f_filing_data,
    set_payment_nature,
    write_form275f_pdf,
    write_form275f_pdf_file,
)
from tests.synthetic import fake_vat

YEAR = 2024

#: The declarant's VAT number, dotted as a company file writes it.
_VAT = fake_vat(1)
_VAT_DOTTED = f"{_VAT[:6]}.{_VAT[6:9]}.{_VAT[9:]}"


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def fdb(db_conn):
    """Accounts + a EUR/CHF/CAD bank account. Entities/txs are per-test."""
    for code, label, typ in [
        ("550000", "Banque EUR", "asset"),
        ("550100", "Banque CHF", "asset"),
        ("550200", "Banque CAD", "asset"),
        ("613000", "Honoraires", "expense"),
    ]:
        add_account(db_conn, code, label, typ)
    db_conn.commit()
    return db_conn


def _entity(conn, eid: int, name: str) -> None:
    conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (?, ?, 'supplier')", (eid, name)
    )


def _beneficiary(conn, eid: int, jurisdiction: str, name: str | None = None, nature="services"):
    conn.execute(
        "INSERT INTO form_275f_beneficiaries "
        "(entity_id, jurisdiction_code, beneficiary_name, nature) VALUES (?, ?, ?, ?)",
        (eid, jurisdiction, name, nature),
    )


_TX_SEQ = iter(range(1000, 100000))


def _tx(conn, date: str, amount: str, entity_id: int | None, *, currency="EUR") -> int:
    """Insert an outgoing bank tx (signed amount; outflow negative)."""
    txid = next(_TX_SEQ)
    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
        "currency, entity_id, import_batch) VALUES (?, 'BE00 TEST', ?, ?, ?, ?, ?, 'test')",
        (txid, date, date, amount, currency, entity_id),
    )
    return txid


def _rate(conn, currency: str, date: str, rate: str) -> None:
    conn.execute(
        "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate) "
        "VALUES (?, 'EUR', ?, ?)",
        (currency, date, rate),
    )


# ---------------------------------------------------------------------------
# Jurisdiction scoping
# ---------------------------------------------------------------------------


def test_a_listed_jurisdiction_is_recognised():
    assert "VU" in LISTED_JURISDICTIONS
    assert is_listed_jurisdiction("VU")
    assert is_listed_jurisdiction("vu")  # normalised
    assert not is_listed_jurisdiction("FR")
    assert not is_listed_jurisdiction(None)
    assert not is_listed_jurisdiction("")


def test_every_state_of_the_royal_decrees_list_is_seeded():
    """Art. 179 AR/CIR92 names thirty jurisdictions (royal decree of 1 March 2016), seven of
    them emirates of one State: twenty-four codes, each with the name the form prints."""
    from komptine.form275f import ART_179_JURISDICTIONS, OFFICIAL_JURISDICTION_NAMES_FR

    assert len(ART_179_JURISDICTIONS) == 24
    assert set(LISTED_JURISDICTIONS) >= ART_179_JURISDICTIONS
    assert {"FM", "ME", "NR", "UZ", "PN", "BL", "SO", "TM"} <= ART_179_JURISDICTIONS
    assert set(OFFICIAL_JURISDICTION_NAMES_FR) == set(LISTED_JURISDICTIONS)
    for code in ART_179_JURISDICTIONS:
        assert "art. 179" in str(LISTED_JURISDICTIONS[code]), code


def test_listed_entity_in_scope_unlisted_and_unset_out(fdb):
    _entity(fdb, 501, "Delta Services Ltd")
    _entity(fdb, 200, "Beta Conseil SARL")
    _entity(fdb, 201, "No Jurisdiction Ltd")
    _beneficiary(fdb, 501, "VU")
    _beneficiary(fdb, 200, "FR")  # confirmed but not a listed haven
    _beneficiary(fdb, 201, None)  # no confirmed jurisdiction
    _tx(fdb, f"{YEAR}-03-15", "-120000.00", 501)
    _tx(fdb, f"{YEAR}-03-15", "-120000.00", 200)
    _tx(fdb, f"{YEAR}-03-15", "-120000.00", 201)
    fdb.commit()

    result = compute_275f(fdb, YEAR)
    names = {ln.name for ln in result.declarable}
    assert names == {"Delta Services Ltd"}
    # FR and the unset entity are entirely out of scope (not even below_threshold)
    all_names = {ln.name for ln in (result.declarable + result.below_threshold)}
    assert "Beta Conseil SARL" not in all_names
    assert "No Jurisdiction Ltd" not in all_names


# ---------------------------------------------------------------------------
# Threshold boundary (€99,999.99 below / €100,000.00 declarable)
# ---------------------------------------------------------------------------


def test_threshold_boundary_below(fdb):
    _entity(fdb, 501, "Delta")
    _beneficiary(fdb, 501, "VU")
    _tx(fdb, f"{YEAR}-06-01", "-99999.99", 501)
    fdb.commit()
    result = compute_275f(fdb, YEAR)
    assert not result.declarable
    assert len(result.below_threshold) == 1
    assert result.below_threshold[0].amount_eur == Decimal("99999.99")
    assert not result.below_threshold[0].declarable


def test_threshold_boundary_exact_is_declarable(fdb):
    _entity(fdb, 501, "Delta")
    _beneficiary(fdb, 501, "VU")
    _tx(fdb, f"{YEAR}-06-01", "-100000.00", 501)
    fdb.commit()
    result = compute_275f(fdb, YEAR)
    assert len(result.declarable) == 1
    assert result.declarable[0].amount_eur == Decimal("100000.00")
    assert result.declarable[0].declarable
    assert result.total_declarable_eur == Decimal("100000.00")
    assert result.threshold == DEFAULT_THRESHOLD


# ---------------------------------------------------------------------------
# The threshold is on the TOTAL of every in-scope payment, not per beneficiary:
# art. 307 §1/2 CIR92, "la totalité des paiements effectués au cours de la
# période imposable atteint un montant minimum de 100 000 euros" (circ. 2021/C/112)
# ---------------------------------------------------------------------------


def _two_listed_beneficiaries(fdb, first: str, second: str) -> None:
    _entity(fdb, 501, "Delta")
    _entity(fdb, 502, "Epsilon")
    _beneficiary(fdb, 501, "VU")
    _beneficiary(fdb, 502, "WS")
    _tx(fdb, f"{YEAR}-03-01", first, 501)
    _tx(fdb, f"{YEAR}-04-01", second, 502)
    fdb.commit()


def test_two_beneficiaries_reaching_the_threshold_together_are_both_declared(fdb):
    _two_listed_beneficiaries(fdb, "-60000.00", "-40000.00")
    result = compute_275f(fdb, YEAR)
    assert [ln.name for ln in result.declarable] == ["Delta", "Epsilon"]
    assert all(ln.declarable for ln in result.declarable)
    assert result.below_threshold == []
    assert result.total_declarable_eur == Decimal("100000.00")


def test_a_total_below_the_threshold_declares_nobody(fdb):
    _two_listed_beneficiaries(fdb, "-60000.00", "-39999.99")
    result = compute_275f(fdb, YEAR)
    assert result.declarable == []
    assert [ln.name for ln in result.below_threshold] == ["Delta", "Epsilon"]
    assert result.total_declarable_eur == Decimal("0.00")


def test_a_small_beneficiary_is_declared_once_the_total_is_reached(fdb):
    _two_listed_beneficiaries(fdb, "-150000.00", "-500.00")
    result = compute_275f(fdb, YEAR)
    assert [ln.name for ln in result.declarable] == ["Delta", "Epsilon"]
    assert result.total_declarable_eur == Decimal("150500.00")


# ---------------------------------------------------------------------------
# Per-beneficiary aggregation across multiple payments
# ---------------------------------------------------------------------------


def test_aggregation_across_payments(fdb):
    _entity(fdb, 501, "Delta")
    _beneficiary(fdb, 501, "VU")
    _tx(fdb, f"{YEAR}-02-10", "-50000.00", 501)
    _tx(fdb, f"{YEAR}-05-12", "-35000.00", 501)
    _tx(fdb, f"{YEAR}-08-28", "-25000.00", 501)
    # an incoming payment (amount > 0) must NOT reduce the outgoing total
    _tx(fdb, f"{YEAR}-10-01", "5000.00", 501)
    fdb.commit()
    result = compute_275f(fdb, YEAR)
    assert len(result.declarable) == 1
    line = result.declarable[0]
    assert line.amount_eur == Decimal("110000.00")
    assert line.payment_count == 3  # inflow excluded
    assert line.native_totals == {"EUR": Decimal("110000.00")}


def test_year_isolation(fdb):
    _entity(fdb, 501, "Delta")
    _beneficiary(fdb, 501, "VU")
    _tx(fdb, f"{YEAR}-06-01", "-150000.00", 501)
    _tx(fdb, f"{YEAR - 1}-06-01", "-999999.00", 501)  # prior year, ignored
    fdb.commit()
    result = compute_275f(fdb, YEAR)
    assert result.declarable[0].amount_eur == Decimal("150000.00")


# ---------------------------------------------------------------------------
# Payment-date FX vs fallback
# ---------------------------------------------------------------------------


def test_payment_date_fx_and_year_end_fallback(fdb):
    _entity(fdb, 503, "Zeta Ltd")
    _beneficiary(fdb, 503, "VU")
    # payment 1: exact-date CHF rate present
    _rate(fdb, "CHF", f"{YEAR}-02-14", "1.05")
    _tx(fdb, f"{YEAR}-02-14", "-80000.00", 503, currency="CHF")
    # payment 2: no daily rate in the week before it, only a year-end rate → fallback
    _rate(fdb, "CHF", f"{YEAR}-12-31", "1.10")
    _tx(fdb, f"{YEAR}-08-20", "-60000.00", 503, currency="CHF")
    fdb.commit()
    result = compute_275f(fdb, YEAR)
    line = result.declarable[0]
    # 80000*1.05 + 60000*1.10 = 84000 + 66000 = 150000
    assert line.amount_eur == Decimal("150000.00")
    methods = {p.fx_method for p in line.payments}
    assert methods == {"payment_date", "year_end"}
    assert "payment_date" in line.fx_method and "year_end" in line.fx_method
    assert line.native_totals == {"CHF": Decimal("140000.00")}


def test_missing_rate_excludes_payment_with_warning(fdb):
    _entity(fdb, 503, "Zeta Ltd")
    _beneficiary(fdb, 503, "VU")
    # CAD payment with no rate at all → excluded, warning, EUR contribution 0
    _tx(fdb, f"{YEAR}-05-01", "-150000.00", 503, currency="CAD")
    fdb.commit()
    result = compute_275f(fdb, YEAR)
    # amount_eur == 0 → not declarable, lands in below_threshold
    assert not result.declarable
    assert len(result.below_threshold) == 1
    assert result.below_threshold[0].amount_eur == Decimal("0.00")
    assert any("no CAD" in w for w in result.warnings)


# ---------------------------------------------------------------------------
# Missing-table tolerance
# ---------------------------------------------------------------------------


def test_missing_beneficiaries_table_tolerated(fdb):
    fdb.execute("DROP TABLE form_275f_beneficiaries")
    fdb.commit()
    assert load_form275f_beneficiaries(fdb) == {}
    result = compute_275f(fdb, YEAR)
    assert result.declarable == []
    assert result.below_threshold == []
    assert any("empty or" in w for w in result.warnings)
    # basis list is still populated so the human sees what was checked
    assert any(j.code == "VU" for j in result.jurisdictions)


def test_empty_scope_when_no_listed_beneficiary(fdb):
    _entity(fdb, 200, "Beta Conseil SARL")
    _beneficiary(fdb, 200, "FR")
    fdb.commit()
    result = compute_275f(fdb, YEAR)
    assert not result.declarable
    assert any("none is in a listed" in w for w in result.warnings)


# ---------------------------------------------------------------------------
# Filing-data trio + filed guard
# ---------------------------------------------------------------------------


def test_filing_data_trio(fdb):
    assert load_275f_filing_data(fdb, YEAR, "declaration") is None
    save_275f_filing_data(fdb, YEAR, "declaration", {"note": "prepared"})
    fdb.commit()
    assert load_275f_filing_data(fdb, YEAR, "declaration") == {"note": "prepared"}
    assert load_all_275f_filing_data(fdb, YEAR) == {"declaration": {"note": "prepared"}}


def test_filed_marker_and_guard(fdb):
    assert not is_275f_filed(fdb, YEAR)
    check_275f_not_filed(fdb, YEAR)  # no raise
    mark_275f_filed(fdb, YEAR, reference="REF-275F-2024")
    fdb.commit()
    assert is_275f_filed(fdb, YEAR)
    with pytest.raises(KomptineError):
        check_275f_not_filed(fdb, YEAR)
    with pytest.raises(KomptineError):
        save_275f_filing_data(fdb, YEAR, "declaration", {"note": "too late"})


def test_reserved_filed_section(fdb):
    with pytest.raises(ValidationError):
        save_275f_filing_data(fdb, YEAR, "filed", {"filed_at": "x"})


# ---------------------------------------------------------------------------
# Official Relevé 275F PDF + per-payment nature
# ---------------------------------------------------------------------------


def _company(conn) -> None:
    for k, v in [
        ("name", "Gamma S.A"),
        ("vat_number", _VAT_DOTTED),
        ("address_street", "Rue de l'Exemple 10"),
        ("address_postal", "1000"),
        ("address_city", "Brussel"),
        ("address_country", "BE"),
    ]:
        conn.execute("INSERT INTO company_info (key, value) VALUES (?, ?)", (k, v))


def _pdf_text(pdf_bytes: bytes) -> str:
    import io

    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(pdf_bytes))
    return "\n".join(page.extract_text() for page in reader.pages)


def test_official_country_name_mapping():
    assert official_jurisdiction_name_fr("VU") == "Vanuatu"
    assert official_jurisdiction_name_fr("ws") == "Samoa"
    assert official_jurisdiction_name_fr("ZZ") == "ZZ"  # fallback = code
    assert official_jurisdiction_name_fr(None) == ""


def test_company_275f_info_reads_and_derives(fdb):
    _company(fdb)
    fdb.commit()
    info = company_275f_info(fdb)
    assert info["name"] == "Gamma S.A"
    assert info["enterprise_number"] == _VAT[2:]  # derived from BE vat_number
    assert "Rue de l'Exemple 10" in info["address"]
    assert info["address"].endswith("BE")


def test_pdf_produced_one_row_per_payment(fdb, tmp_path):
    _entity(fdb, 501, "Delta Services Ltd")
    fdb.execute(
        "INSERT INTO form_275f_beneficiaries "
        "(entity_id, jurisdiction_code, beneficiary_name, address, nature) "
        "VALUES (501, 'VU', NULL, ?, 'Services informatiques')",
        ("1 Example Road, Exampleville",),
    )
    _tx(fdb, f"{YEAR}-02-10", "-50000.00", 501)
    _tx(fdb, f"{YEAR}-05-12", "-35000.00", 501)
    _tx(fdb, f"{YEAR}-08-28", "-25000.00", 501)
    _company(fdb)
    fdb.commit()

    result = compute_275f(fdb, YEAR)
    assert len(result.declarable) == 1
    rows = sum(len(ln.payments) for ln in result.declarable)
    assert rows == 3

    out = tmp_path / "releve.pdf"
    write_form275f_pdf_file(fdb, out, YEAR)
    data = out.read_bytes()
    assert data[:4] == b"%PDF"
    text = _pdf_text(data)
    assert "Relev" in text and "275 F" in text
    assert "Vanuatu" in text
    assert "Delta Services Ltd" in text
    assert "1 Example Road" in text
    assert "TOTAL" in text
    # exercice d'imposition = income year + 1
    assert str(YEAR + 1) in text
    # one row per payment: each payment date appears (DD/MM/YYYY)
    assert "10/02/2024" in text
    assert "12/05/2024" in text
    assert "28/08/2024" in text


def test_per_payment_nature_override_wins(fdb, tmp_path):
    _entity(fdb, 501, "Delta")
    fdb.execute(
        "INSERT INTO form_275f_beneficiaries "
        "(entity_id, jurisdiction_code, beneficiary_name, address, nature) "
        "VALUES (501, 'VU', NULL, '1 Example Road, Exampleville', 'Services informatiques')"
    )
    tx1 = _tx(fdb, f"{YEAR}-02-10", "-70000.00", 501)
    _tx(fdb, f"{YEAR}-05-12", "-45000.00", 501)
    _company(fdb)
    # per-payment nature override for tx1 only
    set_payment_nature(fdb, YEAR, tx1, "Redevances")
    fdb.commit()

    assert load_payment_natures(fdb, YEAR) == {str(tx1): "Redevances"}

    result = compute_275f(fdb, YEAR)
    filing_data = load_all_275f_filing_data(fdb, YEAR)
    out = tmp_path / "nature.pdf"
    write_form275f_pdf(result, filing_data, out, company=company_275f_info(fdb), year=YEAR)
    text = _pdf_text(out.read_bytes())
    # override nature present for tx1; beneficiary nature present for the other
    assert "Redevances" in text
    assert "Services informatiques" in text


def test_set_payment_nature_roundtrip_and_clear(fdb):
    _entity(fdb, 501, "Delta")
    fdb.commit()
    set_payment_nature(fdb, YEAR, 1234, "Nature A")
    fdb.commit()
    assert load_payment_natures(fdb, YEAR) == {"1234": "Nature A"}
    set_payment_nature(fdb, YEAR, 1234, "")  # clear
    fdb.commit()
    assert load_payment_natures(fdb, YEAR) == {}


def test_set_payment_nature_filed_guard(fdb):
    mark_275f_filed(fdb, YEAR)
    fdb.commit()
    with pytest.raises(KomptineError):
        set_payment_nature(fdb, YEAR, 1234, "Nature A")


def test_pdf_empty_declaration_raises(fdb, tmp_path):
    _company(fdb)
    fdb.commit()
    result = compute_275f(fdb, YEAR)  # no beneficiaries → empty declarable
    with pytest.raises(ValidationError):
        write_form275f_pdf(
            result, {}, tmp_path / "x.pdf", company=company_275f_info(fdb), year=YEAR
        )


def test_pdf_missing_address_raises(fdb, tmp_path):
    _entity(fdb, 501, "Delta")
    # beneficiary with NO address
    fdb.execute(
        "INSERT INTO form_275f_beneficiaries "
        "(entity_id, jurisdiction_code, beneficiary_name, nature) "
        "VALUES (501, 'VU', NULL, 'Services')"
    )
    _tx(fdb, f"{YEAR}-02-10", "-130000.00", 501)
    _company(fdb)
    fdb.commit()
    result = compute_275f(fdb, YEAR)
    assert len(result.declarable) == 1
    assert not (result.declarable[0].address or "").strip()
    with pytest.raises(ValidationError):
        write_form275f_pdf_file(fdb, tmp_path / "x.pdf", YEAR)


# ---------------------------------------------------------------------------
# Dashboard route (superuser 200; fiscaliste denied)
# ---------------------------------------------------------------------------


def _make_local_get_connection(db_file):
    def _get_connection(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    return _get_connection


class TestForm275FDashboard:
    @pytest.fixture
    def app275(self, tmp_path, monkeypatch):
        from komptine.accounts import seed_accounts
        from komptine.auth import hash_password, save_users

        db_file = tmp_path / "f275.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        init_db(conn)
        migrate(conn, Path(__file__).parent.parent / "migrations")
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        conn.execute("INSERT INTO company_info (key, value) VALUES ('name', 'Gamma SA')")
        _entity(conn, 501, "Delta Services Ltd")
        _beneficiary(conn, 501, "VU")
        _tx(conn, f"{YEAR}-03-15", "-250000.00", 501)
        conn.commit()
        conn.close()

        save_users(
            {
                "boss": {"password": hash_password("pw"), "role": "superuser"},
                "clerk": {"password": hash_password("pw"), "role": "user"},
                "lawyer": {"password": hash_password("pw"), "role": "fiscaliste"},
            }
        )
        return create_app()

    @pytest.fixture
    def client(self, app275):
        with TestClient(app275) as c:
            yield c

    def test_superuser_sees_declaration(self, client):
        resp = client.get(f"/dashboard/form-275f?year={YEAR}", auth=("boss", "pw"))
        assert resp.status_code == 200
        assert "Delta Services Ltd" in resp.text
        assert "Vanuatu" in resp.text
        assert "declarable-count" in resp.text

    def test_user_sees_declaration(self, client):
        resp = client.get(f"/dashboard/form-275f?year={YEAR}", auth=("clerk", "pw"))
        assert resp.status_code == 200
        assert "Delta Services Ltd" in resp.text

    def test_fiscaliste_denied(self, client):
        resp = client.get(f"/dashboard/form-275f?year={YEAR}", auth=("lawyer", "pw"))
        assert resp.status_code == 403

    def test_xlsx_export_superuser(self, client):
        import io

        from openpyxl import load_workbook

        resp = client.get(f"/dashboard/form-275f.xlsx?year={YEAR}", auth=("boss", "pw"))
        assert resp.status_code == 200
        wb = load_workbook(io.BytesIO(resp.content))
        assert wb.sheetnames == ["Declaration", "Paiements", "Base juridictions"]

    def test_pdf_export_superuser(self, client, tmp_path, monkeypatch):
        # give the beneficiary a confirmed address so the PDF can emit
        from komptine.db import get_connection

        conn = get_connection()
        conn.execute(
            "UPDATE form_275f_beneficiaries SET address = ? WHERE entity_id = 501",
            ("1 Example Road, Exampleville",),
        )
        conn.commit()
        conn.close()
        resp = client.get(f"/dashboard/form-275f.pdf?year={YEAR}", auth=("boss", "pw"))
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/pdf"
        assert resp.content[:4] == b"%PDF"
        assert "275F" in resp.headers["content-disposition"]

    def test_pdf_export_missing_address_409(self, client):
        # the beneficiary has no address → mandatory column missing → 409
        resp = client.get(f"/dashboard/form-275f.pdf?year={YEAR}", auth=("boss", "pw"))
        assert resp.status_code == 409

    def test_pdf_export_fiscaliste_denied(self, client):
        resp = client.get(f"/dashboard/form-275f.pdf?year={YEAR}", auth=("lawyer", "pw"))
        assert resp.status_code == 403
