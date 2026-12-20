"""Tests for the CBSO (dimensional) annual-accounts import and the opening draft."""

from __future__ import annotations

import csv
import io
import json
import re
from decimal import Decimal
from pathlib import Path

import pytest
from click.testing import CliRunner

from komptine import bnb
from komptine.accounts import add_account, seed_accounts
from komptine.bnb_import import (
    COMPARATIVE_SECTIONS,
    import_prior_xbrl,
    missing_accounts,
    opening_draft,
    parse_cbso_xbrl,
)
from komptine.exceptions import ValidationError
from komptine.opening import load_opening_balances
from tests.synthetic import fake_vat

#: Synthetic enterprise number (valid modulo 97), never a real company.
ENTERPRISE = "0123456749"

PCMN_CSV = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"

ASSETS = {
    "21": "1000.00",
    "22": "50000.00",
    "23": "5000.00",
    "24": "7000.00",
    "22/27": "62000.00",
    "28": "500.00",
    "21/28": "63500.00",
    "30/36": "2000.00",
    "3": "2000.00",
    "40": "10000.00",
    "41": "3000.00",
    "40/41": "13000.00",
    "54/58": "20000.00",
    "490/1": "500.00",
    "29/58": "35500.00",
    "20/58": "99000.00",
}

DEBTS = {
    "172/3": "15000.00",
    "170/4": "15000.00",
    "17": "15000.00",
    "42": "1000.00",
    "440/4": "4000.00",
    "44": "4000.00",
    "450/3": "2500.00",
    "454/9": "500.00",
    "45": "3000.00",
    "47/48": "2000.00",
    "42/48": "10000.00",
    "492/3": "500.00",
    "17/49": "25500.00",
    "10/49": "99000.00",
}

EQUITY = {
    "kap": {
        "100": "55000.00",
        "10": "55000.00",
        "10/11": "55000.00",
        "130": "5500.00",
        "130/1": "5500.00",
        "133": "10000.00",
        "13": "15500.00",
        "14": "3000.00",
        "10/15": "73500.00",
    },
    "app": {
        "110": "18000.00",
        "111": "2000.00",
        "10/11": "20000.00",
        "1311": "1000.00",
        "130/1": "1000.00",
        "133": "49500.00",
        "13": "50500.00",
        "14": "3000.00",
        "10/15": "73500.00",
    },
}

PNL = {
    "9900": "40000.00",
    "62": "20000.00",
    "630": "5000.00",
    "640/8": "1000.00",
    "9901": "14000.00",
    "75": "200.00",
    "75/76B": "200.00",
    "65": "700.00",
    "65/66B": "700.00",
    "9903": "13500.00",
    "67/77": "3000.00",
    "9904": "10500.00",
    "9905": "10500.00",
}

APPROPRIATION = {
    "9906": "13500.00",
    "14P": "3000.00",
    "691/2": "500.00",
    "6921": "500.00",
    "694/7": "10000.00",
    "694": "10000.00",
}

LEGAL_FORMS = {("kap", "fr"): "SA", ("kap", "nl"): "NV", ("app", "fr"): "SRL", ("app", "nl"): "BV"}
#: The lgf member each model's legal form is read back as (what komptine records).
LEGAL_FORM_CODES = {"kap": "m014", "app": "m610"}


def _identification(legal_form: str, language: str) -> dict:
    return {
        "name": "Exemple",
        "legal_form": LEGAL_FORMS[(legal_form, language)],
        "street": "Rue de l'Exemple",
        "street_number": "12",
        "postal_code": "1000",
        "city": "Bruxelles",
        "country": "BE",
        "court": "Bruxelles, francophone",
        "approval_date": "2026-06-15",
        "deposit_date": "2020-03-02",
    }


DIRECTOR = {
    "first_name": "Marie",
    "last_name": "Exemple",
    "function": "zaakvoerder",
    "street": "Rue Haute",
    "street_number": "3",
    "postal_code": "1000",
    "city": "Bruxelles",
    "country": "BE",
}

VALUATION = (
    "Les immobilisations sont portées à l'actif à leur valeur d'acquisition.\n"
    "Amortissement linéaire."
)
OTHER_INFO = "Néant."


def _filing_data(legal_form: str, language: str = "fr", *, social: bool = False) -> dict:
    sections = {
        "3.1": dict(ASSETS),
        "3.1_prior": {"20/58": "80000.00", "54/58": "30000.00"},
        "3.2": {**EQUITY[legal_form], **DEBTS},
        "3.2_prior": {"10/49": "80000.00", "14": "-1500.00"},
        "4": dict(PNL),
        "4_prior": {"9904": "-2500.00", "9905": "-2500.00"},
        "5": dict(APPROPRIATION),
        "6.1.1": {},
        "6.1.2": {"8169": "5000.00", "8199": "70000.00", "8279": "2000.00", "8329": "8000.00"},
        "6.1.2_prior": {"8199P": "65000.00", "8329P": "6000.00"},
        "6.1.3": {"8395": "500.00", "8455": "100.00"},
        "6.1.3_prior": {"8395P": "500.00", "8455P": "90.00"},
        "capital": {},
        "debts": {},
        "results": {},
        "results_prior": {},
        "obs": {},
        "obs_texts": {},
        "related": {},
        "csa": {},
        "csa_prior": {},
        "valuation": {"text": VALUATION},
        "other_info": {"text": OTHER_INFO},
    }
    if social:
        sections["social"] = {"1003": "1.5", "1023": "45000.00", "1003_prior": "1", "105_ft": "1"}
    return {
        "entity": {"enterprise_number": ENTERPRISE, "name": "Exemple"},
        "financial_year": {"from": "2025-01-01", "to": "2025-12-31"},
        "prior_year": {"from": "2024-01-01", "to": "2024-12-31"},
        "identification": _identification(legal_form, language),
        "directors": [dict(DIRECTOR)],
        "sections": sections,
        "warnings": [],
    }


def _write_komptine_filing(
    tmp_path: Path, schema: str, legal_form: str, language: str = "fr", **kwargs
) -> Path:
    out = tmp_path / f"filing-{schema}-{legal_form}-{language}.xbrl"
    bnb.write_xbrl(
        _filing_data(legal_form, language, **kwargs),
        out,
        language=language,
        schema=schema,
        legal_form=legal_form,
        allow_incomplete=True,
    )
    return out


def _decimals(values: dict[str, str]) -> dict[str, Decimal]:
    return {rubric: Decimal(value) for rubric, value in values.items()}


# ---------------------------------------------------------------------------
# Reading komptine's own XBRL back: the emission tables, inverted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("schema", "legal_form", "language"),
    [
        ("micro", "kap", "fr"),
        ("micro", "app", "fr"),
        ("abridged", "kap", "nl"),
        ("abridged", "app", "nl"),
    ],
)
def test_round_trip_through_komptines_writer(tmp_path, schema, legal_form, language):
    path = _write_komptine_filing(tmp_path, schema, legal_form, language)
    filed = parse_cbso_xbrl(path)

    assert filed.unmatched == []
    assert (filed.schema, filed.legal_form, filed.language) == (schema, legal_form, language)
    assert filed.enterprise_number == ENTERPRISE
    assert (filed.period_start, filed.period_end) == ("2025-01-01", "2025-12-31")
    assert (filed.prior_period_start, filed.prior_period_end) == ("2024-01-01", "2024-12-31")
    assert filed.year == 2025

    assert filed.column("assets") == _decimals(ASSETS)
    assert filed.column("passiva") == _decimals({**EQUITY[legal_form], **DEBTS})
    assert filed.column("pnl") == _decimals(PNL)
    assert filed.column("approp") == _decimals(APPROPRIATION)
    assert filed.column("assets", "N-1") == _decimals({"20/58": "80000.00", "54/58": "30000.00"})
    assert filed.column("passiva", "N-1") == _decimals({"10/49": "80000.00", "14": "-1500.00"})
    assert filed.column("pnl", "N-1") == _decimals({"9904": "-2500.00", "9905": "-2500.00"})

    # The fixed-asset notes' ``…P`` rubrics are last year's closing, a rubric of their
    # own — even where they share every dimension with the closing rubric (8455P).
    assert filed.column("6.1.2") == _decimals(
        {
            "8169": "5000.00",
            "8199": "70000.00",
            "8279": "2000.00",
            "8329": "8000.00",
            "8199P": "65000.00",
            "8329P": "6000.00",
        }
    )
    assert filed.column("6.1.3") == _decimals(
        {"8395": "500.00", "8455": "100.00", "8395P": "500.00", "8455P": "90.00"}
    )
    assert filed.column("6.1.3", "N-1") == {}

    assert filed.identification == {
        **_identification(legal_form, language),
        "legal_form": LEGAL_FORM_CODES[legal_form],
    }
    assert filed.directors == [{**DIRECTOR, "address_type": "m001"}]
    assert filed.texts == {"valuation": VALUATION, "other_info": OTHER_INFO}


def test_reads_the_social_balance(tmp_path):
    path = _write_komptine_filing(tmp_path, "micro", "app", social=True)
    filed = parse_cbso_xbrl(path)
    assert filed.unmatched == []
    assert filed.column("social") == _decimals(
        {"1003": "1.5", "1023": "45000.00", "1003_prior": "1", "105_ft": "1"}
    )


def test_parse_filed_xbrl_dispatches_the_cbso_format(tmp_path):
    path = _write_komptine_filing(tmp_path, "micro", "app")
    result = bnb.parse_filed_xbrl(path)
    assert result["source_year"] == 2025
    assert result["assets"]["20/58"] == "99000.00"
    assert result["passiva"]["110"] == "18000.00"
    assert result["pnl"]["9904"] == "10500.00"
    assert result["approp"]["694/7"] == "10000.00"
    assert set(result) == {
        "source_year",
        "format",
        "enterprise_number",
        "schema",
        "legal_form",
        *COMPARATIVE_SECTIONS,
    }


def test_refuses_a_model_komptine_does_not_read(tmp_path):
    path = _write_komptine_filing(tmp_path, "micro", "app")
    text = path.read_text(encoding="utf-8").replace("/mod/m87/m87-a.xsd", "/mod/m02/m02-a.xsd")
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValidationError, match="m02"):
        parse_cbso_xbrl(path)


# ---------------------------------------------------------------------------
# A third-party instance: other prefixes, enumerations, mandate dates
# ---------------------------------------------------------------------------

#: Prefixes another producer might bind the NBB domains to.
_PRODUCER_PREFIXES = {
    "bas": "b",
    "part": "pa",
    "prd": "pe",
    "ntr": "nt",
    "sts": "st",
    "rst": "rs",
    "typ": "ty",
    "ctc": "ct",
    "psn": "ps",
    "qlt": "ql",
    "evt": "ev",
    "mmt": "mo",
    "dcl": "dc",
}


class _Instance:
    """A minimal XBRL instance writer with a producer's own prefixes."""

    def __init__(self) -> None:
        self.contexts: list[str] = []
        self.facts: list[str] = []

    def fact(
        self,
        concept: str,
        value: str,
        dims: dict[str, str],
        *,
        typed: dict[str, str] | None = None,
        unit: str | None = None,
        element_ns: str = "m",
    ) -> None:
        ctx = f"c{len(self.contexts) + 1}"
        members = "".join(
            f'<xbrldi:explicitMember dimension="d:{dim}">'
            f"{_PRODUCER_PREFIXES[dim]}:{member}</xbrldi:explicitMember>"
            for dim, member in dims.items()
        )
        members += "".join(
            f'<xbrldi:typedMember dimension="d:{dim}"><o:str>{text}</o:str></xbrldi:typedMember>'
            for dim, text in (typed or {}).items()
        )
        self.contexts.append(
            f'<xbrli:context id="{ctx}"><xbrli:entity>'
            f'<xbrli:identifier scheme="http://www.fgov.be">{ENTERPRISE}</xbrli:identifier>'
            "</xbrli:entity><xbrli:period><xbrli:instant>2025-12-31</xbrli:instant>"
            f"</xbrli:period><xbrli:scenario>{members}</xbrli:scenario></xbrli:context>"
        )
        unit_attr = f' unitRef="{unit}" decimals="2"' if unit else ""
        tag = f"{element_ns}:{concept}"
        self.facts.append(f'<{tag} contextRef="{ctx}"{unit_attr}>{value}</{tag}>')

    def amount(self, value: str, part: str, dims: dict[str, str], prd: str = "m1") -> None:
        concept = "am2" if value.startswith("-") else "am1"
        self.fact(concept, value, {"part": part, "prd": prd, **dims}, unit="EUR")

    def write(self, path: Path) -> Path:
        ns = "".join(
            f' xmlns:{prefix}="{bnb._DIM_NAMESPACES[domain]}"'
            for domain, prefix in _PRODUCER_PREFIXES.items()
        )
        path.write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<xbrli:xbrl xml:lang="fr" xmlns:xbrli="http://www.xbrl.org/2003/instance"'
            ' xmlns:link="http://www.xbrl.org/2003/linkbase"'
            ' xmlns:xlink="http://www.w3.org/1999/xlink"'
            ' xmlns:xbrldi="http://xbrl.org/2006/xbrldi"'
            ' xmlns:iso4217="http://www.xbrl.org/2003/iso4217"'
            f' xmlns:d="{bnb._DIM_NAMESPACES["dim"]}"'
            f' xmlns:m="{bnb._DIM_NAMESPACES["met"]}"'
            f' xmlns:o="{bnb._DIM_NAMESPACES["open"]}"'
            ' xmlns:e="http://www.nbb.be/be/fr/cbso/dict/enum"'
            f"{ns}>"
            '<link:schemaRef xlink:type="simple"'
            ' xlink:href="http://www.nbb.be/be/fr/cbso/fws/26.0/mod/m87/m87-a.xsd"/>'
            + "".join(self.contexts)
            + '<xbrli:unit id="EUR"><xbrli:measure>iso4217:EUR</xbrli:measure></xbrli:unit>'
            + "".join(self.facts)
            + "</xbrli:xbrl>",
            encoding="utf-8",
        )
        return path


def _third_party_filing(tmp_path: Path) -> Path:
    """A micro SRL filing as an accountant's software writes it (synthetic figures).

    Assets: vehicles 10,000, customers 2,000, bank 8,000. Liabilities: available
    contribution 2,500, reserves 7,000, a carried-forward loss of 1,500 and a
    director's current account of 12,000.
    """
    x = _Instance()
    ident = {"part": "m2"}
    x.fact("str2", ENTERPRISE, {**ident, "bas": "m26", "psn": "m1", "qlt": "m1"})
    x.fact("str2", "EXEMPLE", {**ident, "bas": "m29", "psn": "m1"})
    x.fact("list2", "lgf:m610", {**ident, "bas": "m30", "psn": "m1"}, element_ns="e")
    x.fact("str2", "Rue de l'Exemple", {**ident, "bas": "m31", "ctc": "m1", "psn": "m1"})
    x.fact("str2", "12", {**ident, "bas": "m31", "ctc": "m2", "psn": "m1"})
    x.fact("list1", "pcd:m1000", {**ident, "bas": "m31", "ctc": "m4", "psn": "m1"}, element_ns="e")
    x.fact("str2", "Bruxelles", {**ident, "bas": "m31", "ctc": "m5", "psn": "m1"})
    x.fact("list1", "cty:mBE", {**ident, "bas": "m31", "ctc": "m6", "psn": "m1"}, element_ns="e")
    x.fact("list1", "cct:m31", {**ident, "bas": "m32"}, element_ns="e")
    x.fact("dte1", "2026-06-15", {**ident, "bas": "m27", "evt": "m1"})
    x.fact("dte1", "2020-03-02", {**ident, "bas": "m27", "evt": "m2"})
    x.fact("dte1", "2025-01-01", {**ident, "bas": "m27", "mmt": "m1", "prd": "m1"})
    x.fact("dte1", "2025-12-31", {**ident, "bas": "m27", "mmt": "m2", "prd": "m1"})
    x.fact("bln1", "true", {**ident, "bas": "m28", "dcl": "m1"})
    x.fact("bln1", "false", {**ident, "bas": "m28", "dcl": "m28", "psn": "m16"})

    person = {"afnp": "Marie", "annp": "Exemple"}
    director = {"part": "m2", "psn": "m12"}
    x.fact("str2", "Administrateur", {**director, "bas": "m28", "dcl": "m27"}, typed=person)
    x.fact("str2", "Rue Haute", {**director, "bas": "m31", "ctc": "m1"}, typed=person)
    x.fact("str2", "3", {**director, "bas": "m31", "ctc": "m2"}, typed=person)
    x.fact(
        "list1", "pcd:m1000", {**director, "bas": "m31", "ctc": "m4"}, typed=person, element_ns="e"
    )
    x.fact(
        "list1", "cty:mBE", {**director, "bas": "m31", "ctc": "m6"}, typed=person, element_ns="e"
    )
    x.fact(
        "list1", "atc:m001", {**director, "bas": "m31", "dcl": "m7"}, typed=person, element_ns="e"
    )
    x.fact(
        "list1", "fct:m13", {**director, "bas": "m115", "dcl": "m6"}, typed=person, element_ns="e"
    )
    x.fact("dte1", "2020-03-02", {**director, "bas": "m115", "mmt": "m1"}, typed=person)

    x.amount("10000.00", "m1", {"bas": "m5", "ntr": "m2"})  # 24
    x.amount("10000.00", "m1", {"bas": "m2", "ntr": "m2"})  # 22/27
    x.amount("10000.00", "m1", {"bas": "m2"})  # 21/28
    x.amount("2000.00", "m1", {"bas": "m9", "rst": "m2", "typ": "m3"})  # 40
    x.amount("2000.00", "m1", {"bas": "m9", "rst": "m2"})  # 40/41
    x.amount("8000.00", "m1", {"bas": "m23"})  # 54/58
    x.amount("10000.00", "m1", {"bas": "m12"})  # 29/58
    x.amount("20000.00", "m1", {"bas": "m25"})  # 20/58
    x.amount("15000.00", "m1", {"bas": "m25"}, prd="m2")  # 20/58, N-1
    x.amount("2500.00", "m3", {"bas": "m38", "ntr": "m4", "sts": "m7"})  # 110
    x.amount("2500.00", "m3", {"bas": "m38", "ntr": "m4"})  # 10/11
    x.amount("7000.00", "m3", {"bas": "m43", "ntr": "m4", "sts": "m7"})  # 133
    x.amount("7000.00", "m3", {"bas": "m43", "ntr": "m4"})  # 13
    x.amount("-1500.00", "m3", {"bas": "m44", "ntr": "m4", "sts": "m8"})  # 14
    x.amount("8000.00", "m3", {"bas": "m37", "ntr": "m4"})  # 10/15
    x.amount("12000.00", "m3", {"bas": "m50", "rst": "m2", "typ": "m1"})  # 47/48
    x.amount("12000.00", "m3", {"bas": "m50", "rst": "m2"})  # 42/48
    x.amount("12000.00", "m3", {"bas": "m50"})  # 17/49
    x.amount("20000.00", "m3", {"bas": "m25"})  # 10/49
    x.amount("-1500.00", "m4", {"bas": "m59"})  # 9904
    x.amount("4.00", "m4", {"bas": "m999"})  # a fact komptine has no rubric for
    x.fact("str1", "Valeur d'acquisition.", {"part": "m6", "bas": "m107"})
    return x.write(tmp_path / "third-party.xbrl")


def test_reads_a_third_party_instance(tmp_path):
    filed = parse_cbso_xbrl(_third_party_filing(tmp_path))

    assert (filed.schema, filed.legal_form, filed.enterprise_number) == (
        "micro",
        "app",
        ENTERPRISE,
    )
    assert filed.identification == {
        "name": "EXEMPLE",
        "legal_form": "m610",
        "street": "Rue de l'Exemple",
        "street_number": "12",
        "postal_code": "1000",
        "city": "Bruxelles",
        "country": "BE",
        "court": "Bruxelles, francophone",
        "approval_date": "2026-06-15",
        "deposit_date": "2020-03-02",
    }
    assert filed.directors == [
        {
            "first_name": "Marie",
            "last_name": "Exemple",
            "function": "bestuurder",
            "street": "Rue Haute",
            "street_number": "3",
            "postal_code": "1000",
            "country": "BE",
            "address_type": "m001",
            "function_code": "m13",
            "start": "2020-03-02",
        }
    ]
    assert filed.column("assets")["20/58"] == Decimal("20000.00")
    assert filed.column("assets", "N-1") == {"20/58": Decimal("15000.00")}
    assert filed.column("passiva")["14"] == Decimal("-1500.00")
    assert filed.column("pnl") == {"9904": Decimal("-1500.00")}
    assert filed.texts == {"valuation": "Valeur d'acquisition."}
    # The check-boxes are known and skipped; the unknown amount is reported.
    assert len(filed.unmatched) == 1
    assert "bas:m999" in filed.unmatched[0]


# ---------------------------------------------------------------------------
# Recording the filing
# ---------------------------------------------------------------------------


def _company(conn, *, legal_form: str = "app", vat: str = f"BE{ENTERPRISE}") -> None:
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_number', ?)", (vat,)
    )
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('legal_form', ?)", (legal_form,)
    )


def test_import_records_comparatives_and_identity(db_conn, tmp_path):
    _company(db_conn)
    result = import_prior_xbrl(db_conn, _third_party_filing(tmp_path), username="tester")
    db_conn.commit()

    assert result.comparatives_year == 2026
    assert result.existing == []
    assert result.sections == [
        "2026/prior_override",
        "2025/identification",
        "2025/2.1",
        "2025/valuation",
        "2026/valuation",
    ]
    override = bnb.load_filing_data(db_conn, 2026, "prior_override")
    assert override["source_year"] == 2025
    assert override["source_file"] == "third-party.xbrl"
    assert override["assets"]["20/58"] == "20000.00"
    assert override["passiva"]["14"] == "-1500.00"
    assert override["pnl"] == {"9904": "-1500.00"}
    assert override["recorded"] == result.sections
    assert (override["enterprise_number"], override["schema"]) == (ENTERPRISE, "micro")

    # The name is the company's setting: recorded there (it was empty), never in the
    # yearly identification.
    assert result.notes == ["the company's settings take the filing's name: EXEMPLE"]
    assert bnb.load_filing_data(db_conn, 2025, "identification")["legal_form"] == "m610"
    assert "name" not in bnb.load_filing_data(db_conn, 2025, "identification")
    assert db_conn.execute("SELECT value FROM company_info WHERE key = 'name'").fetchone()[0] == (
        "EXEMPLE"
    )

    # 2026 inherits the filed identity and directors; the approval date is annual.
    carried = bnb.load_identification(db_conn, 2026)
    assert carried["court"] == "Bruxelles, francophone"
    assert "approval_date" not in carried
    assert bnb.load_directors(db_conn, 2026)["directors"][0]["last_name"] == "Exemple"
    assert bnb.load_filing_data(db_conn, 2026, "valuation") == {"text": "Valeur d'acquisition."}

    rows = db_conn.execute(
        "SELECT username, action, entity_type, entity_id, changes FROM audit_log"
        " WHERE entity_type = 'bnb_filing_data' ORDER BY id"
    ).fetchall()
    assert [(r["username"], r["action"]) for r in rows] == [("tester", "create")] * 5
    assert [r["entity_id"] for r in rows] == result.sections
    assert json.loads(rows[0]["changes"])["source"]["new"] == "third-party.xbrl"
    name_row = db_conn.execute(
        "SELECT username, action FROM audit_log WHERE entity_type = 'company_info'"
        " AND entity_id = 'name'"
    ).fetchone()
    assert tuple(name_row) == ("tester", "create")


def test_import_refuses_twice_unless_replace(db_conn, tmp_path):
    _company(db_conn)
    path = _third_party_filing(tmp_path)
    import_prior_xbrl(db_conn, path, username="tester")
    bnb.save_filing_data(db_conn, 2026, "valuation", {"text": "Règles revues en 2026."})

    with pytest.raises(ValidationError, match="already recorded: 2026/prior_override"):
        import_prior_xbrl(db_conn, path, username="tester")

    result = import_prior_xbrl(db_conn, path, username="tester", replace=True)
    assert "2026/valuation" not in result.sections
    assert bnb.load_filing_data(db_conn, 2026, "valuation") == {"text": "Règles revues en 2026."}
    actions = [
        r["action"]
        for r in db_conn.execute("SELECT action FROM audit_log ORDER BY id DESC LIMIT 4")
    ]
    assert actions == ["update"] * 4


def test_dry_run_writes_nothing(db_conn, tmp_path):
    _company(db_conn)
    result = import_prior_xbrl(
        db_conn, _third_party_filing(tmp_path), username="tester", dry_run=True
    )
    assert "2026/prior_override" in result.sections
    assert db_conn.execute("SELECT COUNT(*) FROM bnb_filing_data").fetchone()[0] == 0
    assert db_conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("company", "message"),
    [
        ({"vat": "BE0987654321"}, "belongs to enterprise 0123456749"),
        ({"legal_form": "kap"}, "is a 'app' model"),
        ({"vat": ""}, "no enterprise or VAT number"),
    ],
)
def test_import_refuses_another_company(db_conn, tmp_path, company, message):
    _company(db_conn, **company)
    with pytest.raises(ValidationError, match=message):
        import_prior_xbrl(db_conn, _third_party_filing(tmp_path), username="tester")


@pytest.mark.parametrize("filed_year", [2025, 2026])
def test_import_refuses_a_year_filed_in_komptine(db_conn, tmp_path, filed_year):
    _company(db_conn)
    db_conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at) VALUES (?, '2027-07-01T10:00:00')",
        (filed_year,),
    )
    with pytest.raises(ValidationError, match=f"{filed_year} is BNB-filed"):
        import_prior_xbrl(db_conn, _third_party_filing(tmp_path), username="tester")


def test_import_requires_a_username(db_conn, tmp_path):
    _company(db_conn)
    with pytest.raises(ValidationError, match="username"):
        import_prior_xbrl(db_conn, _third_party_filing(tmp_path), username=" ")


# ---------------------------------------------------------------------------
# Opening draft
# ---------------------------------------------------------------------------


def _lines(draft) -> dict[str, tuple[str, str]]:
    return {line.account_code: (f"{line.debit:.2f}", f"{line.credit:.2f}") for line in draft.lines}


def test_draft_from_a_third_party_filing(tmp_path):
    draft = opening_draft(parse_cbso_xbrl(_third_party_filing(tmp_path)))

    assert draft.opening_date == "2026-01-01"
    assert draft.total_debit == draft.total_credit == Decimal("21500.00")
    lines = _lines(draft)
    assert lines.pop("240") == ("10000.00", "0.00")
    assert lines.pop("400") == ("2000.00", "0.00")
    assert lines.pop("550") == ("8000.00", "0.00")
    assert lines.pop("133") == ("0.00", "7000.00")
    assert lines.pop("141") == ("1500.00", "0.00")  # the loss carried forward
    assert lines.pop("489") == ("0.00", "12000.00")
    # Rubric 110: 1109 under the PCMN-coded apport tables, 100 under the legacy ones.
    ((apport, amounts),) = lines.items()
    assert apport in ("1109", "100")
    assert amounts == ("0.00", "2500.00")
    assert any(text.startswith("489 (47/48, 12000.00)") for text in draft.assumptions)


@pytest.mark.parametrize("legal_form", ["kap", "app"])
def test_draft_loads_into_the_books_and_reproduces_the_filing(db_conn, tmp_path, legal_form):
    filed = parse_cbso_xbrl(_write_komptine_filing(tmp_path, "abridged", legal_form))
    draft = opening_draft(filed)
    assert draft.total_debit == draft.total_credit == Decimal("99000.00")

    seed_accounts(db_conn, PCMN_CSV)
    for line, parent in missing_accounts(db_conn, draft):
        add_account(db_conn, line.account_code, line.label, line.account_type, parent)
    assert missing_accounts(db_conn, draft) == []
    csv_path = tmp_path / "opening.csv"
    csv_path.write_text(draft.to_csv(), encoding="utf-8")
    load_opening_balances(db_conn, csv_path, draft.opening_date)
    db_conn.commit()

    books = bnb.compute_annual_accounts(db_conn, 2026, schema="abridged", legal_form=legal_form)
    for side, section in (("assets", "3.1"), ("passiva", "3.2")):
        for rubric, value in filed.column(side).items():
            assert Decimal(books["sections"][section][rubric]) == value, (side, rubric)


def test_draft_books_uncalled_capital_as_a_debit(tmp_path):
    data = _filing_data("kap")
    data["sections"]["3.2"].update({"100": "61500.00", "101": "6500.00"})
    out = tmp_path / "uncalled.xbrl"
    bnb.write_xbrl(data, out, schema="micro", legal_form="kap", allow_incomplete=True)
    lines = _lines(opening_draft(parse_cbso_xbrl(out)))
    assert lines["100"] == ("0.00", "61500.00")
    assert lines["101"] == ("6500.00", "0.00")


def test_draft_books_a_lump_sum_on_one_account_and_says_so(tmp_path):
    data = _filing_data("app")
    for rubric in ("22", "23", "24"):
        del data["sections"]["3.1"][rubric]
    out = tmp_path / "lump.xbrl"
    bnb.write_xbrl(data, out, schema="micro", legal_form="app", allow_incomplete=True)
    draft = opening_draft(parse_cbso_xbrl(out))
    assert _lines(draft)["260"] == ("62000.00", "0.00")
    assert any("not split in the filing" in text for text in draft.assumptions)


def test_draft_refuses_a_filing_whose_details_exceed_their_total(tmp_path):
    data = _filing_data("app")
    data["sections"]["3.1"]["40/41"] = "12000.00"  # 40 + 41 = 13,000
    out = tmp_path / "inconsistent.xbrl"
    bnb.write_xbrl(data, out, schema="micro", legal_form="app", allow_incomplete=True)
    with pytest.raises(ValidationError, match="40/41"):
        opening_draft(parse_cbso_xbrl(out))


def test_draft_csv_and_assumptions(tmp_path):
    draft = opening_draft(parse_cbso_xbrl(_third_party_filing(tmp_path)))
    rows = list(csv.DictReader(draft.to_csv().splitlines()))
    assert list(rows[0]) == ["account_code", "debit", "credit", "label", "rubric", "note"]
    assert {row["account_code"] for row in rows} == {line.account_code for line in draft.lines}
    markdown = draft.to_markdown()
    assert "Opening balance draft — 2026-01-01" in markdown
    assert "## Assumptions to confirm" in markdown


def test_draft_books_the_current_portion_of_long_term_debts_on_a_bank_loan(tmp_path):
    draft = opening_draft(parse_cbso_xbrl(_write_komptine_filing(tmp_path, "abridged", "app")))
    lines = _lines(draft)
    assert lines["423"] == ("0.00", "1000.00")
    assert "420" not in lines  # subordinated loans in the PCMN
    assert any(text.startswith("423 (42, 1000.00)") for text in draft.assumptions)


def test_missing_accounts_names_the_nearest_parent(db_conn, tmp_path):
    """On a chart the test writes: the seeded chart grows from one change to the next."""
    draft = opening_draft(parse_cbso_xbrl(_write_komptine_filing(tmp_path, "abridged", "app")))
    for code, label, account_type in (
        ("13", "Réserves", "equity"),
        ("28", "Immobilisations financières", "asset"),
        ("4", "Créances et dettes à un an au plus", "liability"),
        ("42", "Dettes à plus d'un an échéant dans l'année", "liability"),
        ("489", "Autres dettes diverses", "liability"),
    ):
        add_account(db_conn, code, label, account_type)
    missing = {line.account_code: parent for line, parent in missing_accounts(db_conn, draft)}
    assert missing["1311"] == "13"
    assert missing["288"] == "28"
    assert missing["423"] == "42"  # the nearest: 4 is in the chart too
    assert missing["440"] == "4"
    assert missing["211"] is None
    assert set(missing) == {line.account_code for line in draft.lines} - {"489"}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_conn(tmp_path, monkeypatch):
    """A file-backed database reachable through the CLI's get_connection."""
    import sqlite3

    from komptine.db import init_db

    db_file = tmp_path / "cli.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    init_db(seed)
    _company(seed)
    seed_accounts(seed, PCMN_CSV)
    seed.commit()
    seed.close()
    monkeypatch.setattr("komptine.cli.get_connection", _connect)
    return _connect


def test_cli_import_prior(cli_conn, tmp_path):
    from komptine.cli import main

    path = str(_third_party_filing(tmp_path))
    dry = CliRunner().invoke(main, ["bnb", "import-prior", path, "--username", "t", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert "Dry run — would record: 2026/prior_override" in dry.output
    assert "! not read:" in dry.output

    done = CliRunner().invoke(main, ["bnb", "import-prior", path, "--username", "t"])
    assert done.exit_code == 0, done.output
    assert "Recorded: 2026/prior_override" in done.output
    conn = cli_conn()
    assert bnb.load_filing_data(conn, 2026, "prior_override")["assets"]["20/58"] == "20000.00"
    conn.close()

    again = CliRunner().invoke(main, ["bnb", "import-prior", path, "--username", "t"])
    assert again.exit_code != 0
    assert "already recorded" in again.output


def test_cli_opening_draft(cli_conn, tmp_path):
    from komptine.cli import main

    out = tmp_path / "opening.csv"
    notes = tmp_path / "opening.md"
    result = CliRunner().invoke(
        main,
        [
            "opening",
            "draft",
            str(_third_party_filing(tmp_path)),
            "--output",
            str(out),
            "--assumptions",
            str(notes),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "opening date 2026-01-01" in result.output
    assert f"Then: komptine opening load {out} --date 2026-01-01" in result.output
    assert out.read_text(encoding="utf-8").startswith("account_code,debit,credit")
    assert "Assumptions to confirm" in notes.read_text(encoding="utf-8")
    conn = cli_conn()
    assert conn.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0] == 0
    conn.close()


# ---------------------------------------------------------------------------
# Review fixes: what the next deposit takes from the filing, and what is refused
# ---------------------------------------------------------------------------

_DIM = "{http://xbrl.org/2006/xbrldi}explicitMember"


def _declaration(path: Path, member: str) -> str:
    """The identification page's yes/no answer on ``dcl:<member>`` (bas:m28, part:m2)."""
    import xml.etree.ElementTree as ET

    root = ET.parse(path).getroot()
    wanted = {"bas:m28", "part:m2", f"dcl:{member}"}
    contexts = {
        ctx.get("id")
        for ctx in root.iter("{http://www.xbrl.org/2003/instance}context")
        if {(m.text or "").strip() for m in ctx.iter(_DIM)} == wanted
    }
    (answer,) = [el.text for el in root if el.get("contextRef") in contexts]
    return answer


def _context_of(text: str, members: set[str]) -> str:
    """The id of the context whose explicit members are exactly ``members``."""
    for block, context_id in re.findall(
        r'(<(?:xbrli:)?context id="(c\d+)">.*?</(?:xbrli:)?context>)', text, re.S
    ):
        if set(re.findall(r">([a-z]+:m\d+)<", block)) == members:
            return context_id
    raise AssertionError(f"no context {members}")


def _abridged_with_notes(tmp_path: Path) -> Path:
    """komptine's own abridged SRL filing of 2025, with a 6.4 headcount and a CSA note."""
    data = _filing_data("app")
    data["sections"]["results"] = {"9087": "3"}
    data["sections"]["csa"] = {"9072": "1200.00"}
    out = tmp_path / "abridged-notes.xbrl"
    bnb.write_xbrl(
        data, out, language="fr", schema="abridged", legal_form="app", allow_incomplete=True
    )
    return out


def test_the_next_deposit_prints_the_filed_appropriation_and_notes(db_conn, tmp_path):
    """The 2026 N-1 column is the 2025 filing's — appropriation, 6.4 and CSA notes —
    and only then are the comparatives declared identical (dcl:m1)."""
    _company(db_conn)
    import_prior_xbrl(db_conn, _abridged_with_notes(tmp_path), username="tester")

    accounts = bnb.compute_annual_accounts(db_conn, 2026, schema="abridged", legal_form="app")
    sections = accounts["sections"]
    # Not re-derived as 14P = 14 - 9905 (-7,500) with no allocation.
    assert {k: v for k, v in sections["5_prior"].items() if k in APPROPRIATION} == APPROPRIATION
    assert sections["results_prior"]["9087"] == "3.00"
    assert sections["csa_prior"]["9072"] == "1200.00"
    assert (accounts["prior_year_identical"], accounts["prior_year_gaps"]) == (True, [])

    out = tmp_path / "2026.xbrl"
    bnb.write_xbrl(
        accounts, out, language="fr", schema="abridged", legal_form="app", allow_incomplete=True
    )
    reread = parse_cbso_xbrl(out)
    assert reread.column("approp", "N-1") == _decimals(APPROPRIATION)
    assert reread.column("results", "N-1") == {"9087": Decimal("3")}
    assert reread.column("csa", "N-1") == {"9072": Decimal("1200.00")}
    assert (_declaration(out, "m1"), _declaration(out, "m39")) == ("true", "false")


def test_comparatives_imported_without_the_appropriation_are_not_declared_identical(
    db_conn, tmp_path
):
    """Comparatives recorded before the import kept the whole column (or read from the
    old pfs format): the N-1 column is not the filing's, so the deposit says what is
    missing and never claims identity."""
    _company(db_conn)
    path = _write_komptine_filing(tmp_path, "micro", "app")
    legacy = {
        key: value
        for key, value in parse_cbso_xbrl(path).prior_override().items()
        if key in ("source_year", "assets", "passiva", "pnl")
    }
    bnb.save_filing_data(db_conn, 2026, "prior_override", {**legacy, "source_file": path.name})

    accounts = bnb.compute_annual_accounts(db_conn, 2026, schema="micro", legal_form="app")
    assert accounts["prior_year_identical"] is False
    (gap,) = accounts["prior_year_gaps"]
    assert "appropriation (section 5), CSA note" in gap
    assert f"komptine bnb import-prior {path.name} --replace" in gap
    with pytest.raises(ValidationError, match="appropriation"):
        bnb._validate_identification_for_xbrl(accounts)
    status = bnb.bnb_identification_status(db_conn, 2026, schema="micro", legal_form="app")
    assert any(m.startswith("prior_override (année N-1): ") for m in status.missing)

    out = tmp_path / "2026.xbrl"
    bnb.write_xbrl(accounts, out, schema="micro", legal_form="app", allow_incomplete=True)
    assert (_declaration(out, "m1"), _declaration(out, "m39")) == ("false", "false")


def test_komptines_own_comparatives_keep_their_answer(db_conn):
    """A derived prior_override (ensure_prior_override) is the books' N-1, as before."""
    bnb.save_filing_data(db_conn, 2026, "prior_override", {"assets": {}, "passiva": {}, "pnl": {}})
    accounts = bnb.compute_annual_accounts(db_conn, 2026, schema="micro", legal_form="app")
    assert (accounts["prior_year_identical"], accounts["prior_year_gaps"]) == (True, [])


def test_the_identification_answers_follow_the_taxonomy_labels():
    """dcl:m1 asks whether the N-1 amounts are the published ones, dcl:m39 whether the
    company is in liquidation (s.01.00.1, taxonomies 23.0-26.0)."""
    answers = bnb._identification_declarations
    assert answers({"prior_year_identical": True}) == [
        ("dcl:m1", True),
        ("dcl:m2", False),
        ("dcl:m39", False),
    ]
    assert answers({"prior_year_identical": None}) == [("dcl:m1", True), ("dcl:m2", False)]
    assert answers({"prior_year_identical": False}) == [
        ("dcl:m1", False),
        ("dcl:m2", False),
        ("dcl:m39", False),
    ]


def _load_draft(conn, tmp_path: Path, filed, *, moved_to_133: str) -> None:
    """Load the opening draft with ``moved_to_133`` of the carried-forward profit on 133."""
    draft = opening_draft(filed)
    seed_accounts(conn, PCMN_CSV)
    for line, parent in missing_accounts(conn, draft):
        add_account(conn, line.account_code, line.label, line.account_type, parent)
    rows = list(csv.DictReader(io.StringIO(draft.to_csv())))
    for row in rows:
        if row["account_code"] == "140":
            row["credit"] = str(Decimal(row["credit"]) - Decimal(moved_to_133))
        if row["account_code"] == "133":
            row["credit"] = str(Decimal(row["credit"]) + Decimal(moved_to_133))
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    path = tmp_path / "opening.csv"
    path.write_text(out.getvalue(), encoding="utf-8")
    load_opening_balances(conn, path, draft.opening_date)


@pytest.mark.parametrize(("moved", "warned"), [("1000", True), ("0", False)])
def test_an_opening_14_that_is_not_the_filed_one_is_warned_never_blocked(
    db_conn, tmp_path, moved, warned
):
    _company(db_conn)
    path = _write_komptine_filing(tmp_path, "abridged", "app")
    import_prior_xbrl(db_conn, path, username="tester")
    _load_draft(db_conn, tmp_path, parse_cbso_xbrl(path), moved_to_133=moved)

    accounts = bnb.compute_annual_accounts(db_conn, 2026, schema="abridged", legal_form="app")
    rubric_14 = [w for w in accounts["warnings"] if w.startswith("Rubric 14")]
    if warned:
        (warning,) = rubric_14
        assert "carries 3000.00, the books' opening 2000.00" in warning
        assert "450/3 is 1500.00 instead of 2500.00" in warning
        assert accounts["sections"]["3.2"]["450/3"] == "1500.00"  # the figures as before
    else:
        assert rubric_14 == []
    assert accounts["prior_year_identical"] is True  # nothing else in the way


@pytest.mark.parametrize(("moved", "warned"), [("1000", True), ("0", False)])
def test_a_movement_of_last_december_leaves_the_rubric_14_check_alone(
    db_conn, tmp_path, moved, warned
):
    """The books' opening 14 is the 14x balance on 1 January, the opening entry included, not
    last year's trial balance once that year holds any entry: one December bank fee must not
    make a correct opening read as 14 = 0.00. A wrong opening still warns."""
    from komptine.journal import JournalEntryLine, create_journal_entry

    _company(db_conn)
    path = _write_komptine_filing(tmp_path, "abridged", "app")
    import_prior_xbrl(db_conn, path, username="tester")
    _load_draft(db_conn, tmp_path, parse_cbso_xbrl(path), moved_to_133=moved)
    fee = Decimal("12.50")
    create_journal_entry(
        db_conn,
        "2025-12-30",
        "FIN",
        "bank fee of the last December statement",
        [JournalEntryLine("61", fee, Decimal("0")), JournalEntryLine("550", Decimal("0"), fee)],
    )

    accounts = bnb.compute_annual_accounts(db_conn, 2026, schema="abridged", legal_form="app")
    rubric_14 = [w for w in accounts["warnings"] if w.startswith("Rubric 14")]
    if warned:
        (warning,) = rubric_14
        assert "carries 3000.00, the books' opening 2000.00" in warning
    else:
        assert rubric_14 == []


def test_the_opening_draft_says_rubric_14_must_stay_the_filed_one(tmp_path):
    draft = opening_draft(parse_cbso_xbrl(_write_komptine_filing(tmp_path, "abridged", "app")))
    assert any(
        text.startswith("Rubric 14 (result carried forward) is 3000.00")
        for text in draft.assumptions
    )


def test_a_fact_without_its_context_is_listed_and_a_partial_balance_sheet_refused(
    db_conn, tmp_path
):
    path = _write_komptine_filing(tmp_path, "micro", "app")
    text = path.read_text(encoding="utf-8")
    total = _context_of(text, {"bas:m25", "part:m1", "prd:m1"})  # 20/58, column N
    path.write_text(text.replace(f'contextRef="{total}"', 'contextRef="c-missing"'), "utf-8")
    filed = parse_cbso_xbrl(path)
    assert filed.unmatched == ["am1 = 99000.00: its context 'c-missing' is not defined in the file"]

    _company(db_conn)
    with pytest.raises(ValidationError, match=r"the assets total \(20/58\) was not read"):
        import_prior_xbrl(db_conn, path, username="tester")
    assert db_conn.execute("SELECT COUNT(*) FROM bnb_filing_data").fetchone()[0] == 0


def test_totals_that_disagree_are_refused(db_conn, tmp_path):
    data = _filing_data("app")
    data["sections"]["3.2"]["10/49"] = "98000.00"
    out = tmp_path / "unbalanced.xbrl"
    bnb.write_xbrl(data, out, schema="micro", legal_form="app", allow_incomplete=True)
    _company(db_conn)
    with pytest.raises(ValidationError, match=r"\(20/58\) 99000.00 but total liabilities"):
        import_prior_xbrl(db_conn, out, username="tester")


def test_a_file_nothing_could_be_read_from_is_refused(db_conn, tmp_path):
    """Dimensions in <segment> instead of <scenario>: valid XBRL, nothing for komptine."""
    path = _write_komptine_filing(tmp_path, "micro", "app")

    def to_segment(match: re.Match) -> str:
        block = match.group(0)
        scenario = re.search(r"<scenario>(.*?)</scenario>", block, re.S)
        if scenario is None:
            return block
        block = block.replace(scenario.group(0), "")
        return block.replace(
            "</identifier>", f"</identifier><segment>{scenario.group(1)}</segment>"
        )

    text = path.read_text(encoding="utf-8")
    text = re.sub(r'<context id="c\d+">.*?</context>', to_segment, text, flags=re.S)
    path.write_text(text, encoding="utf-8")
    _company(db_conn)
    with pytest.raises(ValidationError, match="no amount of the balance sheet"):
        import_prior_xbrl(db_conn, path, username="tester")
    assert db_conn.execute("SELECT COUNT(*) FROM bnb_filing_data").fetchone()[0] == 0


def test_only_the_directors_are_read_as_directors(tmp_path):
    """A natural person whose facts carry psn:m16 (the accountant) is listed, not a director."""
    path = _third_party_filing(tmp_path)
    extra = _Instance()
    person = {"afnp": "Jean", "annp": "Comptable"}
    for ctc, value in (("m1", "Avenue du Test"), ("m2", "9"), ("m5", "Namur")):
        dims = {"part": "m2", "psn": "m16", "bas": "m31", "ctc": ctc}
        extra.fact("str2", value, dims, typed=person)
    text = path.read_text(encoding="utf-8")
    contexts = "".join(c.replace('id="c', 'id="z') for c in extra.contexts)
    facts = "".join(f.replace('contextRef="c', 'contextRef="z') for f in extra.facts)
    text = text.replace('<xbrli:unit id="EUR">', contexts + '<xbrli:unit id="EUR">', 1)
    path.write_text(text.replace("</xbrli:xbrl>", facts + "</xbrli:xbrl>"), encoding="utf-8")

    filed = parse_cbso_xbrl(path)
    assert [d["last_name"] for d in filed.directors] == ["Exemple"]
    assert sum("Jean Comptable (psn:m16)" in fact for fact in filed.unmatched) == 3


def test_a_valuation_filed_as_a_document_is_reported_not_read_as_text(db_conn, tmp_path):
    path = _third_party_filing(tmp_path)
    blob = "JVBERi0xLjQgc3ludGhldGljIHJ1bGVz"  # base64 of a synthetic PDF header
    text = path.read_text(encoding="utf-8").replace("<m:str1 ", "<m:bsb1 ")
    text = text.replace("</m:str1>", "</m:bsb1>").replace("Valeur d'acquisition.", blob)
    path.write_text(text, encoding="utf-8")

    filed = parse_cbso_xbrl(path)
    assert filed.texts == {}
    assert any(
        fact.startswith("bsb1 valuation") and "komptine bnb set-text --section valuation" in fact
        for fact in filed.unmatched
    )
    _company(db_conn)
    result = import_prior_xbrl(db_conn, path, username="tester")
    assert not {"2025/valuation", "2026/valuation"} & set(result.sections)


def _filing(tmp_path: Path, name: str, *, valuation, other_info, director=None) -> Path:
    data = _filing_data("app")
    data["sections"]["valuation"] = {"text": valuation} if valuation else {}
    data["sections"]["other_info"] = {"text": other_info} if other_info else {}
    if director:
        data["directors"] = [{**DIRECTOR, "first_name": "Paul", "last_name": director}]
    out = tmp_path / name
    bnb.write_xbrl(
        data, out, language="fr", schema="micro", legal_form="app", allow_incomplete=True
    )
    return out


@pytest.mark.parametrize("legacy", [False, True])
def test_a_replace_leaves_the_corrected_filing_alone(db_conn, tmp_path, legacy):
    """Sections the first import recorded and the corrected filing lacks are removed,
    and 2026's valuation, still the first import's copy, follows the corrected one.
    ``legacy``: the first import kept no list of what it recorded (its audit rows tell)."""
    _company(db_conn)
    first = _filing(tmp_path, "first.xbrl", valuation="Règles v1.", other_info="Autres v1.")
    import_prior_xbrl(db_conn, first, username="tester")
    if legacy:
        override = bnb.load_filing_data(db_conn, 2026, "prior_override")
        del override["recorded"]
        bnb.save_filing_data(db_conn, 2026, "prior_override", override)
    corrected = _filing(
        tmp_path, "corrected.xbrl", valuation="Règles v2.", other_info=None, director="Nouveau"
    )
    with pytest.raises(ValidationError, match="already recorded"):
        import_prior_xbrl(db_conn, corrected, username="tester")
    dry = import_prior_xbrl(db_conn, corrected, username="tester", dry_run=True)
    assert dry.removed == ["2025/other_info"]

    result = import_prior_xbrl(db_conn, corrected, username="tester", replace=True)
    assert result.removed == ["2025/other_info"]
    assert bnb.load_filing_data(db_conn, 2025, "other_info") is None
    assert bnb.load_filing_data(db_conn, 2025, "valuation") == {"text": "Règles v2."}
    assert bnb.load_filing_data(db_conn, 2026, "valuation") == {"text": "Règles v2."}
    directors = bnb.load_filing_data(db_conn, 2025, "2.1")["directors"]
    assert [d["last_name"] for d in directors] == ["Nouveau"]
    deleted = db_conn.execute(
        "SELECT username, changes FROM audit_log WHERE action = 'delete'"
        " AND entity_id = '2025/other_info'"
    ).fetchone()
    assert deleted["username"] == "tester"
    assert json.loads(deleted["changes"])["data"]["old"] == {"text": "Autres v1."}


def test_a_replace_keeps_what_the_next_year_wrote_itself(db_conn, tmp_path):
    _company(db_conn)
    first = _filing(tmp_path, "first.xbrl", valuation="Règles v1.", other_info=None)
    import_prior_xbrl(db_conn, first, username="tester")
    bnb.save_filing_data(db_conn, 2026, "valuation", {"text": "Règles revues en 2026."})
    corrected = _filing(tmp_path, "corrected.xbrl", valuation=None, other_info=None)
    result = import_prior_xbrl(db_conn, corrected, username="tester", replace=True)
    assert result.removed == ["2025/valuation"]
    assert bnb.load_filing_data(db_conn, 2026, "valuation") == {"text": "Règles revues en 2026."}


def test_an_import_never_changes_what_a_later_filed_year_inherits(db_conn, tmp_path):
    """2027 is BNB-filed and inherits the identity of 2025 through 2026, which has
    none of its own. The year checks look at 2025 and 2026 only: the heir check
    refuses the import, and nothing is written."""
    _company(db_conn)
    bnb.save_filing_data(db_conn, 2025, "2.1", {"directors": [DIRECTOR]})
    db_conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2027, '2028-06-30T00:00:00', 'marie')"
    )
    path = _filing(tmp_path, "new.xbrl", valuation=None, other_info=None, director="Nouveau")
    with pytest.raises(
        ValidationError,
        match="2027 is BNB-filed and inherits the (identification|directors) of 2025",
    ):
        import_prior_xbrl(db_conn, path, username="tester", replace=True)
    assert bnb.load_filing_data(db_conn, 2025, "2.1") == {"directors": [DIRECTOR]}
    assert bnb.load_filing_data(db_conn, 2026, "prior_override") is None


def _old_format_filing(path: Path, enterprise: str) -> Path:
    """A pre-2022 pfs instance of the 2020 exercise, its balance sheet whole."""
    context = (
        '<xbrli:context id="{id}"><xbrli:entity>'
        f'<xbrli:identifier scheme="http://www.fgov.be">{enterprise}</xbrli:identifier>'
        "</xbrli:entity><xbrli:period>{period}</xbrli:period></xbrli:context>"
    )
    instant = context.format(id="I0", period="<xbrli:instant>2020-12-31</xbrli:instant>")
    duration = context.format(
        id="D0",
        period="<xbrli:startDate>2020-01-01</xbrli:startDate>"
        "<xbrli:endDate>2020-12-31</xbrli:endDate>",
    )
    facts = "".join(
        f'<pfs:{name} contextRef="{ctx}" decimals="INF" unitRef="U-EUR">{amount}</pfs:{name}>'
        for name, ctx, amount in (
            ("Assets", "I0", "1000.00"),
            ("CashBankHand", "I0", "1000.00"),
            ("EquityLiabilities", "I0", "1000.00"),
            ("Equity", "I0", "1000.00"),
            ("GainLossPeriod", "D0", "0.00"),
        )
    )
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" '
        'xmlns:pfs="http://www.nbb.be/be/fr/pfs/ci/2021-01-01">'
        f"{instant}{duration}"
        '<xbrli:unit id="U-EUR"><xbrli:measure>iso4217:EUR</xbrli:measure></xbrli:unit>'
        f"{facts}</xbrli:xbrl>",
        encoding="utf-8",
    )
    return path


def test_an_old_format_filing_of_another_company_is_refused(db_conn, tmp_path):
    from komptine.bnb_import import import_prior_comparatives

    _company(db_conn)
    other = fake_vat(7)[2:]
    path = _old_format_filing(tmp_path / "old.xbrl", f"BE{other}")
    with pytest.raises(ValidationError, match=f"belongs to enterprise {other}"):
        import_prior_comparatives(db_conn, path, year=2021, source_name="old.xbrl", username="t")
    assert db_conn.execute("SELECT COUNT(*) FROM bnb_filing_data").fetchone()[0] == 0
    # The company's own old filing passes the same check.
    own = _old_format_filing(tmp_path / "own.xbrl", f"BE{ENTERPRISE}")
    import_prior_comparatives(db_conn, own, year=2021, source_name="own.xbrl", username="t")
    assert bnb.load_filing_data(db_conn, 2021, "prior_override")["format"] == "pfs"


def test_the_export_page_upload_checks_the_filing_and_audits_it(db_conn, tmp_path):
    from komptine.bnb_import import clear_prior_override, import_prior_comparatives

    _company(db_conn)
    path = _write_komptine_filing(tmp_path, "micro", "app")  # the 2025 filing
    with pytest.raises(ValidationError, match="is the filing of 2025: the comparatives of 2025"):
        import_prior_comparatives(db_conn, path, year=2025, source_name="x.xbrl", username="marie")
    data = _filing_data("app")
    data["entity"]["enterprise_number"] = "0987654394"  # another (synthetic) company
    other = tmp_path / "other.xbrl"
    bnb.write_xbrl(data, other, schema="micro", legal_form="app", allow_incomplete=True)
    with pytest.raises(ValidationError, match="belongs to enterprise 0987654394"):
        import_prior_comparatives(db_conn, other, year=2026, source_name="o.xbrl", username="marie")
    assert db_conn.execute("SELECT COUNT(*) FROM bnb_filing_data").fetchone()[0] == 0

    recorded = import_prior_comparatives(
        db_conn, path, year=2026, source_name="filed-2025.xbrl", username="marie"
    )
    assert recorded["approp"] == APPROPRIATION
    assert recorded["recorded"] == ["2026/prior_override"]
    assert bnb.load_filing_data(db_conn, 2025, "identification") is None  # comparatives only
    clear_prior_override(db_conn, 2026, username="marie")
    rows = db_conn.execute(
        "SELECT username, action FROM audit_log WHERE entity_id = '2026/prior_override' ORDER BY id"
    ).fetchall()
    assert [tuple(r) for r in rows] == [("marie", "create"), ("marie", "delete")]


def test_the_export_page_upload_refuses_with_the_reason(tmp_path, monkeypatch):
    """POST /dashboard/export/prior-xbrl answers 400 and the reason, records nothing."""
    import sqlite3

    from fastapi.testclient import TestClient

    from komptine.api import create_app
    from komptine.db import init_db

    db_file = tmp_path / "web.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    init_db(seed)
    _company(seed)
    seed.commit()
    seed.close()
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    monkeypatch.setattr("komptine.api.get_connection", _connect)
    monkeypatch.setattr("komptine.dashboard.get_connection", _connect)
    monkeypatch.setattr("komptine.db.get_connection", _connect)
    client = TestClient(create_app())

    path = _write_komptine_filing(tmp_path, "micro", "app")

    def upload(year: str):
        with path.open("rb") as handle:
            return client.post(
                "/dashboard/export/prior-xbrl",
                data={"year": year, "schema": "micro"},
                files={"xbrl_file": ("filed-2025.xbrl", handle, "application/xml")},
                follow_redirects=False,
            )

    refused = upload("2024")
    assert refused.status_code == 400
    assert "filed-2025.xbrl is the filing of 2025" in refused.text
    assert upload("2026").status_code == 303
    conn = _connect()
    assert bnb.load_filing_data(conn, 2026, "prior_override")["source_file"] == "filed-2025.xbrl"
    audit = conn.execute(
        "SELECT username FROM audit_log WHERE entity_id = '2026/prior_override'"
    ).fetchall()
    assert [r[0] for r in audit] == ["system"]  # auth disabled: the system user
    conn.close()
    # The page lists what the accounts warn about: here the notes open off the filing.
    page = client.get("/dashboard/export?year=2026&schema=micro").text
    assert "The fixed-asset notes of 2026 open on figures that differ" in page


def test_amounts_in_another_currency_and_broken_files_are_refused(tmp_path):
    path = _write_komptine_filing(tmp_path, "micro", "app")
    text = path.read_text(encoding="utf-8")
    usd = tmp_path / "usd.xbrl"
    usd.write_text(text.replace("iso4217:EUR", "iso4217:USD"), encoding="utf-8")
    with pytest.raises(ValidationError, match=r"amounts in iso4217:USD .* euro"):
        parse_cbso_xbrl(usd)
    truncated = tmp_path / "truncated.xbrl"
    truncated.write_text(text[:500], encoding="utf-8")
    with pytest.raises(ValidationError, match="truncated.xbrl is not a well-formed XML file"):
        parse_cbso_xbrl(truncated)


def test_cli_refuses_a_broken_file_and_another_companys_draft(cli_conn, tmp_path):
    from komptine.cli import main

    data = _filing_data("app")
    data["entity"]["enterprise_number"] = "0987654394"
    other = tmp_path / "other.xbrl"
    bnb.write_xbrl(data, other, schema="micro", legal_form="app", allow_incomplete=True)
    draft = CliRunner().invoke(
        main, ["opening", "draft", str(other), "--output", str(tmp_path / "o.csv")]
    )
    assert draft.exit_code == 1
    assert "belongs to enterprise 0987654394" in draft.output
    assert not (tmp_path / "o.csv").exists()

    broken = tmp_path / "broken.xbrl"
    broken.write_text(other.read_text(encoding="utf-8")[:500], encoding="utf-8")
    for args in (
        ["bnb", "import-prior", str(broken), "--username", "t"],
        ["opening", "draft", str(broken), "--output", str(tmp_path / "b.csv")],
    ):
        result = CliRunner().invoke(main, args)
        assert result.exit_code == 1
        assert "broken.xbrl is not a well-formed XML file" in result.output
