"""Books for a natural person use their own identity, with no BNB model."""

import json
from contextlib import closing
from decimal import Decimal

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from komptine import accounts, company, journal
from komptine.cli import main
from komptine.db import get_connection
from komptine.exceptions import ValidationError
from tests.synthetic import valid_vat


@pytest.mark.parametrize(
    "name", ["PP", "pp", "EI", "Eenmanszaak", "personne physique", "sole-proprietor"]
)
def test_books_only_form_has_no_annual_accounts_code(name):
    assert company.legal_form_setting(name) == ("pp", None)


def _setup(tmp_path, monkeypatch, *options):
    from komptine.workspace import workspace

    args = [
        "setup",
        "alpha",
        "--workspaces",
        str(tmp_path),
        "--company-name",
        "Jean Exemple",
        "--legal-form",
        "PP",
        "--enterprise-number",
        valid_vat(7)[2:],
        *options,
    ]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert "books only" in result.output.lower()
    for key, value in workspace("alpha", tmp_path).environment().items():
        monkeypatch.setenv(key, value)


def test_setup_without_vat_and_owner_equity(tmp_path, monkeypatch):
    from komptine.reports import balance_sheet, profit_and_loss

    _setup(tmp_path, monkeypatch)
    with closing(get_connection()) as conn:
        settings = company.load_company(conn)
        assert settings["enterprise_number"] == valid_vat(7)[2:]
        assert settings["vat_number"] is None
        assert settings["legal_form_code"] is None
        assert company.is_sole_proprietor(conn) and not company.is_partnership(conn)
        assert "275F" not in company.missing_for_exports(settings)
        assert "SAF-T" in company.missing_for_exports(settings)
        assert accounts.get_account(conn, "109").account_type == "equity"
        assert accounts.seed_accounts(conn, accounts.BUNDLED_PCMN_CSV)[0] == 0

        def movement(*lines):
            journal.create_journal_entry(
                conn,
                "2025-03-20",
                "FIN",
                "Example",
                [
                    journal.JournalEntryLine(code, Decimal(dr), Decimal(cr))
                    for code, dr, cr in lines
                ],
            )

        movement(("550", "300", "0"), ("109", "0", "300"))
        movement(("109", "40", "0"), ("550", "0", "40"))
        movement(("611", "60", "0"), ("109", "20", "0"), ("550", "0", "80"))
        conn.commit()
        pnl = profit_and_loss(conn, "2025-01-01", "2025-12-31")
        assert pnl.net_result == -60
        bs = balance_sheet(conn, "2025-12-31")
        assert bs.total_assets == bs.total_liabilities_equity == 180
        assert (
            next(row.balance for row in bs.liabilities_equity if row.account_code == "109") == 240
        )
    result = CliRunner().invoke(
        main, ["report", "pnl", "--from", "2025-01-01", "--to", "2025-12-31"]
    )
    assert result.exit_code == 0, result.output
    assert "Net result" in result.output and "tax provision" not in result.output.lower()


def test_quarterly_vat_works_and_corporate_commands_refuse(tmp_path, monkeypatch):
    from komptine.vat_filing import filing_mode

    _setup(
        tmp_path,
        monkeypatch,
        "--vat-number",
        valid_vat(7),
        "--vat-regime",
        "quarterly",
        "--vat-start",
        "2025-Q1",
    )
    with closing(get_connection()) as conn:
        assert company.load_company(conn)["vat_number"] == valid_vat(7)
        assert filing_mode(conn).start_label == "2025-Q1"
    for command in (["bnb", "status"], ["export", "biztax-fill-sheet"], ["tax", "facts"]):
        result = CliRunner().invoke(main, [*command, "--year", "2025"])
        assert result.exit_code == 1 and "sole proprietor" in result.output, result.output


def test_open_books_may_correct_form_but_filed_275f_is_protected(db_conn):
    from komptine.form275f import mark_275f_filed

    company.set_company(db_conn, {"legal_form": "SNC"}, username="setup")
    company.set_company(db_conn, {"legal_form": "EI"}, username="setup")
    assert company.load_company(db_conn)["legal_form_code"] is None
    company.set_company(db_conn, {"legal_form": "SRL"}, username="setup")
    assert not company.is_sole_proprietor(db_conn)
    mark_275f_filed(db_conn, 2025)
    with pytest.raises(ValidationError, match="275F"):
        company.set_company(db_conn, {"legal_form": "PP"}, username="setup")
    assert company.load_company(db_conn)["legal_form"] == "app"


def test_setup_cannot_repurpose_an_existing_owner_code(db_conn):
    accounts.add_account(db_conn, "109", "Existing account", "liability")
    with pytest.raises(ValidationError, match="109"):
        company.set_company(db_conn, {"legal_form": "PP"}, username="setup")
    assert accounts.get_account(db_conn, "109").account_type == "liability"
    assert not company.is_sole_proprietor(db_conn)


@pytest.mark.parametrize("via_od_link", [False, True])
def test_form_correction_protects_a_booked_vat_write_off(db_conn, via_od_link):
    from komptine.vat import post_vat_write_off
    from tests.test_vat_write_off import EXPIRY, TODAY, _accounts, _book, _doc

    _accounts(db_conn)
    accounts.add_account(db_conn, "109", "Equity", "equity")
    _doc(db_conn, "expired", vat="210.00")
    if via_od_link:
        accounts.add_account(db_conn, "4400", "Suppliers", "liability")
        entry_id = journal.create_journal_entry(
            db_conn,
            "2022-05-10",
            "OD",
            "Unpaid mixed purchase",
            [
                journal.JournalEntryLine("613", Decimal("605.00"), Decimal("0")),
                journal.JournalEntryLine("109", Decimal("605.00"), Decimal("0")),
                journal.JournalEntryLine("4400", Decimal("0"), Decimal("1210.00")),
            ],
        )
        db_conn.execute(
            "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date)"
            " VALUES (?, 'expired', '1210.00', '2022-05-10')",
            (entry_id,),
        )
    else:
        _book(db_conn, "expired", [("613", "605.00"), ("109", "605.00")])
    post_vat_write_off(db_conn, EXPIRY, username="tester", basis="Expired", today=TODAY)
    with pytest.raises(ValidationError, match="write-off"):
        company.set_company(db_conn, {"legal_form": "PP"}, username="setup")
    assert not company.is_sole_proprietor(db_conn)


@pytest.mark.parametrize(
    ("via_od_link", "start_form", "target_form"),
    [
        (False, "PP", "SRL"),
        (True, "PP", "SRL"),
        (True, "SRL", "PP"),
    ],
)
def test_form_correction_cannot_change_private_vat_on_a_filed_return(
    db_conn, tmp_path, via_od_link, start_form, target_form
):
    from komptine.vat import import_submission
    from tests.test_vat_filing import Books, _paid

    books = Books(db_conn)
    company.set_company(
        db_conn,
        {"name": "Jean Exemple", "legal_form": start_form, "vat_number": valid_vat(7)},
        username="setup",
    )
    accounts.seed_accounts(db_conn, accounts.BUNDLED_PCMN_CSV)
    if accounts.get_account(db_conn, "109") is None:
        accounts.add_account(db_conn, "109", "Owner equity", "equity")
    doc = books.doc("purchase_invoice", [("0.21", "100", "21", "82")], entity=books.supplier)
    if via_od_link:
        accounts.add_account(db_conn, "4400", "Suppliers", "liability")
        entry_id = journal.create_journal_entry(
            db_conn,
            "2026-08-15",
            "OD",
            "Unpaid private purchase",
            [
                journal.JournalEntryLine("109", Decimal("121"), Decimal("0")),
                journal.JournalEntryLine("4400", Decimal("0"), Decimal("121")),
            ],
        )
        db_conn.execute(
            "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date)"
            " VALUES (?, ?, '121.00', '2026-08-15')",
            (entry_id, doc),
        )
    else:
        _paid(db_conn, 1, "2026-08-15", "109", "121", doc)
    filed = tmp_path / "example.json"
    filed.write_text(
        json.dumps(
            {
                "year": 2026,
                "period": 3,
                "period_type": "quarter",
                "submission_date": "2026-10-10",
                "grids": {"59": "0.00"},
            }
        ),
        encoding="utf-8",
    )
    import_submission(db_conn, filed, username="tester")
    with pytest.raises(ValidationError, match="VAT returns filed"):
        company.set_company(db_conn, {"legal_form": target_form}, username="setup")
    assert company.is_sole_proprietor(db_conn) == (start_form == "PP")


def test_form_correction_protects_invoice_dated_in_filed_quarter_with_later_link_vat_date(
    db_conn, monkeypatch
):
    """An August purchase linked with an October vat_date was already declared in Q3 on
    invoice-basis VAT filing: switching SRL -> PP must be refused so Q4 does not pick up
    a grid 61 clawback."""
    import datetime
    import importlib.util

    if importlib.util.find_spec("xmlschema") is None:
        monkeypatch.setattr("komptine.intervat.validate", lambda _xml, _schema: None)

    from komptine.vat_filing import (
        enable_vat_filing,
        export_return,
        prepare_return,
        record_filing,
    )
    from tests.test_vat_filing import Books

    books = Books(db_conn)
    company.set_company(
        db_conn,
        {
            "name": "Exemple SRL",
            "legal_form": "SRL",
            "vat_number": valid_vat(7),
            "vat_regime": "quarterly",
            "address_street": "Rue Exemple 1",
            "address_postal": "1000",
            "address_city": "Bruxelles",
            "address_country": "BE",
            "contact_email": "something@someserver.com",
            "contact_phone": "020000000",
        },
        username="setup",
    )
    accounts.seed_accounts(db_conn, accounts.BUNDLED_PCMN_CSV)
    accounts.add_account(db_conn, "109", "Owner equity", "equity")
    accounts.add_account(db_conn, "4400", "Suppliers", "liability")
    enable_vat_filing(db_conn, start="2026-Q3", basis="Test", username="tester")
    doc = books.doc(
        "purchase_invoice",
        [("0.21", "100", "21", "82")],
        entity=books.supplier,
        on="2026-08-15",
    )
    entry_id = journal.create_journal_entry(
        db_conn,
        "2026-10-05",
        "OD",
        "August invoice linked in October",
        [
            journal.JournalEntryLine("6100", Decimal("60.50"), Decimal("0")),
            journal.JournalEntryLine("109", Decimal("60.50"), Decimal("0")),
            journal.JournalEntryLine("4400", Decimal("0"), Decimal("121.00")),
        ],
    )
    db_conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date)"
        " VALUES (?, ?, '121.00', '2026-10-05')",
        (entry_id, doc),
    )
    assert prepare_return(db_conn, 2026, 3).grids["59"] == Decimal("21.00")
    now = datetime.date.today()
    _xml, exported = export_return(
        db_conn,
        2026,
        3,
        refund=False,
        client_listing_nihil=None,
        today=now,
        username="tester",
    )
    record_filing(
        db_conn,
        2026,
        3,
        xml_sha256=exported.xml_sha256,
        filed_on=now.isoformat(),
        reference=None,
        username="tester",
        today=now,
    )
    with pytest.raises(ValidationError, match="VAT returns filed"):
        company.set_company(db_conn, {"legal_form": "PP"}, username="setup")
    assert not company.is_sole_proprietor(db_conn)
    assert prepare_return(db_conn, 2026, 4).grids["61"] == Decimal("0")


def test_books_only_api(tmp_path, monkeypatch):
    from komptine.api import create_app
    from komptine.vehicles import add_vehicle

    _setup(tmp_path, monkeypatch)
    with closing(get_connection()) as conn:
        vehicle = add_vehicle(
            conn, description="Van", fuel_type="electric", acquisition_date="2025-03-20"
        )
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    with TestClient(create_app(), base_url="http://localhost") as client:
        for path in (
            "/bnb/status",
            "/bnb/debt-maturity",
            "/biztax/return",
            "/biztax/filing-data",
            "/biztax/fill-sheet",
            "/biztax/facts",
            "/tax-advice/2025",
            "/reports/dna",
            "/vehicles/dna",
            "/fiscal-periods/filing-status",
        ):
            result = client.get(path, params={"year": 2025})
            assert result.status_code == 400, (path, result.text)
            assert "sole proprietor" in result.json()["detail"], (path, result.text)
        report = client.get("/reports/pnl?from=2025-01-01&to=2025-12-31")
        assert report.status_code == 200
        assert report.json()["corporate_tax_applicable"] is False
        one = client.get(f"/vehicles/{vehicle}?year=2025").json()
        assert one["description"] == "Van" and "deductibility_pct" not in one
        assert "deductibility_pct" not in client.get("/vehicles?year=2025").json()[0]
        assert "sole_proprietors" in client.get("/guide").json()
