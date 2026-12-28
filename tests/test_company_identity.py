"""Company settings and the yearly BNB identity, written from the command line."""

from __future__ import annotations

import json
import re
import sqlite3

import pytest
from click.testing import CliRunner

from komptine import bnb
from komptine.bnb_identity import (
    add_director,
    directors,
    identification_source,
    remove_director,
    set_annex_text,
    update_identification,
)
from komptine.company import load_company, missing_for_exports, set_company
from komptine.exceptions import ValidationError
from tests.synthetic import fake_iban, valid_iban

#: Synthetic enterprise numbers (valid modulo 97), never a real company.
ENTERPRISE = "0123456749"
OTHER = "0987654394"


def _audit(conn, entity_type: str) -> list[tuple[str, str, str]]:
    rows = conn.execute(
        "SELECT username, action, entity_id FROM audit_log WHERE entity_type = ? ORDER BY id",
        (entity_type,),
    ).fetchall()
    return [(r["username"], r["action"], r["entity_id"]) for r in rows]


# ---------------------------------------------------------------------------
# Company settings
# ---------------------------------------------------------------------------


def test_set_company_records_validated_settings(db_conn):
    changed = set_company(
        db_conn,
        {
            "name": "Exemple  SRL",
            "legal_form": "app",
            "vat_number": f"be {ENTERPRISE[:4]}.{ENTERPRISE[4:7]}.{ENTERPRISE[7:]}",
            "address_street": "Rue de l'Exemple 12",
            "address_postal": "1000",
            "address_city": "Bruxelles",
            "address_country": "be",
            "contact_email": "compta@exemple.test",
        },
        username="tester",
    )
    db_conn.commit()
    settings = load_company(db_conn)
    assert settings["name"] == "Exemple SRL"
    assert settings["vat_number"] == f"BE{ENTERPRISE}"
    assert settings["address_country"] == "BE"
    assert settings["enterprise_number"] is None  # derived from the VAT number when needed
    assert changed["legal_form"] == (None, "app")
    assert ("tester", "create", "vat_number") in _audit(db_conn, "company_info")

    own_id = int(
        db_conn.execute("SELECT value FROM company_info WHERE key = 'own_entity_id'").fetchone()[0]
    )
    vat_owner = db_conn.execute(
        "SELECT entity_id FROM entity_vat_numbers WHERE vat_number = ?", (ENTERPRISE[1:],)
    ).fetchone()
    assert vat_owner[0] == own_id


def test_unchanged_values_are_not_rewritten(db_conn):
    set_company(db_conn, {"name": "Exemple SRL"}, username="tester")
    assert set_company(db_conn, {"name": "Exemple SRL"}, username="tester") == {}
    assert len(_audit(db_conn, "company_info")) == 1


def test_numbers_are_checked_against_the_recorded_ones(db_conn):
    set_company(db_conn, {"name": "Exemple SRL", "vat_number": f"BE{ENTERPRISE}"}, username="t")
    with pytest.raises(ValidationError, match="different companies"):
        set_company(db_conn, {"enterprise_number": OTHER}, username="t")
    set_company(db_conn, {"enterprise_number": ENTERPRISE}, username="t")
    assert load_company(db_conn)["enterprise_number"] == ENTERPRISE


def _own_vat_numbers(conn) -> list[str]:
    own = conn.execute("SELECT value FROM company_info WHERE key = 'own_entity_id'").fetchone()
    return [
        r[0]
        for r in conn.execute(
            "SELECT vat_number FROM entity_vat_numbers WHERE entity_id = ? ORDER BY vat_number",
            (int(own[0]),),
        )
    ]


def test_a_new_vat_number_takes_the_former_off_the_own_entity(db_conn):
    set_company(db_conn, {"name": "Exemple SRL", "vat_number": f"BE{ENTERPRISE}"}, username="t")
    set_company(db_conn, {"vat_number": f"BE{OTHER}"}, username="t")
    assert _own_vat_numbers(db_conn) == [OTHER[1:]]
    # The same number written another way is no change of number.
    set_company(db_conn, {"vat_number": f"BE {OTHER[:4]}.{OTHER[4:7]}.{OTHER[7:]}"}, username="t")
    assert _own_vat_numbers(db_conn) == [OTHER[1:]]


def test_a_company_without_vat_number(db_conn):
    from komptine.vat_filing import enable_vat_filing, filing_mode

    set_company(db_conn, {"name": "Exemple SRL", "vat_number": f"BE{ENTERPRISE}"}, username="t")
    enable_vat_filing(db_conn, start="2026-Q3", basis="komptine files", username="t")
    with pytest.raises(ValidationError, match="VAT number or its enterprise number"):
        set_company(db_conn, {"vat_number": None}, username="t")  # nothing else names it
    with pytest.raises(ValidationError, match=r"name: only .*card_payment_ibans.* can be removed"):
        set_company(db_conn, {"name": None}, username="t")

    changed = set_company(
        db_conn, {"vat_number": None, "enterprise_number": ENTERPRISE}, username="tester"
    )
    assert changed["vat_number"] == (f"BE{ENTERPRISE}", None)
    assert changed["vat_filing_start"] == ("2026-Q3", None)  # no VAT number, no VAT return
    assert load_company(db_conn)["vat_number"] is None
    assert filing_mode(db_conn) is None
    assert _own_vat_numbers(db_conn) == []
    assert ("tester", "delete", "vat_number") in _audit(db_conn, "company_info")
    assert ("tester", "disable", "vat_filing") in _audit(db_conn, "company_info")


def test_komptine_keeps_filing_the_vat_returns_it_has_recorded(db_conn):
    from komptine.vat_filing import enable_vat_filing

    set_company(db_conn, {"name": "Exemple SRL", "vat_number": f"BE{ENTERPRISE}"}, username="t")
    enable_vat_filing(db_conn, start="2026-Q3", basis="komptine files", username="t")
    db_conn.execute(
        "INSERT INTO vat_regularisations (period_type, year, period, grid, amount, basis, "
        "created_by) VALUES ('quarter', 2026, 3, '61', '10.00', 'a correction', 't')"
    )
    with pytest.raises(ValidationError, match="keeps doing so"):
        set_company(db_conn, {"vat_number": None, "enterprise_number": ENTERPRISE}, username="t")
    assert load_company(db_conn)["vat_number"] == f"BE{ENTERPRISE}"
    assert _own_vat_numbers(db_conn) == [ENTERPRISE[1:]]
    with pytest.raises(ValidationError, match="keeps doing so"):
        set_company(db_conn, {"vat_regime": "monthly"}, username="t")


def test_the_vat_regime_goes_with_the_vat_number(db_conn):
    from komptine.vat_filing import enable_vat_filing, filing_mode

    with pytest.raises(ValidationError, match="goes with a VAT number"):
        set_company(db_conn, {"name": "Exemple SRL", "vat_regime": "quarterly"}, username="t")
    with pytest.raises(ValidationError, match="vat_regime 'yearly'"):
        set_company(db_conn, {"vat_regime": "yearly"}, username="t")
    set_company(
        db_conn,
        {"name": "Exemple SRL", "vat_number": f"BE{ENTERPRISE}", "vat_regime": "quarterly"},
        username="t",
    )
    enable_vat_filing(db_conn, start="2026-Q3", basis="komptine files", username="t")
    changed = set_company(db_conn, {"vat_regime": "franchise"}, username="tester")
    assert changed["vat_filing_start"] == ("2026-Q3", None)  # no periodic return any more
    assert filing_mode(db_conn) is None
    with pytest.raises(ValidationError, match="regime is franchise"):
        enable_vat_filing(db_conn, start="2026-Q4", basis="x", username="t")
    gone = set_company(
        db_conn, {"vat_number": None, "enterprise_number": ENTERPRISE}, username="tester"
    )
    assert gone["vat_regime"] == ("franchise", None)
    assert load_company(db_conn)["vat_regime"] is None
    assert ("tester", "delete", "vat_regime") in _audit(db_conn, "company_info")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"legal_form": "sprl"}, "kap"),
        ({"address_country": "Belgique"}, "two-letter"),
        ({"contact_email": "not-an-address"}, "e-mail"),
        ({"vat_number": "BE0123456789"}, "modulo-97"),
        ({"name": "  "}, "empty"),
        ({"own_entity_id": "1"}, "not a company setting"),
        ({}, "nothing"),
    ],
)
def test_company_refusals(db_conn, changes, message):
    with pytest.raises(ValidationError, match=message):
        set_company(db_conn, changes, username="tester")


def test_missing_for_exports(db_conn):
    set_company(db_conn, {"name": "Exemple SRL", "address_street": "Rue 1"}, username="t")
    missing = missing_for_exports(load_company(db_conn))
    assert "address_city" in missing["SAF-T"]
    assert "contact_phone" in missing["281.50 (Belcotax)"]


# ---------------------------------------------------------------------------
# The yearly identification
# ---------------------------------------------------------------------------

IDENTITY = {
    "street": "Rue de l'Exemple",
    "street_number": "12",
    "postal_code": "1000",
    "city": "Bruxelles",
    "country": "be",
    "court": "Bruxelles, francophone",
    "deposit_date": "2020-03-02",
    "approval_date": "2025-06-15",  # 2024's general meeting
    "legal_form": "SRL",
}


@pytest.fixture
def srl(db_conn):
    """A company without capital: its identification's legal form is an SRL's."""
    set_company(db_conn, {"legal_form": "app"}, username="t")
    return db_conn


def test_identification_starts_from_the_inherited_one(srl):
    db_conn = srl
    update_identification(db_conn, 2024, IDENTITY, username="tester")
    assert identification_source(db_conn, 2025) == 2024

    data = update_identification(db_conn, 2025, {"approval_date": "2026-06-20"}, username="tester")
    assert identification_source(db_conn, 2025) == 2025
    assert data["court"] == "Bruxelles, francophone"
    assert data["country"] == "BE"
    assert data["legal_form"] == "m610"  # the code of the shared list
    assert data["approval_date"] == "2026-06-20"
    assert bnb.load_filing_data(db_conn, 2024, "identification")["approval_date"] == "2025-06-15"
    assert _audit(db_conn, "bnb_filing_data") == [
        ("tester", "create", "2024/identification"),
        ("tester", "create", "2025/identification"),
    ]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"approval_date": "15/06/2025"}, "YYYY-MM-DD"),
        ({"legal_form": "Société très privée"}, "legal form 'Société très privée': one the"),
        ({"postal_code": "75001"}, "four digits"),
        ({"enterprise_number": ENTERPRISE}, "the company's settings"),
        ({"name": "Exemple SRL"}, "the company's settings"),
        ({"office": "x"}, "not an identification field"),
    ],
)
def test_identification_refusals(srl, changes, message):
    with pytest.raises(ValidationError, match=message):
        update_identification(srl, 2024, {**IDENTITY, **changes}, username="tester")


def test_a_filed_year_is_refused(db_conn):
    db_conn.execute("INSERT INTO annual_filings (year, bnb_filed_at) VALUES (2025, '2026-07-01')")
    with pytest.raises(Exception, match="2025"):
        update_identification(db_conn, 2025, {"approval_date": "2026-06-20"}, username="t")


# ---------------------------------------------------------------------------
# Directors and annex texts
# ---------------------------------------------------------------------------

MARIE = {
    "first_name": "Marie",
    "last_name": "Exemple",
    "function": "Gérant",
    "start": "2020-03-02",
    "street": "Rue Haute",
    "street_number": "3",
    "postal_code": "1000",
    "city": "Bruxelles",
    "country": "BE",
}


def test_directors_are_added_and_removed_on_the_inherited_list(db_conn):
    add_director(db_conn, 2024, MARIE, username="tester")
    assert directors(db_conn, 2025)[0]["function"] == "zaakvoerder"  # inherited, as a slug

    jan = {**MARIE, "first_name": "Jan", "last_name": "Voorbeeld", "function": "Administrateur"}
    add_director(db_conn, 2025, jan, username="tester")
    assert [d["first_name"] for d in directors(db_conn, 2025)] == ["Marie", "Jan"]
    assert [d["first_name"] for d in directors(db_conn, 2024)] == ["Marie"]

    remove_director(db_conn, 2025, "marie", "EXEMPLE", username="tester")
    assert [d["first_name"] for d in directors(db_conn, 2025)] == ["Jan"]
    with pytest.raises(ValidationError, match="no director"):
        remove_director(db_conn, 2025, "Marie", "Exemple", username="tester")


def test_director_refusals(db_conn):
    add_director(db_conn, 2025, MARIE, username="tester")
    with pytest.raises(ValidationError, match="already a director"):
        add_director(db_conn, 2025, MARIE, username="tester")
    with pytest.raises(ValidationError, match="street_number"):
        add_director(
            db_conn, 2025, {**MARIE, "first_name": "Jan", "street_number": ""}, username="t"
        )
    with pytest.raises(ValidationError, match="ends before"):
        add_director(
            db_conn, 2025, {**MARIE, "first_name": "Jan", "end": "2019-01-01"}, username="t"
        )


def test_annex_texts(db_conn):
    set_annex_text(db_conn, 2025, "valuation", "  Amortissement linéaire.\n", username="t")
    assert bnb.load_filing_data(db_conn, 2025, "valuation") == {"text": "Amortissement linéaire."}
    with pytest.raises(ValidationError, match=r"empty \(to remove it, clear it\)"):
        set_annex_text(db_conn, 2025, "other_info", " \n", username="t")
    with pytest.raises(ValidationError, match="annex text"):
        set_annex_text(db_conn, 2025, "conflicts", "x", username="t")


def test_written_identity_makes_the_year_depositable(srl):
    db_conn = srl
    set_company(db_conn, {"name": "Exemple SRL", "vat_number": f"BE{ENTERPRISE}"}, username="t")
    update_identification(db_conn, 2025, {**IDENTITY, "approval_date": "2026-06-15"}, username="t")
    add_director(db_conn, 2025, MARIE, username="t")
    bnb.save_filing_data(db_conn, 2025, "prior_override", {"assets": {}, "passiva": {}, "pnl": {}})
    status = bnb.bnb_identification_status(db_conn, 2025)
    assert status.missing == []


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_conn(tmp_path, monkeypatch):
    """A file-backed database reachable through the CLI's get_connection."""
    from tests.dbtemplate import apply_schema

    db_file = tmp_path / "cli.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    seed.close()
    monkeypatch.setattr("komptine.cli.get_connection", _connect)
    return _connect


def _run(*args: str):
    from komptine.cli import main

    result = CliRunner().invoke(main, list(args))
    assert result.exit_code == 0, result.output
    return result.output


def test_cli_franchise_before_vat_number_warns_until_recorded(cli_conn):
    command = ("company", "set", "--username", "agent")
    _run(*command, "--name", "Exemple SRL", "--enterprise-number", ENTERPRISE)
    pending = _run(*command, "--vat-regime", "franchise")
    assert "VAT identification number" in pending
    assert "VAT identification number" not in _run(*command, "--vat-number", f"BE{ENTERPRISE}")


def test_cli_company(cli_conn):
    out = _run(
        "company", "set", "--name", "Exemple SRL", "--legal-form", "app",
        "--vat-number", f"BE{ENTERPRISE}", "--city", "Bruxelles", "--username", "agent",
    )  # fmt: skip
    assert "legal_form: kap → app" in out  # a migration records kap by default
    shown = _run("company", "show")
    assert "Exemple SRL" in shown and "SAF-T still needs" in shown

    from komptine.cli import main

    refused = CliRunner().invoke(
        main, ["company", "set", "--country", "Belgium", "--username", "agent"]
    )
    assert refused.exit_code != 0 and "two-letter" in refused.output

    both = CliRunner().invoke(
        main,
        ["company", "set", "--vat-number", f"BE{ENTERPRISE}", "--no-vat-number",
         "--username", "agent"],
    )  # fmt: skip
    assert both.exit_code != 0 and "contradict" in both.output
    out = _run(
        "company", "set", "--no-vat-number", "--enterprise-number", ENTERPRISE,
        "--username", "agent",
    )  # fmt: skip
    assert f"vat_number: BE{ENTERPRISE} → — (removed)" in out
    assert f"BE{ENTERPRISE}" not in _run("company", "show")


def test_cli_bnb_identity_directors_and_text(cli_conn, tmp_path):
    _run("bnb", "identity", "set", "--year", "2024", "--street", "Rue de l'Exemple",
         "--street-number", "12", "--postal-code", "1000", "--city", "Bruxelles",
         "--country", "BE", "--court", "Bruxelles, francophone",
         "--deposit-date", "2020-03-02", "--username", "agent")  # fmt: skip
    shown = _run("bnb", "identity", "show", "--year", "2025")
    assert "inherited from 2024" in shown
    assert "still needed for the filing: approval_date" in shown
    _run("bnb", "identity", "set", "--year", "2025", "--approval-date", "2026-06-20",
         "--username", "agent")  # fmt: skip
    assert "still needed" not in _run("bnb", "identity", "show", "--year", "2025")

    _run("bnb", "directors", "add", "--year", "2025", "--first-name", "Marie",
         "--last-name", "Exemple", "--function", "gérant", "--street", "Rue Haute",
         "--street-number", "3", "--postal-code", "1000", "--city", "Bruxelles",
         "--country", "BE", "--username", "agent")  # fmt: skip
    assert "Marie Exemple — zaakvoerder" in _run("bnb", "directors", "list", "--year", "2025")
    _run("bnb", "directors", "remove", "--year", "2025", "--first-name", "Marie",
         "--last-name", "Exemple", "--username", "agent")  # fmt: skip
    assert "no director" in _run("bnb", "directors", "list", "--year", "2025")

    rules = tmp_path / "rules.md"
    rules.write_text("Les immobilisations sont amorties linéairement.\n", encoding="utf-8")
    _run("bnb", "set-text", "--year", "2025", "--section", "valuation", "--file", str(rules),
         "--username", "agent")  # fmt: skip
    conn = cli_conn()
    stored = json.loads(
        conn.execute(
            "SELECT data FROM bnb_filing_data WHERE year = 2025 AND section_key = 'valuation'"
        ).fetchone()[0]
    )
    conn.close()
    assert stored == {"text": "Les immobilisations sont amorties linéairement."}


# ---------------------------------------------------------------------------
# Review fixes: filed numbers and models, one transaction, one legal-form list
# ---------------------------------------------------------------------------


def _filed_srl(conn) -> None:
    set_company(
        conn,
        {"name": "Exemple SRL", "legal_form": "app", "vat_number": f"BE{ENTERPRISE}"},
        username="t",
    )


def _file(conn, kind: str) -> str:
    """Record one kind of filing; returns how the refusal names it."""
    if kind == "bnb":
        conn.execute("INSERT INTO annual_filings (year, bnb_filed_at) VALUES (2024, '2025-07-01')")
        return "BNB-filed years 2024"
    if kind == "biztax":
        conn.execute(
            "INSERT INTO annual_filings (year, biztax_filed_at) VALUES (2024, '2025-09-30')"
        )
        return "BizTax-filed years 2024"
    if kind == "vat":
        conn.execute(
            "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data)"
            " VALUES ('quarter', 2026, 1, '2026-04-20', '{\"71\": \"100.00\"}')"
        )
        return "VAT returns filed 2026-Q1"
    bnb.save_filing_data(
        conn,
        2026,
        "prior_override",
        {"assets": {}, "passiva": {}, "pnl": {}, "source_file": "filed-2025.xbrl"},
    )
    return "comparatives imported for 2026 (filed-2025.xbrl)"


@pytest.mark.parametrize("kind", ["bnb", "biztax", "vat", "comparatives"])
def test_the_numbers_never_change_once_something_was_filed_under_them(db_conn, kind):
    _filed_srl(db_conn)
    named = _file(db_conn, kind)
    with pytest.raises(ValidationError, match=f"cannot change: .*{re.escape(named)}"):
        set_company(db_conn, {"vat_number": f"BE{OTHER}", "enterprise_number": OTHER}, username="t")
    assert load_company(db_conn)["vat_number"] == f"BE{ENTERPRISE}"


@pytest.mark.parametrize(
    ("kind", "refused"), [("bnb", True), ("comparatives", True), ("vat", False)]
)
def test_the_model_never_changes_once_annual_accounts_were_filed(db_conn, kind, refused):
    _filed_srl(db_conn)
    _file(db_conn, kind)
    if refused:
        with pytest.raises(ValidationError, match=r"the legal form's model \(app"):
            set_company(db_conn, {"legal_form": "kap"}, username="t")
    else:  # a VAT return names no model
        assert set_company(db_conn, {"legal_form": "kap"}, username="t") == {
            "legal_form": ("app", "kap")
        }


def test_a_vat_return_keeps_the_vat_number_and_an_empty_number_can_be_recorded(db_conn):
    set_company(
        db_conn,
        {"name": "Exemple SRL", "legal_form": "app", "enterprise_number": ENTERPRISE},
        username="t",
    )
    _file(db_conn, "bnb")
    # The VAT number was empty: recording it (the same company) is no change.
    set_company(db_conn, {"vat_number": f"BE{ENTERPRISE}"}, username="t")
    _file(db_conn, "vat")
    with pytest.raises(ValidationError, match="the VAT number BE0123456749 cannot change"):
        set_company(db_conn, {"vat_number": None}, username="t")


def _own_entity(conn) -> int | None:
    row = conn.execute("SELECT value FROM company_info WHERE key = 'own_entity_id'").fetchone()
    return int(row[0]) if row else None


def test_a_refused_set_company_writes_nothing(db_conn):
    """An entity already holds the number: refused before the own entity is created."""
    from komptine.entities import add_vat_number, create_entity

    existing = create_entity(db_conn, "EXEMPLE SRL", entity_type="other")
    add_vat_number(db_conn, existing.id, ENTERPRISE)
    with pytest.raises(ValidationError, match=f"belongs to another entity \\(#{existing.id}"):
        set_company(db_conn, {"name": "Exemple SRL", "vat_number": f"BE{ENTERPRISE}"}, username="t")
    db_conn.rollback()
    assert db_conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0] == 1
    assert _own_entity(db_conn) is None


def test_a_refused_regime_change_keeps_the_own_entitys_number(db_conn):
    from komptine.vat_filing import enable_vat_filing

    set_company(
        db_conn,
        {"name": "Exemple SRL", "vat_number": f"BE{ENTERPRISE}", "vat_regime": "quarterly"},
        username="t",
    )
    enable_vat_filing(db_conn, start="2026-Q3", basis="komptine files", username="t")
    db_conn.execute(
        "INSERT INTO vat_regularisations (period_type, year, period, grid, amount, basis, "
        "created_by) VALUES ('quarter', 2026, 3, '61', '10.00', 'a correction', 't')"
    )
    db_conn.commit()
    with pytest.raises(ValidationError, match="keeps doing so"):
        set_company(
            db_conn,
            {"vat_number": f"BE{OTHER}", "enterprise_number": OTHER, "vat_regime": "monthly"},
            username="t",
        )
    db_conn.rollback()
    assert _own_vat_numbers(db_conn) == [ENTERPRISE[1:]]


def test_set_company_commits_nothing_and_audits_the_own_entity(tmp_path):
    from tests.dbtemplate import apply_schema

    path = tmp_path / "books.db"
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    apply_schema(conn)
    conn.commit()
    set_company(conn, {"name": "Exemple SRL", "vat_number": f"BE{ENTERPRISE}"}, username="t")
    other = sqlite3.connect(str(path))
    assert other.execute("SELECT COUNT(*) FROM entities").fetchone()[0] == 0  # not committed
    conn.commit()
    assert other.execute("SELECT COUNT(*) FROM entities").fetchone()[0] == 1
    other.close()
    own = _own_entity(conn)
    assert ("t", "create", str(own)) in _audit(conn, "entity")
    assert ("t", "create", "own_entity_id") in _audit(conn, "company_info")
    assert [a for _u, a, _i in _audit(conn, "entity_vat_number")] == ["create"]
    set_company(conn, {"vat_number": f"BE{OTHER}"}, username="t")
    assert [a for _u, a, _i in _audit(conn, "entity_vat_number")] == ["create", "create", "delete"]
    conn.close()


def test_the_belcotax_envelope_takes_the_enterprise_number(db_conn):
    """A company without a VAT number files 281.50 slips under its enterprise number."""
    from komptine.fiches import _filer_from_company_info

    set_company(
        db_conn,
        {
            "name": "Exemple SRL",
            "enterprise_number": ENTERPRISE,
            "address_street": "Rue 1",
            "address_postal": "1000",
            "address_city": "Bruxelles",
            "contact_first": "Marie",
            "contact_phone": "+3220000000",
            "contact_email": "compta@exemple.test",
        },
        username="t",
    )
    assert missing_for_exports(load_company(db_conn)) == {}
    warnings: list[str] = []
    assert _filer_from_company_info(db_conn, warnings)["enterprise_number"] == ENTERPRISE
    assert warnings == []


def test_missing_for_exports_names_what_the_envelope_needs(db_conn):
    set_company(db_conn, {"name": "Exemple SRL"}, username="t")
    missing = missing_for_exports(load_company(db_conn))["281.50 (Belcotax)"]
    assert "contact_first or contact_last" in missing
    assert "enterprise_number (or a Belgian VAT number)" in missing
    assert "name" not in missing


@pytest.mark.parametrize(
    "typed",
    [
        "SRL",
        "srl",
        "BV",
        "Société à responsabilité limitée",
        "Besloten vennootschap",
        "private limited company",
        "m610",
        "SPRL",
        "BVBA",
        "Société privée à responsabilité limitée",
    ],
)
def test_every_spelling_of_the_srl_is_recorded_as_its_code(srl, typed):
    data = update_identification(srl, 2025, {"legal_form": typed}, username="t")
    assert data["legal_form"] == "m610"


@pytest.mark.parametrize(
    ("typed", "message"),
    [
        ("SCA", "abolished the SCA"),
        ("ASBL", "an association files"),
        ("SCRL", r"into an SC \(CV\)"),
        ("Société très privée", "one the company models cover"),
    ],
)
def test_forms_the_deposit_cannot_carry_are_refused(srl, typed, message):
    with pytest.raises(ValidationError, match=message):
        update_identification(srl, 2025, {"legal_form": typed}, username="t")


def test_the_former_sprl_deposits_as_an_srl(srl, tmp_path):
    """Its full name would emit lgf:m015, which list2 does not admit."""
    update_identification(
        srl, 2025, {"legal_form": "Société privée à responsabilité limitée"}, username="t"
    )
    accounts = bnb.compute_annual_accounts(srl, 2025, schema="micro", legal_form="app")
    out = tmp_path / "2025.xbrl"
    bnb.write_xbrl(accounts, out, schema="micro", legal_form="app", allow_incomplete=True)
    assert re.findall(r">(lgf:m\d+)<", out.read_text(encoding="utf-8")) == ["lgf:m610"]


@pytest.mark.parametrize(("model", "typed"), [("app", "SA"), ("kap", "SRL")])
def test_a_legal_form_outside_the_companys_model_is_refused(db_conn, model, typed):
    set_company(db_conn, {"legal_form": model}, username="t")
    with pytest.raises(ValidationError, match=f"the '{model}' model"):
        update_identification(db_conn, 2025, {"legal_form": typed}, username="t")


def test_a_legal_form_recorded_outside_the_model_is_warned(srl):
    bnb.save_filing_data(srl, 2025, "identification", {"legal_form": "NV"})
    accounts = bnb.compute_annual_accounts(srl, 2025, schema="micro", legal_form="app")
    assert any("legal form NV (SA/NV) is a 'kap' company" in w for w in accounts["warnings"])


def test_a_write_a_filed_year_inherits_is_refused(srl):
    db_conn = srl
    update_identification(db_conn, 2023, IDENTITY, username="t")
    add_director(db_conn, 2023, MARIE, username="t")
    db_conn.execute("INSERT INTO annual_filings (year, bnb_filed_at) VALUES (2024, '2025-07-01')")
    jan = {**MARIE, "first_name": "Jan", "last_name": "Voorbeeld"}
    with pytest.raises(
        ValidationError, match="2024 is BNB-filed and inherits the directors of 2023"
    ):
        add_director(db_conn, 2023, jan, username="t")
    with pytest.raises(ValidationError, match="inherits the directors of 2023"):
        remove_director(db_conn, 2023, "Marie", "Exemple", username="t")
    with pytest.raises(ValidationError, match="inherits the identification of 2023"):
        update_identification(
            db_conn, 2023, {"court": "Exempleville, division Exempleville"}, username="t"
        )
    # The approval date is never inherited: 2024 does not change with it.
    update_identification(db_conn, 2023, {"approval_date": "2024-06-28"}, username="t")


def test_the_approval_date_follows_the_exercise(srl):
    with pytest.raises(ValidationError, match=r"after the exercise ends \(2025-12-31\)"):
        update_identification(srl, 2025, {"approval_date": "2025-12-31"}, username="t")
    update_identification(srl, 2025, {"approval_date": "2026-01-15"}, username="t")


def test_a_general_meeting_still_to_come_has_no_date_to_record(srl):
    """The XBRL export wants a meeting date: an agent must not record one still to come."""
    import datetime

    in_may = datetime.date(2026, 5, 20)
    with pytest.raises(ValidationError, match="the general meeting has not met yet"):
        update_identification(
            srl, 2025, {"approval_date": "2026-06-15"}, username="t", today=in_may
        )
    update_identification(srl, 2025, {"approval_date": "2026-05-20"}, username="t", today=in_may)


def test_a_mandate_covers_the_year_and_is_never_carried_beyond_it(db_conn):
    ended = {**MARIE, "start": "2015-01-01", "end": "2019-12-31"}
    with pytest.raises(ValidationError, match="does not cover the exercise 2025-01-01"):
        add_director(db_conn, 2025, ended, username="t")
    add_director(db_conn, 2024, {**MARIE, "end": "2024-06-30"}, username="t")
    add_director(db_conn, 2024, {**MARIE, "first_name": "Jan", "last_name": "V"}, username="t")
    assert [d["first_name"] for d in directors(db_conn, 2025)] == ["Jan"]
    accounts = bnb.compute_annual_accounts(db_conn, 2025, schema="micro", legal_form="kap")
    assert [d["first_name"] for d in accounts["directors"]] == ["Jan"]
    # A BNB-filed year keeps the list it was deposited with.
    db_conn.execute("INSERT INTO annual_filings (year, bnb_filed_at) VALUES (2025, '2026-07-01')")
    assert [d["first_name"] for d in directors(db_conn, 2025)] == ["Marie", "Jan"]


def test_the_deposit_takes_the_name_and_number_from_the_company(srl):
    db_conn = srl
    set_company(db_conn, {"name": "Nouveau Nom SRL", "vat_number": f"BE{ENTERPRISE}"}, username="t")
    copy = {**IDENTITY, "name": "Ancien Nom SRL", "enterprise_number": OTHER}
    bnb.save_filing_data(db_conn, 2024, "identification", copy)  # recorded earlier

    accounts = bnb.compute_annual_accounts(db_conn, 2025, schema="micro", legal_form="app")
    assert accounts["identification"]["name"] == "Nouveau Nom SRL"
    assert "enterprise_number" not in accounts["identification"]
    assert accounts["entity"]["enterprise_number"] == ENTERPRISE
    assert any("still carries the name 'Ancien Nom SRL'" in w for w in accounts["warnings"])
    # Writing the year drops the copies.
    data = update_identification(db_conn, 2025, {"approval_date": "2026-06-20"}, username="t")
    assert not {"name", "enterprise_number"} & set(data)
    # A BNB-filed year keeps what it was deposited with.
    db_conn.execute("INSERT INTO annual_filings (year, bnb_filed_at) VALUES (2024, '2025-07-01')")
    filed = bnb.compute_annual_accounts(db_conn, 2024, schema="micro", legal_form="app")
    assert filed["identification"]["name"] == "Ancien Nom SRL"


def test_an_annex_text_can_be_cleared(db_conn):
    from komptine.bnb_identity import clear_annex_text

    set_annex_text(db_conn, 2025, "other_info", "Texte enregistré par erreur.", username="t")
    clear_annex_text(db_conn, 2025, "other_info", username="tester")
    assert bnb.load_filing_data(db_conn, 2025, "other_info") is None
    row = db_conn.execute(
        "SELECT username, changes FROM audit_log WHERE action = 'delete'"
    ).fetchone()
    assert row["username"] == "tester"
    assert json.loads(row["changes"])["data"]["old"] == {"text": "Texte enregistré par erreur."}
    with pytest.raises(ValidationError, match="2025 has no other_info text"):
        clear_annex_text(db_conn, 2025, "other_info", username="t")


@pytest.fixture
def web(tmp_path, monkeypatch):
    """A TestClient over a file-backed database, auth disabled; returns (client, connect)."""
    from fastapi.testclient import TestClient

    from komptine.api import create_app
    from tests.dbtemplate import apply_schema

    db_file = tmp_path / "web.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    set_company(seed, {"name": "Exemple SRL", "legal_form": "app"}, username="t")
    seed.commit()
    seed.close()
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    monkeypatch.setattr("komptine.api.get_connection", _connect)
    monkeypatch.setattr("komptine.dashboard.get_connection", _connect)
    monkeypatch.setattr("komptine.db.get_connection", _connect)
    return TestClient(create_app()), _connect


def _selected(html: str, name: str) -> str:
    select = re.search(rf'<select name="{name}">(.*?)</select>', html, re.S).group(1)
    options = re.findall(r'<option value="([^"]*)"\s*(selected)?', select)
    chosen = [value for value, selected in options if selected]
    return chosen[0] if chosen else options[0][0]  # what a browser submits


def test_the_export_page_keeps_what_the_cli_recorded(web):
    """A legal form and a director's function recorded otherwise than the selects'
    values are shown and saved back as they are, never as the first option."""
    client, connect = web
    conn = connect()
    bnb.save_filing_data(
        conn, 2025, "identification", {**IDENTITY, "country": "BE", "legal_form": "SRL"}
    )
    free_text = "Administrateur-délégué à la gestion journalière"
    bnb.save_filing_data(conn, 2025, "2.1", {"directors": [{**MARIE, "function": free_text}]})
    conn.commit()
    conn.close()

    html = client.get("/dashboard/export?year=2025").text
    assert _selected(html, "legal_form") == "SRL"
    assert _selected(html, "dir_function") == free_text
    form = {"year": "2025", "schema": "micro", "legal_form": "SRL"}
    for field in ("street", "street_number", "postal_code", "city", "country", "court"):
        form[field] = IDENTITY[field].upper() if field == "country" else IDENTITY[field]
    form.update(deposit_date="2020-03-02", approval_date="2026-06-15")
    assert (
        client.post(
            "/dashboard/export/filing/identification", data=form, follow_redirects=False
        ).status_code
        == 303
    )
    directors_form = {"year": "2025", "schema": "micro"}
    directors_form.update({f"dir_{k}": v for k, v in {**MARIE, "function": free_text}.items()})
    assert (
        client.post(
            "/dashboard/export/filing/2.1", data=directors_form, follow_redirects=False
        ).status_code
        == 303
    )

    conn = connect()
    assert bnb.load_filing_data(conn, 2025, "identification")["legal_form"] == "SRL"
    stored = bnb.load_filing_data(conn, 2025, "2.1")["directors"]
    assert [d["function"] for d in stored] == [free_text]
    conn.close()
    refused = client.post(
        "/dashboard/export/filing/identification",
        data={**form, "legal_form": "m014"},  # an SA on a company without capital
        follow_redirects=False,
    )
    assert refused.status_code == 400 and "the 'app' model" in refused.text


def test_cli_identity_set_has_no_company_copies_and_set_text_clears(cli_conn, tmp_path):
    from komptine.cli import main

    refused = CliRunner().invoke(
        main, ["bnb", "identity", "set", "--year", "2025", "--name", "X", "--username", "a"]
    )
    assert refused.exit_code == 2 and "No such option" in refused.output
    rules = tmp_path / "rules.md"
    rules.write_text("Texte.\n", encoding="utf-8")
    _run("bnb", "set-text", "--year", "2025", "--section", "other_info", "--file", str(rules),
         "--username", "agent")  # fmt: skip
    out = _run("bnb", "set-text", "--year", "2025", "--section", "other_info", "--clear",
               "--username", "agent")  # fmt: skip
    assert "other_info cleared" in out
    both = CliRunner().invoke(
        main,
        ["bnb", "set-text", "--year", "2025", "--section", "other_info", "--clear",
         "--file", str(rules), "--username", "agent"],
    )  # fmt: skip
    assert both.exit_code != 0 and "either --file or --clear" in both.output


def test_card_payment_ibans_are_checked_stored_once_and_removable(db_conn):
    first, second = valid_iban(41), valid_iban(42)
    with pytest.raises(ValidationError, match="not a valid IBAN"):
        set_company(db_conn, {"card_payment_ibans": fake_iban(3)}, username="tester")
    with pytest.raises(ValidationError, match="at least one IBAN"):
        set_company(db_conn, {"card_payment_ibans": " , "}, username="tester")

    stored = f"{first},{second}"
    changed = set_company(
        db_conn, {"card_payment_ibans": f"{second.lower()}, {first[:4]} {first[4:]}"}, username="t"
    )
    assert changed == {"card_payment_ibans": (None, stored)}
    assert load_company(db_conn)["card_payment_ibans"] == stored
    assert set_company(db_conn, {"card_payment_ibans": f"{first},{second}"}, username="t") == {}

    assert set_company(db_conn, {"card_payment_ibans": None}, username="t") == {
        "card_payment_ibans": (stored, None)
    }
    db_conn.commit()
    assert load_company(db_conn)["card_payment_ibans"] is None
    assert _audit(db_conn, "company_info") == [
        ("t", "create", "card_payment_ibans"),
        ("t", "delete", "card_payment_ibans"),
    ]
    with pytest.raises(ValidationError, match="can be removed"):
        set_company(db_conn, {"name": None}, username="t")


def test_cli_card_payment_ibans(cli_conn):
    from komptine.cli import main

    iban = valid_iban(43)
    out = _run("company", "set", "--card-payment-ibans", iban, "--username", "agent")
    assert f"card_payment_ibans: — → {iban}" in out
    assert iban in _run("company", "show")
    both = CliRunner().invoke(
        main,
        ["company", "set", "--card-payment-ibans", iban, "--no-card-payment-ibans",
         "--username", "agent"],
    )  # fmt: skip
    assert both.exit_code != 0 and "contradict" in both.output
    out = _run("company", "set", "--no-card-payment-ibans", "--username", "agent")
    assert f"card_payment_ibans: {iban} → — (removed)" in out


@pytest.mark.parametrize("wrong", ["EVT-26", "EVT:26", "EVT 26", "ÉVT26", "E" * 21])
def test_a_ticket_document_prefix_that_is_not_letters_and_digits_is_refused(db_conn, wrong):
    with pytest.raises(ValidationError, match="ticket_document_prefix .*letters and digits"):
        set_company(db_conn, {"ticket_document_prefix": wrong}, username="t")


def test_the_ticket_document_prefix_is_recorded_audited_and_kept(db_conn):
    with pytest.raises(ValidationError, match="empty value"):
        set_company(db_conn, {"ticket_document_prefix": "  "}, username="t")
    assert set_company(db_conn, {"ticket_document_prefix": " EVT26 "}, username="t") == {
        "ticket_document_prefix": (None, "EVT26")
    }
    db_conn.commit()
    assert load_company(db_conn)["ticket_document_prefix"] == "EVT26"
    assert _audit(db_conn, "company_info") == [("t", "create", "ticket_document_prefix")]
    with pytest.raises(ValidationError, match="can be removed"):
        set_company(db_conn, {"ticket_document_prefix": None}, username="t")


def test_cli_ticket_document_prefix(cli_conn):
    out = _run("company", "set", "--ticket-document-prefix", "EVT26", "--username", "agent")
    assert "ticket_document_prefix: — → EVT26" in out
    assert "EVT26" in _run("company", "show")


# ---------------------------------------------------------------------------
# The company's own words, places and accounts (payout import, entity names, 281.50)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("wrong", "reason"),
    [
        ("package a", "WORDS=NATURE"),
        ("package a=", "WORDS=NATURE"),
        ("=accommodation", "WORDS=NATURE"),
        ("package=a=accommodation", "WORDS=NATURE"),
        ("package a=lodging", "access, accommodation or donation"),
        ("package a=activity", "a label without any of the words is an activity"),
        ("fa=accommodation", "3 characters"),
        ("package a=access, Package  A=donation", "twice"),
        (" , ", "WORDS=NATURE"),
    ],
)
def test_ticket_item_natures_that_cannot_be_read_are_refused(db_conn, wrong, reason):
    with pytest.raises(ValidationError, match=f"ticket_item_natures.*{reason}"):
        set_company(db_conn, {"ticket_item_natures": wrong}, username="t")


def test_ticket_item_natures_are_stored_in_one_spelling_audited_and_removable(db_conn):
    stored = "package a=accommodation,pass b=access"
    changed = set_company(
        db_conn,
        {"ticket_item_natures": " Pass  B = Access ,package a=accommodation, pass b=access"},
        username="t",
    )
    assert changed == {"ticket_item_natures": (None, stored)}
    assert set_company(db_conn, {"ticket_item_natures": stored}, username="t") == {}
    assert set_company(db_conn, {"ticket_item_natures": None}, username="t") == {
        "ticket_item_natures": (stored, None)
    }
    db_conn.commit()
    assert load_company(db_conn)["ticket_item_natures"] is None
    assert _audit(db_conn, "company_info") == [
        ("t", "create", "ticket_item_natures"),
        ("t", "delete", "ticket_item_natures"),
    ]


@pytest.mark.parametrize(("wrong", "reason"), [(" , ", "at least one"), ("X", "2 characters")])
def test_place_names_that_cannot_be_read_are_refused(db_conn, wrong, reason):
    with pytest.raises(ValidationError, match=f"place_names.*{reason}"):
        set_company(db_conn, {"place_names": wrong}, username="t")


def test_place_names_are_stored_in_one_spelling_audited_and_removable(db_conn):
    stored = "exempledorp,st.voorbeeld-l"
    changed = set_company(
        db_conn, {"place_names": "St.Voorbeeld-L,  Exempledorp ,exempledorp"}, username="t"
    )
    assert changed == {"place_names": (None, stored)}
    assert set_company(db_conn, {"place_names": stored}, username="t") == {}
    assert set_company(db_conn, {"place_names": None}, username="t") == {
        "place_names": (stored, None)
    }
    assert _audit(db_conn, "company_info") == [
        ("t", "create", "place_names"),
        ("t", "delete", "place_names"),
    ]


@pytest.mark.parametrize(
    ("key", "wrong", "reason"),
    [
        ("fiche_fee_accounts", "6131x", "account codes"),
        ("fiche_fee_accounts", " , ", "at least one"),
        ("fiche_fee_accounts", "613910,618200", "618200 is a fee account already"),
        ("fiche_fee_accounts", "603000", "603000 is a fee account already"),
        ("fiche_non_fee_accounts", "613910", "613910 is not a fee account"),
        ("fiche_non_fee_accounts", "6185,abc", "account codes"),
    ],
)
def test_fiche_accounts_that_cannot_be_read_are_refused(db_conn, key, wrong, reason):
    with pytest.raises(ValidationError, match=f"{key}.*{reason}"):
        set_company(db_conn, {key: wrong}, username="t")


def test_fiche_accounts_are_stored_in_one_spelling_audited_and_removable(db_conn):
    assert set_company(
        db_conn,
        {"fiche_fee_accounts": "613950, 613910,613910", "fiche_non_fee_accounts": " 6185 "},
        username="t",
    ) == {
        "fiche_fee_accounts": (None, "613910,613950"),
        "fiche_non_fee_accounts": (None, "6185"),
    }
    assert set_company(db_conn, {"fiche_non_fee_accounts": None}, username="t") == {
        "fiche_non_fee_accounts": ("6185", None)
    }
    db_conn.commit()
    assert load_company(db_conn)["fiche_fee_accounts"] == "613910,613950"
    assert _audit(db_conn, "company_info") == [
        ("t", "create", "fiche_fee_accounts"),
        ("t", "create", "fiche_non_fee_accounts"),
        ("t", "delete", "fiche_non_fee_accounts"),
    ]


@pytest.mark.parametrize(
    ("option", "value", "key", "stored"),
    [
        ("ticket-item-natures", "Package A=accommodation", "ticket_item_natures",
         "package a=accommodation"),
        ("place-names", "Exempledorp", "place_names", "exempledorp"),
        ("fiche-fee-accounts", "613910", "fiche_fee_accounts", "613910"),
        ("fiche-non-fee-accounts", "6185", "fiche_non_fee_accounts", "6185"),
    ],
)  # fmt: skip
def test_cli_records_and_removes_the_company_lists(cli_conn, option, value, key, stored):
    from komptine.cli import main

    out = _run("company", "set", f"--{option}", value, "--username", "agent")
    assert f"{key}: — → {stored}" in out
    assert stored in _run("company", "show")
    both = CliRunner().invoke(
        main, ["company", "set", f"--{option}", value, f"--no-{option}", "--username", "agent"]
    )
    assert both.exit_code != 0 and "contradict" in both.output
    out = _run("company", "set", f"--no-{option}", "--username", "agent")
    assert f"{key}: {stored} → — (removed)" in out
