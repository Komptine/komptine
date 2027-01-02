"""Tests for the deterministic UBL 2.0 e-invoice parser + importer.

Fixtures are modelled on the pièces an accountant's software exports (names
and numbers synthetic): a plain 21% invoice, a multi-rate restaurant invoice, a
foreign-VAT French invoice, a person-name stub, a placeholder supplier, a
source-marked credit note, plus crafted structural edge cases.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal

import pytest

from komptine.db import init_db
from komptine.documents import validate_vat_lines
from komptine.ubl import (
    OwnCompany,
    import_ubl_batch,
    is_belgian_enterprise_number,
    looks_like_person_name,
    parse_ubl_invoice,
)
from komptine.utils import normalize_vat_number
from tests.synthetic import valid_vat

#: A supplier's enterprise number: is_belgian_enterprise_number checks its modulo 97, so it
#: is computed from fake digits; KBO_OTHER is a second one, NINE_DIGITS_MOD97 a 9-digit
#: number that passes the check by coincidence.
KBO = valid_vat(1)[2:]
KBO_OTHER = valid_vat(2)[2:]
NINE_DIGITS_MOD97 = valid_vat(3)[3:]

_HEADER = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<Invoice xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:'
    'CommonBasicComponents-2" xmlns:cac="urn:oasis:names:specification:ubl:'
    'schema:xsd:CommonAggregateComponents-2" '
    'xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2">'
)


def _ubl(
    *,
    doc_id="57310864",
    date="2023-05-17",
    type_code="380",
    supplier="EXEMPLE CONSEIL SRL",
    kbo=KBO,
    country="BE",
    payable="285.56",
    subtotals=(("236.00", "49.56", "21.0"),),
    note="pièce",
) -> bytes:
    """Build a minimal but structurally faithful UBL Invoice."""
    party = ""
    if supplier is not None or kbo is not None:
        ident = (
            f'<cac:PartyIdentification><cbc:ID schemeAgencyID="BE" '
            f'schemeAgencyName="KBO">{kbo}</cbc:ID></cac:PartyIdentification>'
            if kbo is not None
            else ""
        )
        name = (
            f"<cac:PartyName><cbc:Name>{supplier}</cbc:Name></cac:PartyName>"
            if supplier is not None
            else ""
        )
        addr = (
            f"<cac:PostalAddress><cac:Country><cbc:IdentificationCode>{country}"
            f"</cbc:IdentificationCode></cac:Country></cac:PostalAddress>"
            if country is not None
            else ""
        )
        party = (
            f"<cac:AccountingSupplierParty><cac:Party>{ident}{name}{addr}"
            f"</cac:Party></cac:AccountingSupplierParty>"
        )
    lines = ""
    for base, vat, pct in subtotals:
        cat = (
            f"<cac:TaxCategory><cbc:Percent>{pct}</cbc:Percent></cac:TaxCategory>"
            if pct is not None
            else ""
        )
        lines += (
            "<cac:TaxSubtotal>"
            f'<cbc:TaxableAmount currencyID="EUR">{base}</cbc:TaxableAmount>'
            f'<cbc:TaxAmount currencyID="EUR">{vat}</cbc:TaxAmount>'
            f"{cat}</cac:TaxSubtotal>"
        )
    return (
        _HEADER
        + f"<cbc:ID>{doc_id}</cbc:ID>"
        + f"<cbc:IssueDate>{date}</cbc:IssueDate>"
        + f'<cbc:InvoiceTypeCode listID="UNCL1001">{type_code}</cbc:InvoiceTypeCode>'
        + f"<cbc:Note>{note}</cbc:Note>"
        + party
        + f"<cac:TaxTotal>{lines}</cac:TaxTotal>"
        + "<cac:LegalMonetaryTotal>"
        + f'<cbc:PayableAmount currencyID="EUR">{payable}</cbc:PayableAmount>'
        + "</cac:LegalMonetaryTotal>"
        + "</Invoice>"
    ).encode("utf-8")


# --- enterprise-number / person-name helpers ------------------------------


@pytest.mark.parametrize(
    "num,expected",
    [
        (KBO, True),  # a valid BE number
        (KBO_OTHER, True),  # another valid BE number
        (KBO[1:], True),  # 9-digit form of a valid BE number
        ("123456789", False),  # a foreign supplier's number
        ("987654321", False),  # another foreign number
        ("", False),
        ("not-a-number", False),
        ("12345", False),
    ],
)
def test_is_belgian_enterprise_number(num, expected):
    assert is_belgian_enterprise_number(num) is expected


@pytest.mark.parametrize(
    "s,expected",
    [
        ("Marie Exemple", True),
        ("JEAN EXEMPLE", True),
        ("Exemple Jean Mr", True),
        ("57310864", False),  # invoice number
        ("K12/2023/00731", False),
        ("2023-0187", False),
        ("Supermarket", False),  # single word
        ("", False),
        (None, False),
    ],
)
def test_looks_like_person_name(s, expected):
    assert looks_like_person_name(s) is expected


# --- parser: happy paths --------------------------------------------------


def test_real_invoice_belgian_vat():
    res = parse_ubl_invoice(_ubl())
    assert res.ok
    p = res.parsed
    assert p["supplier_or_customer"] == "EXEMPLE CONSEIL SRL"
    assert p["document_number"] == "57310864"
    assert p["document_date"] == "2023-05-17"
    assert p["document_type"] == "purchase_invoice"
    assert p["supplier_vat"] == KBO[1:]  # canonical core, leading zero stripped
    assert p["supplier_country_code"] == "BE"
    assert p["amount_incl_vat"] == "285.56"
    assert p["vat_lines"] == [
        {
            "vat_rate": "0.21",
            "base_amount": "236.00",
            "vat_amount": "49.56",
            "vat_grid_code": "82",
        }
    ]
    # validates against the real komptine validator
    validate_vat_lines(p["vat_lines"], document_type=p["document_type"])


def test_multi_rate_invoice_no_kbo():
    # A restaurant: 12% + 21%, no KBO
    res = parse_ubl_invoice(
        _ubl(
            doc_id="20417/20533",
            supplier="BISTRO EXEMPLE",
            kbo=None,
            country=None,
            payable="67.00",
            subtotals=(("46.43", "5.57", "12.0"), ("12.40", "2.60", "21.0")),
        )
    )
    assert res.ok
    assert res.parsed["supplier_vat"] is None
    assert any("no supplier VAT id" in f for f in res.flags)
    rates = sorted(vl["vat_rate"] for vl in res.parsed["vat_lines"])
    assert rates == ["0.12", "0.21"]
    validate_vat_lines(res.parsed["vat_lines"], document_type="purchase_invoice")


def test_no_percent_zero_vat_receipt():
    # Supermarket receipt: base only, no VAT, no percent
    res = parse_ubl_invoice(
        _ubl(
            doc_id="30561/23/04718",
            supplier="Exemple Market",
            payable="18.35",
            subtotals=(("18.35", "0.00", None),),
        )
    )
    assert res.ok
    line = res.parsed["vat_lines"][0]
    assert line["vat_rate"] == "0"
    assert line["vat_amount"] == "0.00"


@pytest.mark.parametrize(
    ("net", "tax", "rate", "base", "deductible"),
    [
        # a tax that is not the rate's exact product folds: 5.5 % is not 6 %
        ("100.00", "5.50", "0", "105.50", "0"),
        ("100.00", "12.50", "0", "112.50", "0"),
        ("100.00", "6.00", "0.06", "100.00", "6.00"),
        # a genuine 21 % invoice: 47.10 x 21 % = 9.891, stated rounded to the cent
        ("47.10", "9.89", "0.21", "47.10", "9.89"),
        # 6 % and 12 % both round to 0.01 on a 0.10 base: ambiguous, so it folds
        ("0.10", "0.01", "0", "0.11", "0"),
    ],
)
def test_missing_percent_requires_a_rate_that_reproduces_the_tax(net, tax, rate, base, deductible):
    total = Decimal(net) + Decimal(tax)
    result = parse_ubl_invoice(_ubl(subtotals=((net, tax, None),), payable=str(total)))
    assert result.ok
    line = result.parsed["vat_lines"][0]
    assert (line["vat_rate"], line["base_amount"], line["vat_amount"]) == (rate, base, deductible)
    if rate == "0":
        # the rate is missing, not foreign: the flag must not call it non-Belgian
        assert any("rate not stated" in flag and "unique" in flag for flag in result.flags)
        assert not any("non-Belgian" in flag for flag in result.flags)


def test_missing_percent_discount_line_rounds_away_from_zero():
    # a negative subtotal (a discount) rounds like its positive twin: -9.891 -> -9.89
    result = parse_ubl_invoice(
        _ubl(
            subtotals=(("100.00", "21.00", None), ("-47.10", "-9.89", None)),
            payable="64.01",
        )
    )
    assert result.ok
    lines = result.parsed["vat_lines"]
    assert [(x["vat_rate"], x["vat_amount"]) for x in lines] == [
        ("0.21", "21.00"),
        ("0.21", "-9.89"),
    ]


def test_foreign_vat_zeroed_and_folded():
    # French 20% invoice — non-Belgian, not reclaimable
    res = parse_ubl_invoice(
        _ubl(
            doc_id="FR-123",
            supplier="EXEMPLE FOURNITURES SAS",
            kbo=None,
            country="FR",
            payable="1662.00",
            subtotals=(("1385.00", "277.00", "20.0"),),
        )
    )
    assert res.ok
    line = res.parsed["vat_lines"][0]
    assert line["vat_rate"] == "0"
    assert line["vat_amount"] == "0"
    assert line["base_amount"] == "1662.00"  # 1385 + 277 folded
    assert any("non-Belgian VAT" in f for f in res.flags)
    # still reconciles to payable
    assert res.parsed["amount_incl_vat"] == "1662.00"
    validate_vat_lines(res.parsed["vat_lines"], document_type="purchase_invoice")


def test_country_guard_rejects_coincidental_mod97():
    # A 9-digit number that passes mod-97 but the supplier is in GB → name only
    res = parse_ubl_invoice(
        _ubl(
            supplier="Exemple Ltd",
            kbo=NINE_DIGITS_MOD97,
            country="GB",
            payable="64.80",
            subtotals=(("64.80", "0.00", None),),
        )
    )
    assert res.ok
    assert res.parsed["supplier_vat"] is None
    assert any("not a valid Belgian VAT" in f for f in res.flags)


# --- parser: review gating ------------------------------------------------


def test_person_name_stub_routed_to_review():
    res = parse_ubl_invoice(
        _ubl(
            doc_id="Marie Exemple",
            supplier="Onbekend",
            kbo=None,
            country=None,
            payable="1342.70",
            subtotals=(("1342.70", "0.00", None),),
        )
    )
    assert res.status == "review"
    assert res.parsed is None
    # both the person-id AND placeholder-supplier triggers fire
    assert any("person" in r for r in res.review_reasons)
    assert any("unidentifiable supplier" in r for r in res.review_reasons)


def test_placeholder_supplier_routed_to_review():
    for name in ("Onbekende leverancier / Fournisseur inconnu", "Onbekend", "DCL"):
        res = parse_ubl_invoice(_ubl(doc_id="INV-1", supplier=name, kbo=None, country=None))
        assert res.status == "review", name
        assert any("unidentifiable supplier" in r for r in res.review_reasons)


def test_missing_supplier_name_routed_to_review():
    res = parse_ubl_invoice(_ubl(supplier=None, kbo=None, country=None))
    assert res.status == "review"
    assert any("supplier name missing" in r for r in res.review_reasons)


def test_credit_note_type_381_routed_to_review():
    res = parse_ubl_invoice(_ubl(type_code="381"))
    assert res.status == "review"
    assert any("credit note" in r for r in res.review_reasons)


def test_zero_amount_routed_to_review():
    res = parse_ubl_invoice(_ubl(payable="0.00", subtotals=(("0.00", "0.00", None),)))
    assert res.status == "review"
    assert any("≤ 0" in r for r in res.review_reasons)


def test_missing_date_routed_to_review():
    res = parse_ubl_invoice(_ubl(date=""))
    assert res.status == "review"
    assert any("IssueDate missing" in r for r in res.review_reasons)


def test_total_mismatch_routed_to_review():
    # lines sum to 285.56 but payable claims 999.00
    res = parse_ubl_invoice(_ubl(payable="999.00"))
    assert res.status == "review"
    assert any("do not reconcile" in r for r in res.review_reasons)


def test_malformed_xml_routed_to_review():
    res = parse_ubl_invoice(b"<Invoice><broken")
    assert res.status == "review"
    assert any("malformed XML" in r for r in res.review_reasons)


def test_non_invoice_root_routed_to_review():
    data = (
        b'<?xml version="1.0"?><ClientListingConsignment '
        b'xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"/>'
    )
    res = parse_ubl_invoice(data)
    assert res.status == "review"
    assert any("unexpected root" in r for r in res.review_reasons)


def test_grid_override():
    res = parse_ubl_invoice(_ubl(), default_purchase_grid="81")
    assert res.parsed["vat_lines"][0]["vat_grid_code"] == "81"
    assert any("defaulted to 81" in f for f in res.flags)


# --- batch importer (integration, in-memory DB + fake storage) ------------


@pytest.fixture
def batch_env(tmp_path, monkeypatch):
    """Temp-file DB + fake R2 serving in-memory UBL bytes."""
    db_file = tmp_path / "ubl.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    init_db(conn)
    conn.commit()
    conn.close()

    def factory(*_a, **_k):
        c = sqlite3.connect(str(db_file))
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c

    store: dict[str, bytes] = {}

    def fake_download(file_id):
        return store[file_id], f"{file_id}.xml", "application/xml"

    monkeypatch.setattr("komptine.storage.download_file", fake_download)
    _the_company(factory, vat=None)  # the batch refuses to run without the company's identity
    return factory, store


def _register(factory, store, file_id, data, filename, content_type="application/xml"):
    store[file_id] = data
    c = factory()
    c.execute(
        "INSERT INTO document_files (id, filename, content_type, file_size) VALUES (?, ?, ?, ?)",
        (file_id, filename, content_type, len(data)),
    )
    c.commit()
    c.close()


@pytest.mark.parametrize(
    "filename,content_type",
    [
        ("inv.xml", "text/xml"),  # what `komptine file upload` stores on Windows (mimetypes)
        ("INV.XML", "application/octet-stream"),  # an upload that gave no XML type
        ("inv", "text/xml"),
    ],
)
def test_batch_reads_an_xml_file_whatever_its_stored_type(batch_env, filename, content_type):
    factory, store = batch_env
    _register(factory, store, "f" * 32, _ubl(), filename, content_type)
    _register(factory, store, "0" * 32, b"%PDF-1.4", "scan.pdf", "application/pdf")
    res = import_ubl_batch(factory, dry_run=True)
    assert [o.filename for o in res.outcomes] == [filename]
    assert res.created == 1  # planned


def test_batch_dry_run_creates_nothing(batch_env):
    factory, store = batch_env
    _register(factory, store, "a" * 32, _ubl(), "inv.xml")
    _register(
        factory,
        store,
        "b" * 32,
        _ubl(
            doc_id="Marie Exemple",
            supplier="Onbekend",
            kbo=None,
            country=None,
            payable="10.00",
            subtotals=(("10.00", "0.00", None),),
        ),
        "stub.xml",
    )
    res = import_ubl_batch(factory, dry_run=True)
    assert res.total == 2
    assert res.created == 1  # "planned"
    assert res.review == 1
    # dry-run wrote nothing
    c = factory()
    assert c.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"] == 0
    c.close()


def test_batch_apply_creates_document_and_dedups(batch_env):
    factory, store = batch_env
    _register(factory, store, "c" * 32, _ubl(), "inv.xml")
    res = import_ubl_batch(factory, dry_run=False)
    assert res.created == 1
    c = factory()
    doc = c.execute("SELECT * FROM documents").fetchone()
    assert doc["supplier_or_customer"] == "EXEMPLE CONSEIL SRL"
    assert doc["amount_incl_vat"] == "285.56"
    # entity resolved by VAT and linked
    assert doc["entity_id"] is not None
    vls = c.execute(
        "SELECT * FROM document_vat_lines WHERE document_id = ?", (doc["id"],)
    ).fetchall()
    assert len(vls) == 1 and vls[0]["vat_grid_code"] == "82"
    c.close()

    # A second file with the SAME supplier+number+date is a composite duplicate
    _register(factory, store, "d" * 32, _ubl(), "inv-copy.xml")
    res2 = import_ubl_batch(factory, dry_run=False)
    # 'c' already a document (not re-enumerated); 'd' is a composite dup → skipped
    assert res2.duplicates == 1
    assert res2.created == 0
    c = factory()
    assert c.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"] == 1
    c.close()


def test_batch_no_llm_fallback(batch_env, monkeypatch):
    """The apply path must never invoke the billable LLM entity matcher."""
    factory, store = batch_env

    def _boom(*_a, **_k):
        raise AssertionError("LLM fuzzy-match must not be called (use_llm_fallback)")

    monkeypatch.setattr("komptine.entities.llm_match_entity", _boom, raising=False)
    # a supplier with no VAT and no existing alias → new entity by name, no LLM
    _register(
        factory,
        store,
        "e" * 32,
        _ubl(
            doc_id="INV-9",
            supplier="Brand New Vendor BV",
            kbo=None,
            country=None,
            payable="121.00",
            subtotals=(("100.00", "21.00", "21.0"),),
        ),
        "new.xml",
    )
    res = import_ubl_batch(factory, dry_run=False)
    assert res.created == 1


# --- the company's own e-invoices ---------------------------

#: The company's enterprise number (VAT number BE + it), from fake digits like KBO.
OWN_KBO = valid_vat(7)[2:]


def _the_company(factory, *, vat: str | None) -> None:
    """Record the company "Alpha NV", with its own entity (holding its VAT number)."""
    from komptine.entities import add_vat_number, ensure_own_entity

    c = factory()
    c.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('name', 'Alpha NV')")
    if vat is not None:
        c.execute(
            "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_number', ?)", (vat,)
        )
    own = ensure_own_entity(c, "Alpha NV")
    if vat is not None:
        add_vat_number(c, own, vat)
    c.commit()
    c.close()


def _own_sale(**overrides) -> bytes:
    arguments = {"doc_id": "F2026-0042", "date": "2026-10-15", "supplier": "Alpha NV"}
    arguments.update(overrides)
    return _ubl(**arguments)


def test_an_own_e_invoice_the_batch_cannot_place_is_never_a_purchase(batch_env):
    """The company as its seller and no customer on it: the review list with what to do,
    never a purchase whose output VAT would be deducted (grid 82, VAT on 59)."""
    factory, store = batch_env
    _the_company(factory, vat=f"BE{OWN_KBO}")
    _register(factory, store, "a" * 32, _own_sale(kbo=OWN_KBO), "F2026-0042.xml")
    _register(factory, store, "b" * 32, _ubl(), "purchase.xml")  # a supplier's: still read

    for dry_run in (True, False):
        res = import_ubl_batch(factory, dry_run=dry_run)
        own = next(o for o in res.outcomes if o.filename == "F2026-0042.xml")
        assert own.status == "review"
        assert "issued by the company itself" in own.review_reasons[0]
        assert f"the seller is {OWN_KBO}" in own.review_reasons[0]
        assert "komptine doc record" in own.review_reasons[0]
        assert any("customer" in reason for reason in own.review_reasons[1:])
    c = factory()
    documents = [r["supplier_or_customer"] for r in c.execute("SELECT * FROM documents")]
    c.close()
    assert documents == ["EXEMPLE CONSEIL SRL"]


@pytest.mark.parametrize(
    ("vat", "invoice"),
    [
        # Its name alone: no number on the invoice, none recorded.
        (None, _own_sale(supplier="ALPHA NV", kbo=None)),
        # Its VAT number on the tax scheme only, a GLN as the party id.
        (
            f"BE{OWN_KBO}",
            _own_sale(supplier="Alpha", kbo="5400000000013").replace(
                b"</cac:Party></cac:AccountingSupplierParty>",
                f"<cac:PartyTaxScheme><cbc:CompanyID>BE{OWN_KBO}</cbc:CompanyID>"
                "</cac:PartyTaxScheme></cac:Party></cac:AccountingSupplierParty>".encode(),
            ),
        ),
    ],
    ids=["by-name", "by-tax-scheme-number"],
)
def test_the_company_is_recognised_by_its_name_or_any_of_its_numbers(batch_env, vat, invoice):
    factory, store = batch_env
    _the_company(factory, vat=vat)
    _register(factory, store, "c" * 32, invoice, "own.xml")
    res = import_ubl_batch(factory, dry_run=True)
    assert (res.created, res.review) == (0, 1)
    assert "issued by the company itself" in res.outcomes[0].review_reasons[0]


def test_ubl_batch_dry_run_says_an_own_invoice_is_not_read(batch_env, monkeypatch):
    from click.testing import CliRunner

    from komptine.cli import main

    factory, store = batch_env
    _the_company(factory, vat=f"BE{OWN_KBO}")
    _register(factory, store, "d" * 32, _own_sale(kbo=OWN_KBO), "F2026-0042.xml")
    monkeypatch.setattr("komptine.cli.get_connection", factory)
    out = CliRunner().invoke(main, ["import", "ubl-batch", "--dry-run"]).output
    assert "would create   0" in out and "review-list    1" in out
    assert "issued by the company itself" in out


def test_ubl_batch_dry_run_counts_the_sales_and_names_each_kind(batch_env, monkeypatch):
    from click.testing import CliRunner

    from komptine.cli import main

    factory, store = batch_env
    _the_company(factory, vat=f"BE{OWN_KBO}")
    _register(factory, store, "d" * 32, _sale(), "F2026-0042.xml")
    _register(factory, store, "e" * 32, _bis3(root="CreditNote", doc_id="CN-9"), "cn.xml")
    monkeypatch.setattr("komptine.cli.get_connection", factory)
    out = CliRunner().invoke(main, ["import", "ubl-batch", "--dry-run", "--show", "all"]).output
    assert "would create   2" in out
    assert "1 sale(s), 1 credit note(s)" in out
    assert "(sale)" in out and "(credit note)" in out


# --- Peppol: the seller's VAT on its tax scheme, the buyer -----

#: A Dutch VAT number of the right shape, from fake digits (no state's check applies here).
NL_VAT = "NL000000001B00"


def _tax_scheme(company_id: str, scheme: str = "VAT") -> str:
    return (
        f"<cac:PartyTaxScheme><cbc:CompanyID>{company_id}</cbc:CompanyID>"
        f"<cac:TaxScheme><cbc:ID>{scheme}</cbc:ID></cac:TaxScheme></cac:PartyTaxScheme>"
    )


def _peppol(*, seller: str = "", buyer: str | None = None, **overrides) -> bytes:
    """A UBL invoice with more on the seller's party and, if given, a buyer party."""
    data = _ubl(**overrides)
    end = b"</cac:Party></cac:AccountingSupplierParty>"
    data = data.replace(end, seller.encode() + end)
    if buyer is not None:
        party = (
            f"<cac:AccountingCustomerParty><cac:Party>{buyer}</cac:Party>"
            "</cac:AccountingCustomerParty>"
        )
        data = data.replace(b"<cac:TaxTotal>", party.encode() + b"<cac:TaxTotal>")
    return data


def test_the_seller_s_vat_comes_from_its_tax_scheme():
    """A GLN as the party id, the VAT number on the tax scheme: Peppol BIS's seller."""
    res = parse_ubl_invoice(_peppol(kbo="5400000000013", seller=_tax_scheme(f"BE{KBO}")))
    assert res.ok
    assert res.parsed["supplier_vat"] == f"BE{KBO}"
    assert res.parsed["supplier_country_code"] == "BE"
    assert not any("supplier" in f for f in res.flags)  # no fallback to the name


def test_a_foreign_seller_keeps_its_vat_number():
    res = parse_ubl_invoice(_peppol(kbo=None, country="NL", seller=_tax_scheme(NL_VAT)))
    assert res.parsed["supplier_vat"] == NL_VAT
    assert res.parsed["supplier_country_code"] == "NL"


@pytest.mark.parametrize(
    "scheme",
    [_tax_scheme(f"BE{KBO[:-2]}00"), _tax_scheme(f"BE{KBO_OTHER}", scheme="FC")],
    ids=["bad-checksum", "not-a-vat-scheme"],
)
def test_a_tax_scheme_id_that_is_no_vat_number_is_not_used(scheme):
    res = parse_ubl_invoice(_peppol(seller=scheme))
    assert res.parsed["supplier_vat"] == normalize_vat_number(KBO)  # the party id, as before
    if "FC" not in scheme:
        assert any("is not a VAT number" in f for f in res.flags)


def test_the_seller_s_registered_name_when_it_has_no_trading_name():
    legal = (
        "<cac:PartyLegalEntity><cbc:RegistrationName>Exemple Conseil SRL"
        "</cbc:RegistrationName></cac:PartyLegalEntity>"
    )
    res = parse_ubl_invoice(_peppol(supplier=None, seller=legal))
    assert res.ok and res.parsed["supplier_or_customer"] == "Exemple Conseil SRL"


def _addressees(factory) -> list:
    c = factory()
    try:
        own = c.execute("SELECT value FROM company_info WHERE key = 'own_entity_id'").fetchone()
        rows = c.execute("SELECT addressee_entity_id FROM documents ORDER BY document_number")
        return [r["addressee_entity_id"] == int(own["value"]) for r in rows]
    finally:
        c.close()


def test_a_purchase_whose_buyer_is_the_company_is_addressed_to_it(batch_env):
    """An e-invoice that names its buyer does not wait on the pending-addressee queue."""
    factory, store = batch_env
    _the_company(factory, vat=f"BE{OWN_KBO}")
    to_us = _peppol(doc_id="INV-1", buyer=_tax_scheme(f"BE{OWN_KBO}"))
    by_name = _peppol(
        doc_id="INV-2", buyer="<cac:PartyName><cbc:Name>ALPHA NV</cbc:Name></cac:PartyName>"
    )
    to_someone = _peppol(doc_id="INV-3", buyer=_tax_scheme(f"BE{KBO_OTHER}"))
    no_buyer = _ubl(doc_id="INV-4")
    for n, data in enumerate((to_us, by_name, to_someone, no_buyer)):
        _register(factory, store, f"{n}" * 32, data, f"inv-{n}.xml")

    plan = import_ubl_batch(factory, dry_run=True)
    assert (plan.created, plan.to_company) == (4, 2)
    done = import_ubl_batch(factory, dry_run=False)
    assert (done.created, done.to_company) == (4, 2)
    assert _addressees(factory) == [True, True, False, False]


def test_the_batch_refuses_a_company_it_cannot_recognise(batch_env):
    from komptine.exceptions import ValidationError

    factory, store = batch_env
    c = factory()
    c.execute("DELETE FROM company_info")
    c.commit()
    c.close()
    _register(factory, store, "a" * 32, _ubl(), "inv.xml")
    with pytest.raises(ValidationError, match="Record the company first"):
        import_ubl_batch(factory, dry_run=True)


# --- Peppol BIS Billing 3: credit notes, and the company's own sales -----

#: A customer's enterprise number, and the parties as (name, VAT number, country).
CUSTOMER_KBO = valid_vat(8)[2:]
SUPPLIER = ("EXEMPLE CONSEIL SRL", f"BE{KBO}", "BE")
ALPHA = ("Alpha NV", f"BE{OWN_KBO}", "BE")
BETA = ("Beta SRL", f"BE{CUSTOMER_KBO}", "BE")
NL_CUSTOMER = ("Gamma BV", NL_VAT, "NL")
US_CUSTOMER = ("Delta Inc", None, "US")

_TYPE_CODE = {"Invoice": ("InvoiceTypeCode", "380"), "CreditNote": ("CreditNoteTypeCode", "381")}


def _bis3_party(role: str, party: tuple | None) -> str:
    if party is None:
        return ""
    name, vat, country = party
    return (
        f"<cac:Accounting{role}Party><cac:Party>"
        f"<cac:PartyName><cbc:Name>{name}</cbc:Name></cac:PartyName>"
        f"<cac:PostalAddress><cac:Country><cbc:IdentificationCode>{country}"
        "</cbc:IdentificationCode></cac:Country></cac:PostalAddress>"
        f"{_tax_scheme(vat) if vat else ''}"
        f"</cac:Party></cac:Accounting{role}Party>"
    )


def _tax_subtotal(base, vat, percent, category) -> str:
    return (
        "<cac:TaxSubtotal>"
        f'<cbc:TaxableAmount currencyID="EUR">{base}</cbc:TaxableAmount>'
        f'<cbc:TaxAmount currencyID="EUR">{vat}</cbc:TaxAmount>'
        "<cac:TaxCategory>"
        + (f"<cbc:ID>{category}</cbc:ID>" if category else "")
        + (f"<cbc:Percent>{percent}</cbc:Percent>" if percent is not None else "")
        + "<cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme>"
        "</cac:TaxCategory></cac:TaxSubtotal>"
    )


def _bis3(
    *,
    root="Invoice",
    type_code=None,
    doc_id="F2026-0042",
    date="2026-08-15",
    seller=SUPPLIER,
    buyer=ALPHA,
    payable="121.00",
    subtotals=(("100.00", "21.00", "21", "S"),),
    line_subtotals=(),
) -> bytes:
    """A Peppol BIS Billing 3 invoice or credit note; a subtotal is (base, VAT, percent,
    tax category)."""
    code_tag, code = _TYPE_CODE[root]
    breakdown = "".join(_tax_subtotal(*subtotal) for subtotal in subtotals)
    lines = "".join(
        f"<cac:{root}Line><cac:TaxTotal>{_tax_subtotal(*subtotal)}</cac:TaxTotal></cac:{root}Line>"
        for subtotal in line_subtotals
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<{root} xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:'
        'CommonBasicComponents-2" xmlns:cac="urn:oasis:names:specification:ubl:'
        'schema:xsd:CommonAggregateComponents-2" '
        f'xmlns="urn:oasis:names:specification:ubl:schema:xsd:{root}-2">'
        f"<cbc:ID>{doc_id}</cbc:ID><cbc:IssueDate>{date}</cbc:IssueDate>"
        f"<cbc:{code_tag}>{type_code or code}</cbc:{code_tag}>"
        + _bis3_party("Supplier", seller)
        + _bis3_party("Customer", buyer)
        + f"<cac:TaxTotal>{breakdown}</cac:TaxTotal>"
        "<cac:LegalMonetaryTotal>"
        f'<cbc:PayableAmount currencyID="EUR">{payable}</cbc:PayableAmount>'
        f"</cac:LegalMonetaryTotal>{lines}</{root}>"
    ).encode("utf-8")


def test_a_credit_note_received_is_a_purchase_credit_note():
    """Peppol's CreditNote states what it credits as positive amounts: read like the
    invoice, as the type the VAT return places in grids 85 and 63."""
    res = parse_ubl_invoice(_bis3(root="CreditNote", doc_id="CN-9"))
    assert res.ok, res.review_reasons
    assert res.parsed["document_type"] == "credit_note_purchase_reversal"
    assert res.parsed["supplier_or_customer"] == "EXEMPLE CONSEIL SRL"
    assert res.parsed["amount_incl_vat"] == "121.00"
    assert res.parsed["vat_lines"] == [
        {"vat_rate": "0.21", "base_amount": "100.00", "vat_amount": "21.00", "vat_grid_code": "82"}
    ]
    validate_vat_lines(res.parsed["vat_lines"], document_type=res.parsed["document_type"])


@pytest.mark.parametrize(
    ("payable", "subtotals"),
    [
        ("-121.00", (("-100.00", "-21.00", "21", "S"),)),
        ("79.00", (("100.00", "21.00", "21", "S"), ("-42.00", "0.00", "0", "Z"))),
    ],
    ids=["all-negative", "mixed-signs"],
)
def test_a_credit_note_with_a_negative_amount_stays_in_review(payable, subtotals):
    """Which way the money goes is no longer what the document type says: a human reads it."""
    res = parse_ubl_invoice(_bis3(root="CreditNote", payable=payable, subtotals=subtotals))
    assert res.status == "review"
    assert any("credit note" in r and "negative" in r for r in res.review_reasons)


def test_a_credit_note_of_another_type_stays_in_review():
    """A self-billed credit note (261) is issued by the buyer: not the plain 381."""
    res = parse_ubl_invoice(_bis3(root="CreditNote", type_code="261"))
    assert res.status == "review"
    assert any("261" in r for r in res.review_reasons)


def _alpha() -> OwnCompany:
    """The company as the batch knows it: its number and its name."""
    from komptine.utils import VatNumber

    return OwnCompany(
        numbers=frozenset({VatNumber.parse(f"BE{OWN_KBO}").core}), names=frozenset({"alpha nv"})
    )


def _sale(**overrides) -> bytes:
    """An e-invoice the company issued: Alpha NV sells to Beta SRL."""
    arguments = {"seller": ALPHA, "buyer": BETA}
    arguments.update(overrides)
    return _bis3(**arguments)


def test_a_sale_and_a_purchase_with_one_number_and_date_are_both_read(batch_env):
    """Beta SRL bills the company 2026-001 on the day the company bills Beta SRL 2026-001."""
    factory, store = batch_env
    _the_company(factory, vat=f"BE{OWN_KBO}")
    purchase = _bis3(seller=BETA, buyer=ALPHA, doc_id="2026-001", date="2026-08-15")
    sale = _sale(doc_id="2026-001", date="2026-08-15")
    _register(factory, store, "a" * 32, purchase, "purchase.xml")
    _register(factory, store, "b" * 32, sale, "sale.xml")
    _register(
        factory,
        store,
        "c" * 32,
        sale.replace(b"</Invoice>", b"<!-- copy --></Invoice>"),
        "sale-copy.xml",
    )

    res = import_ubl_batch(factory, dry_run=False)

    status = {o.filename: o.status for o in res.outcomes}
    assert status["purchase.xml"] == "created"
    assert sorted((status["sale.xml"], status["sale-copy.xml"])) == ["created", "duplicate"]
    c = factory()
    kinds = sorted(r["document_type"] for r in c.execute("SELECT document_type FROM documents"))
    c.close()
    assert kinds == ["purchase_invoice", "sale_invoice"]
    # Read again, both are already in the books.
    _register(factory, store, "d" * 32, purchase + b" ", "purchase-again.xml")
    again = import_ubl_batch(factory, dry_run=True)
    assert [o.status for o in again.outcomes if o.filename == "purchase-again.xml"] == ["duplicate"]


_EFFF_LINES = (("60.00", "12.60", "21", "S"), ("40.00", "8.40", "21", "S"))


@pytest.mark.parametrize(
    ("make_invoice", "kind", "grid"),
    [(_bis3, "purchase_invoice", "82"), (_sale, "sale_invoice", "03")],
)
def test_efff_line_subtotals_do_not_repeat_the_invoice_vat(make_invoice, kind, grid):
    res = parse_ubl_invoice(make_invoice(line_subtotals=_EFFF_LINES), own_company=_alpha())
    assert res.ok, res.review_reasons
    assert res.parsed["document_type"] == kind
    assert res.parsed["amount_incl_vat"] == "121.00"
    assert res.parsed["vat_lines"] == [
        {"vat_rate": "0.21", "base_amount": "100.00", "vat_amount": "21.00", "vat_grid_code": grid}
    ]


@pytest.mark.parametrize("root", ["Invoice", "CreditNote"])
def test_efff_discount_is_already_in_the_document_subtotal(root):
    detail = (("110.00", "23.10", "21", "S"), ("-10.00", "-2.10", "21", "S"))
    res = parse_ubl_invoice(_bis3(root=root, line_subtotals=detail))
    assert res.ok, res.review_reasons
    assert res.parsed["vat_lines"] == [
        {"vat_rate": "0.21", "base_amount": "100.00", "vat_amount": "21.00", "vat_grid_code": "82"}
    ]


def test_efff_line_subtotals_cannot_replace_a_missing_document_breakdown():
    res = parse_ubl_invoice(_bis3(subtotals=(), line_subtotals=_EFFF_LINES))
    assert res.status == "review"
    assert any("no usable VAT breakdown" in reason for reason in res.review_reasons)


def test_the_company_s_own_invoice_is_a_sale_on_the_grid_of_its_rate():
    res = parse_ubl_invoice(
        _sale(
            payable="174.00",
            subtotals=(("100.00", "21.00", "21", "S"), ("50.00", "3.00", "6", "S")),
        ),
        own_company=_alpha(),
    )
    assert res.ok, res.review_reasons
    parsed = res.parsed
    assert parsed["document_type"] == "sale_invoice"
    assert parsed["supplier_or_customer"] == "Beta SRL"  # the other party: the customer
    assert parsed["supplier_vat"] == f"BE{CUSTOMER_KBO}"
    assert parsed["supplier_country_code"] == "BE"
    assert [(x["vat_rate"], x["vat_grid_code"]) for x in parsed["vat_lines"]] == [
        ("0.21", "03"),
        ("0.06", "01"),
    ]
    assert not any("grid defaulted" in flag for flag in res.flags)
    validate_vat_lines(
        parsed["vat_lines"], document_type="sale_invoice", keep_zero_rate_sale_grid=True
    )


def test_the_company_s_own_credit_note_is_a_sales_credit_note():
    res = parse_ubl_invoice(_sale(root="CreditNote", doc_id="NC-3"), own_company=_alpha())
    assert res.ok, res.review_reasons
    assert res.parsed["document_type"] == "credit_note_sale_reversal"
    assert res.parsed["amount_incl_vat"] == "121.00"
    assert [x["vat_grid_code"] for x in res.parsed["vat_lines"]] == ["03"]


@pytest.mark.parametrize(
    ("category", "percent", "buyer", "grid"),
    [
        ("S", "12", BETA, "02"),
        (None, "21", BETA, "03"),  # no category named: the VAT charged at 21 % says it
        ("Z", "0", BETA, "00"),  # the statutory 0 % rate
        ("AE", "0", BETA, "45"),  # reverse charge within Belgium: the customer owes the VAT
        ("G", "0", US_CUSTOMER, "47"),  # export outside the EU
    ],
)
def test_a_sale_line_takes_the_grid_its_tax_category_names(category, percent, buyer, grid):
    vat = {"12": "12.00", "21": "21.00"}.get(percent, "0.00")
    payable = str(Decimal("100.00") + Decimal(vat))
    res = parse_ubl_invoice(
        _sale(buyer=buyer, payable=payable, subtotals=(("100.00", vat, percent, category),)),
        own_company=_alpha(),
    )
    assert res.ok, res.review_reasons
    assert [x["vat_grid_code"] for x in res.parsed["vat_lines"]] == [grid]
    checked = validate_vat_lines(
        res.parsed["vat_lines"], document_type="sale_invoice", keep_zero_rate_sale_grid=True
    )
    assert [x["vat_grid_code"] for x in checked] == [grid]  # the creation keeps it


@pytest.mark.parametrize(
    ("category", "percent", "vat", "buyer", "said"),
    [
        ("K", "0", "0.00", NL_CUSTOMER, "46"),  # goods (46) or a service (44): not in the file
        ("AE", "0", "0.00", NL_CUSTOMER, "44"),  # a customer abroad: 44, 46 or 47
        ("AE", "0", "0.00", US_CUSTOMER, "Belgian VAT number"),
        ("E", "0", "0.00", BETA, "category E"),  # an exemption, or the margin scheme
        ("O", "0", "0.00", US_CUSTOMER, "category O"),
        (None, "0", "0.00", BETA, "no tax category"),
        ("S", "20", "20.00", BETA, "20 %"),  # another state's rate: no grid of the return
        ("S", "0", "0.00", BETA, "0 %"),
        ("AE", "21", "21.00", BETA, "category AE"),  # reverse charge and VAT charged
        ("L", "7", "7.00", BETA, "category L"),
    ],
)
def test_a_sale_line_that_names_no_single_grid_stays_in_review(category, percent, vat, buyer, said):
    payable = str(Decimal("100.00") + Decimal(vat))
    res = parse_ubl_invoice(
        _sale(buyer=buyer, payable=payable, subtotals=(("100.00", vat, percent, category),)),
        own_company=_alpha(),
    )
    assert res.status == "review" and res.parsed is None
    assert "issued by the company itself" in res.review_reasons[0]
    assert "komptine doc record" in res.review_reasons[0]
    assert any(said in reason for reason in res.review_reasons[1:]), res.review_reasons


def test_a_sale_without_its_customer_stays_in_review():
    res = parse_ubl_invoice(_sale(buyer=None), own_company=_alpha())
    assert res.status == "review"
    assert any("customer" in reason for reason in res.review_reasons[1:])


def test_a_sale_to_the_company_itself_stays_in_review():
    res = parse_ubl_invoice(_sale(buyer=ALPHA), own_company=_alpha())
    assert res.status == "review"
    assert any("both" in reason for reason in res.review_reasons[1:])


def test_a_sale_under_another_state_s_vat_number_stays_in_review():
    """The company's registration abroad, known by its name: 21 % there is not grid 03."""
    res = parse_ubl_invoice(_sale(seller=("Alpha NV", NL_VAT, "NL")), own_company=_alpha())
    assert res.status == "review"
    assert any(NL_VAT in reason and "Belgian" in reason for reason in res.review_reasons[1:])


def test_a_supplier_s_invoice_is_a_purchase_whoever_the_company_is():
    for own in (None, _alpha()):
        res = parse_ubl_invoice(_bis3(), own_company=own)
        assert res.ok and res.parsed["document_type"] == "purchase_invoice"
        assert res.parsed["vat_lines"][0]["vat_grid_code"] == "82"


NL_SUPPLIER = ("Gamma BV", NL_VAT, "NL")
#: What a reverse-charged line states: its base, no VAT, 0 %.
_NO_VAT = ("500.00", "0.00", "0")


def _purchase(category: str, seller=SUPPLIER, **overrides) -> bytes:
    """A supplier's e-invoice of 500.00 without VAT, its one line of the tax category given."""
    fields = {"payable": "500.00", "subtotals": ((*_NO_VAT, category),), "seller": seller}
    return _bis3(**{**fields, **overrides})


def test_a_reverse_charged_purchase_from_a_belgian_supplier_sits_on_grid_87():
    """Category AE is the reverse charge within Belgium (SPF Finances note of 25 February
    2026): the company owes the VAT, so the line names grid 87 and the return declares
    the VAT due in 56. Its nature (81, 82, 83) comes from the booking, not from the batch."""
    res = parse_ubl_invoice(_purchase("AE"), default_purchase_grid="83")
    assert res.ok, res.review_reasons
    assert res.parsed["document_type"] == "purchase_invoice"
    assert res.parsed["vat_lines"] == [
        {"vat_rate": "0", "base_amount": "500.00", "vat_amount": "0.00", "vat_grid_code": "87"}
    ]
    validate_vat_lines(res.parsed["vat_lines"], document_type="purchase_invoice")
    assert any("grid 87" in f for f in res.flags)
    assert not any("defaulted" in f for f in res.flags)  # no line took the default grid


def test_a_reverse_charged_line_beside_a_taxed_one():
    """One invoice, two lines: the taxed one keeps the default grid, flagged as before."""
    res = parse_ubl_invoice(
        _purchase(
            "AE", payable="621.00", subtotals=(("100.00", "21.00", "21", "S"), (*_NO_VAT, "ae"))
        )
    )
    assert res.ok, res.review_reasons
    assert [(vl["vat_grid_code"], vl["vat_rate"]) for vl in res.parsed["vat_lines"]] == [
        ("82", "0.21"),
        ("87", "0"),
    ]
    assert any("defaulted to 82" in f for f in res.flags)


def test_a_credit_note_on_a_reverse_charged_purchase_keeps_grid_87():
    res = parse_ubl_invoice(_purchase("AE", root="CreditNote", doc_id="CN-7"))
    assert res.ok, res.review_reasons
    assert res.parsed["document_type"] == "credit_note_purchase_reversal"
    assert [vl["vat_grid_code"] for vl in res.parsed["vat_lines"]] == ["87"]


@pytest.mark.parametrize(
    ("category", "seller", "subtotal", "said"),
    [
        ("AE", NL_SUPPLIER, _NO_VAT, ("87", "88")),
        ("AE", ("Delta Inc", None, "US"), _NO_VAT, ("87", "88")),
        ("AE", ("EXEMPLE CONSEIL SRL", None, "BE"), _NO_VAT, ("87", "88")),
        ("K", NL_SUPPLIER, _NO_VAT, ("86", "88")),
        ("K", SUPPLIER, _NO_VAT, ("86", "88")),
        ("AE", SUPPLIER, ("500.00", "105.00", "21"), ("charges none",)),
        ("K", NL_SUPPLIER, ("500.00", "105.00", "21"), ("charges none",)),
    ],
    ids=[
        "AE-eu",
        "AE-non-eu",
        "AE-no-vat-number",
        "K-eu",
        "K-belgian",
        "AE-with-vat",
        "K-with-vat",
    ],
)
def test_a_reverse_charged_purchase_that_names_no_single_grid_stays_in_review(
    category, seller, subtotal, said
):
    """Whose VAT the company owes is known, on which grid is not: 88 for a service from
    another member state, 86 for goods acquired there, 87 for the rest. A grid guessed
    here would declare the base, and the VAT due, in the wrong box of the return."""
    payable = str(Decimal(subtotal[0]) + Decimal(subtotal[1]))
    res = parse_ubl_invoice(
        _purchase(category, seller=seller, payable=payable, subtotals=((*subtotal, category),))
    )
    assert res.status == "review" and res.parsed is None
    assert res.document_type == "purchase_invoice"
    reason = " ".join(res.review_reasons)
    assert f"category {category}" in reason
    assert all(word in reason for word in said), res.review_reasons
    assert "doc record" in reason


@pytest.mark.parametrize("category", ["E", "Z", "O", "G", None])
def test_a_purchase_without_vat_and_without_reverse_charge_keeps_the_default_grid(category):
    """Exempt, zero-rated, out of scope, or no category at all: the file states no
    reverse charge, so the line is declared by its nature alone, as before."""
    res = parse_ubl_invoice(_purchase(category))
    assert res.ok, res.review_reasons
    assert res.parsed["vat_lines"] == [
        {"vat_rate": "0", "base_amount": "500.00", "vat_amount": "0.00", "vat_grid_code": "82"}
    ]
    assert any("defaulted to 82" in f for f in res.flags)


def _documents(factory) -> list[tuple]:
    c = factory()
    try:
        rows = c.execute(
            "SELECT d.document_number, d.document_type, d.supplier_or_customer, d.supplier_vat,"
            " e.entity_type, d.duplicate_of,"
            " (SELECT group_concat(vat_grid_code) FROM document_vat_lines"
            "  WHERE document_id = d.id) AS grids"
            " FROM documents d JOIN entities e ON e.id = d.entity_id ORDER BY d.document_number"
        ).fetchall()
        return [tuple(r) for r in rows]
    finally:
        c.close()


def test_efff_batch_records_one_subtotal_per_document(batch_env):
    factory, store = batch_env
    _the_company(factory, vat=f"BE{OWN_KBO}")
    _register(factory, store, "a" * 32, _sale(line_subtotals=_EFFF_LINES), "sale.xml")
    purchase = _bis3(doc_id="INV-9", line_subtotals=_EFFF_LINES)
    _register(factory, store, "b" * 32, purchase, "purchase.xml")

    plan = import_ubl_batch(factory, dry_run=True)
    assert (plan.created, plan.sales, plan.review) == (2, 1, 0)
    assert _documents(factory) == []
    done = import_ubl_batch(factory, dry_run=False)
    assert (done.created, done.sales, done.review) == (2, 1, 0)
    assert [(row[1], row[-1]) for row in _documents(factory)] == [
        ("sale_invoice", "03"),
        ("purchase_invoice", "82"),
    ]


def test_the_batch_reads_the_company_s_own_e_invoices_as_sales(batch_env):
    """A Peppol sales invoice and its credit note, the company as their seller: sale
    documents on the sales grids, their customer as the entity, addressed to the company."""
    factory, store = batch_env
    _the_company(factory, vat=f"BE{OWN_KBO}")
    credit = _sale(
        root="CreditNote", doc_id="NC-3", payable="12.10", subtotals=(("10.00", "2.10", "21", "S"),)
    )
    _register(factory, store, "a" * 32, _sale(), "F2026-0042.xml")
    _register(factory, store, "b" * 32, credit, "NC-3.xml")
    _register(factory, store, "c" * 32, _bis3(doc_id="INV-9"), "purchase.xml")

    plan = import_ubl_batch(factory, dry_run=True)
    assert (plan.created, plan.sales, plan.credit_notes, plan.to_company) == (3, 2, 1, 3)
    assert _documents(factory) == []
    done = import_ubl_batch(factory, dry_run=False)
    assert (done.created, done.sales, done.credit_notes, done.review) == (3, 2, 1, 0)
    beta, supplier = normalize_vat_number(f"BE{CUSTOMER_KBO}"), normalize_vat_number(f"BE{KBO}")
    assert _documents(factory) == [
        ("F2026-0042", "sale_invoice", "Beta SRL", beta, "customer", None, "03"),
        ("INV-9", "purchase_invoice", "EXEMPLE CONSEIL SRL", supplier, "supplier", None, "82"),
        ("NC-3", "credit_note_sale_reversal", "Beta SRL", beta, "customer", None, "03"),
    ]
    assert _addressees(factory) == [True, True, True]
    assert import_ubl_batch(factory, dry_run=False).total == 0  # each file read once


def test_the_batch_creates_a_received_credit_note_beside_its_invoice(batch_env):
    """Same supplier, date and amount: a credit note is never its invoice's duplicate."""
    factory, store = batch_env
    _the_company(factory, vat=f"BE{OWN_KBO}")
    _register(factory, store, "a" * 32, _bis3(doc_id="INV-9"), "inv.xml")
    _register(factory, store, "b" * 32, _bis3(root="CreditNote", doc_id="CN-9"), "cn.xml")
    done = import_ubl_batch(factory, dry_run=False)
    assert (done.created, done.credit_notes, done.sales, done.to_company) == (2, 1, 0, 2)
    assert [row[:2] + row[5:] for row in _documents(factory)] == [
        ("CN-9", "credit_note_purchase_reversal", None, "82"),
        ("INV-9", "purchase_invoice", None, "82"),
    ]


def test_the_vat_return_places_what_the_batch_read(batch_env):
    """A sale, a reverse-charged sale and a credit note issued, through the return of a
    company whose VAT komptine files (SPF notice n° 98: a credit note issued goes to 49
    and 64, never off 01-03)."""
    from komptine.vat_filing import enable_vat_filing, prepare_return

    factory, store = batch_env
    _the_company(factory, vat=f"BE{OWN_KBO}")
    c = factory()
    c.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_regime', 'quarterly')")
    enable_vat_filing(c, start="2026-Q3", basis="test company", username="tester")
    c.commit()
    c.close()
    files = {
        "F2026-0042": _sale(payable="1210.00", subtotals=(("1000.00", "210.00", "21", "S"),)),
        "F2026-0043": _sale(payable="500.00", subtotals=(("500.00", "0.00", "0", "AE"),)),
        "NC-3": _sale(root="CreditNote"),
    }
    for n, (number, data) in enumerate(files.items()):
        _register(factory, store, f"{n}" * 32, data.replace(b"F2026-0042", number.encode()), number)
    assert import_ubl_batch(factory, dry_run=False).created == 3

    c = factory()
    try:
        result = prepare_return(c, 2026, 3)
    finally:
        c.close()
    assert not result.blockers, result.blockers
    assert {grid: str(value) for grid, value in result.grids.items() if value} == {
        "03": "1000.00",
        "45": "500.00",
        "54": "210.00",
        "49": "100.00",
        "64": "21.00",
        "71": "189.00",
    }


def test_the_vat_return_declares_the_vat_due_on_a_reverse_charged_purchase(batch_env):
    """Work billed without VAT by a Belgian supplier (category AE), 500.00, booked as a
    service: the base in 82 and 87, the VAT the company owes in 56 (21 %: 105.00) and the
    same amount deducted in 59 (SPF notice n° 149 and 162). A K line stays for a human."""
    from komptine.accounts import add_account
    from komptine.matching import add_rule
    from komptine.vat_filing import enable_vat_filing, prepare_return

    factory, store = batch_env
    _the_company(factory, vat=f"BE{OWN_KBO}")
    c = factory()
    c.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_regime', 'quarterly')")
    enable_vat_filing(c, start="2026-Q3", basis="test company", username="tester")
    add_account(c, "6100", "Services et biens divers", "expense")
    c.commit()
    c.close()
    _register(factory, store, "a" * 32, _purchase("AE", doc_id="INV-AE"), "ae.xml")
    _register(factory, store, "b" * 32, _purchase("K", NL_SUPPLIER, doc_id="INV-K"), "k.xml")

    plan = import_ubl_batch(factory, dry_run=True)
    assert (plan.created, plan.review, plan.sales) == (1, 1, 0)
    done = import_ubl_batch(factory, dry_run=False)
    assert (done.created, done.review, done.to_company) == (1, 1, 1)
    [waiting] = [o for o in done.outcomes if o.status == "review"]
    assert waiting.document_number == "INV-K" and "category K" in " ".join(waiting.review_reasons)
    assert [row[:2] + row[6:] for row in _documents(factory)] == [
        ("INV-AE", "purchase_invoice", "87")
    ]

    c = factory()
    try:
        supplier = c.execute("SELECT entity_id FROM documents").fetchone()["entity_id"]
        add_rule(c, entity_id=supplier, account_code="6100")
        c.commit()
        result = prepare_return(c, 2026, 3)
    finally:
        c.close()
    assert not result.blockers, result.blockers
    assert {grid: str(value) for grid, value in result.grids.items() if value} == {
        "82": "500.00",
        "87": "500.00",
        "56": "105.00",
        "59": "105.00",
    }
    assert [w.code for w in result.warnings] == ["reverse_charge_rate"]


def test_corrected_sale_invoice_same_day_as_credit_note_is_counted_in_vat_return(batch_env):
    """Issue #28: invoice 2026-001, credit note CN-2026-001 and corrected invoice 2026-002
    issued on the same day for the same customer and amount must all count in the VAT return."""
    from komptine.vat_filing import enable_vat_filing, prepare_return

    factory, store = batch_env
    _the_company(factory, vat=f"BE{OWN_KBO}")
    c = factory()
    c.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_regime', 'quarterly')")
    enable_vat_filing(c, start="2026-Q3", basis="test company", username="tester")
    c.commit()
    c.close()

    subtotals = (("1000.00", "210.00", "21", "S"),)
    files = (
        (
            "a" * 32,
            "2026-001.xml",
            _sale(doc_id="2026-001", payable="1210.00", subtotals=subtotals),
        ),
        (
            "b" * 32,
            "CN-2026-001.xml",
            _sale(root="CreditNote", doc_id="CN-2026-001", payable="1210.00", subtotals=subtotals),
        ),
        (
            "c" * 32,
            "2026-002.xml",
            _sale(doc_id="2026-002", payable="1210.00", subtotals=subtotals),
        ),
    )
    for file_id, filename, payload in files:
        _register(factory, store, file_id, payload, filename)

    done = import_ubl_batch(factory, dry_run=False)
    assert (done.created, done.duplicates, done.sales, done.credit_notes) == (3, 0, 3, 1)
    assert [row[5] for row in _documents(factory)] == [None, None, None]

    c = factory()
    try:
        result = prepare_return(c, 2026, 3)
    finally:
        c.close()
    assert not result.blockers, result.blockers
    assert not any(w.code == "duplicate" for w in result.warnings)
    assert {grid: str(value) for grid, value in result.grids.items() if value} == {
        "03": "2000.00",
        "54": "420.00",
        "49": "1000.00",
        "64": "210.00",
        "71": "210.00",
    }
