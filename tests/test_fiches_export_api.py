"""Tests for the fiches 281.50 / relevé 325.50 export endpoints (Export page).

Covers the two api.py endpoints backing the dashboard Export-page cards:

* ``GET /export/fiches.xml?year`` — Belcotax deposit XML; 409 + issue list on
  unresolved candidates or an incomplete filer envelope (never a partial file).
* ``GET /export/releve-325-50.xlsx?year`` — one-sheet 325.50 récap; 409 on
  unresolved candidates.

Both carry beneficiary PII and must be refused to the read-only
'fiscaliste' role (out of its auth.py allowlist + in-route 403), while
superuser/user succeed.
"""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from komptine.accounts import add_account
from komptine.api import create_app
from komptine.journal import JournalEntryLine, create_journal_entry
from tests.dbtemplate import apply_schema
from tests.synthetic import fake_vat

YEAR = 2024
#: The filing company's enterprise number (synthetic, tests/synthetic.py).
FILER_KBO = fake_vat(3).removeprefix("BE")


def _make_local_get_connection(db_file):
    """Return a get_connection replacement that opens a local SQLite file."""
    import sqlite3

    def _get_connection(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    return _get_connection


@pytest.fixture(autouse=True)
def _isolate_from_production(monkeypatch):
    """Prevent these tests from touching production Turso or R2."""
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    for key in (
        "TURSO_DATABASE_URL",
        "TURSO_AUTH_TOKEN",
        "R2_ENDPOINT_URL",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET_NAME",
    ):
        monkeypatch.delenv(key, raising=False)


_ACCOUNTS = [
    ("550000", "Banque EUR", "asset"),
    ("603000", "Sous-traitance", "expense"),
    ("613910", "Honoraires", "expense"),
    ("618200", "Honoraires consultants", "expense"),
]

_TX_SEQ = iter(range(1000, 100000))


def _tx(conn, date: str, amount: str, entity_id: int, account: str) -> int:
    """Insert a bank tx + its gross 2-line journal entry (EUR outflow)."""
    txid = next(_TX_SEQ)
    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
        "currency, entity_id, account_code, import_batch) "
        "VALUES (?, 'BE00 TEST', ?, ?, ?, 'EUR', ?, '550000', 'test')",
        (txid, date, date, amount, entity_id),
    )
    paid = -Decimal(amount)
    lines = [
        JournalEntryLine(account, paid, Decimal(0)),
        JournalEntryLine("550000", Decimal(0), paid),
    ]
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


def _seed_fiches_db(conn) -> None:
    """Company identity + two emittable fiches, one dispensed, one de-minimis."""
    apply_schema(conn)
    for code, label, typ in _ACCOUNTS:
        add_account(conn, code, label, typ)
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
        # The chart of these tests books fees on 613910 (company setting).
        ("fiche_fee_accounts", "613910"),
    ]:
        conn.execute("INSERT INTO company_info (key, value) VALUES (?, ?)", (key, value))

    for eid, name in [
        (1, "Alpha Consulting Ltd"),
        (2, "Exemple"),
        (3, "Dutch BV"),
        (4, "Tiny Ltd"),
    ]:
        conn.execute(
            "INSERT INTO entities (id, name, entity_type) VALUES (?, ?, 'supplier')", (eid, name)
        )
    _identity(
        conn,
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
        conn,
        2,
        is_individual=1,
        first_name="Jean",
        last_name="Exemple",
        address="2 Example Road",
        city="Sheffield",
        postcode="S1 1AA",
        nis_country_code=112,
    )
    _identity(conn, 3, dispense_override=1)  # human-confirmed dispense
    _tx(conn, f"{YEAR}-02-01", "-2000.25", 1, "613910")
    _tx(conn, f"{YEAR}-03-01", "-1000.10", 2, "618200")
    _tx(conn, f"{YEAR}-04-01", "-5000.00", 3, "613910")
    _tx(conn, f"{YEAR}-05-01", "-100.00", 4, "603000")  # below €250 de-minimis
    conn.commit()


@pytest.fixture
def fiches_env(tmp_path, monkeypatch):
    """(app, conn_factory) backed by a seeded on-disk SQLite DB (auth off)."""
    db_file = tmp_path / "fiches_export.db"
    fake = _make_local_get_connection(db_file)
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    monkeypatch.setattr("komptine.dashboard.get_connection", fake)

    conn = fake()
    _seed_fiches_db(conn)
    conn.close()
    return create_app(), fake


# ---------------------------------------------------------------------------
# Happy paths + 409 fail-closed behaviour
# ---------------------------------------------------------------------------


class TestFichesXmlEndpoint:
    def test_happy_path_valid_xml_and_filename(self, fiches_env):
        app, _ = fiches_env
        with TestClient(app) as c:
            r = c.get("/export/fiches.xml", params={"year": YEAR})
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/xml")
        assert f"Gamma_SA_281.50_{YEAR}_Belcotax.xml" in r.headers["content-disposition"]

        root = ET.fromstring(r.content)
        assert root.tag == "Verzendingen"
        verzending = root.find("Verzending")
        assert verzending.find("v0002_inkomstenjaar").text == str(YEAR)
        assert verzending.find("v0024_nationaalnr").text == FILER_KBO
        fiches = verzending.findall(".//Fiche28150")
        assert len(fiches) == 2  # Dutch BV dispensed, Tiny Ltd de-minimis
        names = [f.find("f2013_naam").text for f in fiches]
        assert names == ["Alpha Consulting Ltd", "Exemple"]  # amount DESC
        totals = [int(f.find("f50_2064_totaal").text) for f in fiches]
        assert totals == [200025, 100010]

    def test_409_on_unresolved_candidate(self, fiches_env):
        app, fake = fiches_env
        conn = fake()
        conn.execute(
            "INSERT INTO entities (id, name, entity_type) VALUES (9, 'Nameless Ltd', 'supplier')"
        )
        _tx(conn, f"{YEAR}-06-01", "-999.00", 9, "613910")
        conn.commit()
        conn.close()
        with TestClient(app) as c:
            r = c.get("/export/fiches.xml", params={"year": YEAR})
        assert r.status_code == 409
        issues = r.json()["detail"]["issues"]
        assert any("Nameless Ltd" in i for i in issues)

    def test_409_on_incomplete_filer_envelope(self, fiches_env):
        app, fake = fiches_env
        conn = fake()
        conn.execute("DELETE FROM company_info WHERE key IN ('contact_email', 'contact_phone')")
        conn.commit()
        conn.close()
        with TestClient(app) as c:
            r = c.get("/export/fiches.xml", params={"year": YEAR})
        assert r.status_code == 409
        issues = r.json()["detail"]["issues"]
        assert any("filer identification incomplete" in i for i in issues)
        assert any("email" in i and "phone" in i for i in issues)


class TestReleve32550Endpoint:
    def test_happy_path_sheet_content(self, fiches_env):
        app, _ = fiches_env
        with TestClient(app) as c:
            r = c.get("/export/releve-325-50.xlsx", params={"year": YEAR})
        assert r.status_code == 200
        assert f"Gamma_SA_releve_325.50_{YEAR}.xlsx" in r.headers["content-disposition"]

        wb = load_workbook(io.BytesIO(r.content))
        assert wb.sheetnames == ["Releve 325.50"]
        ws = wb.active
        assert [ws.cell(row=1, column=col).value for col in range(1, 10)] == [
            "N°",
            "Bénéficiaire",
            "Nature",
            "Adresse",
            "Pays (NIS)",
            "N° fiscal",
            "2.060 Commissions",
            "2.061 Honoraires",
            "Total",
        ]
        # Row 2: Alpha (larger amount first), a company, all-2061 convention.
        assert ws.cell(row=2, column=1).value == 1
        assert ws.cell(row=2, column=2).value == "Alpha Consulting Ltd"
        assert ws.cell(row=2, column=3).value == "Société"
        assert ws.cell(row=2, column=4).value == "1 Example Street, EC1A 1AA London"
        assert ws.cell(row=2, column=5).value == "112 (GB)"
        assert ws.cell(row=2, column=6).value == "GB999 9999 99"
        assert Decimal(str(ws.cell(row=2, column=7).value)) == Decimal("0.00")
        assert Decimal(str(ws.cell(row=2, column=8).value)) == Decimal("2000.25")
        # Row 3: individual → "surname firstname".
        assert ws.cell(row=3, column=2).value == "Exemple Jean"
        assert ws.cell(row=3, column=3).value == "Personne physique"
        # TOTAL row.
        assert ws.cell(row=4, column=2).value == "TOTAL"
        assert Decimal(str(ws.cell(row=4, column=9).value)) == Decimal("3000.35")
        # Dispensed + below-threshold sections follow.
        col_a = [ws.cell(row=r, column=1).value for r in range(1, ws.max_row + 1)]
        col_b = [ws.cell(row=r, column=2).value for r in range(1, ws.max_row + 1)]
        assert "Dispensés (art. 57 al. 3 CIR92)" in col_a
        assert "Sous le seuil (250 € / net ≤ 0)" in col_a
        assert "Dutch BV" in col_b
        assert "Tiny Ltd" in col_b
        disp_row = col_b.index("Dutch BV") + 1
        assert ws.cell(row=disp_row, column=6).value == "dispense_override = 1 (human-confirmed)"

    def test_409_on_unresolved_candidate(self, fiches_env):
        app, fake = fiches_env
        conn = fake()
        conn.execute(
            "INSERT INTO entities (id, name, entity_type) VALUES (9, 'Nameless Ltd', 'supplier')"
        )
        _tx(conn, f"{YEAR}-06-01", "-999.00", 9, "613910")
        conn.commit()
        conn.close()
        with TestClient(app) as c:
            r = c.get("/export/releve-325-50.xlsx", params={"year": YEAR})
        assert r.status_code == 409
        assert any("Nameless Ltd" in i for i in r.json()["detail"]["issues"])


# ---------------------------------------------------------------------------
# Role gating — beneficiary PII is refused to the fiscaliste
# ---------------------------------------------------------------------------

_PII_EXPORT_PATHS = ("/export/fiches.xml", "/export/releve-325-50.xlsx")


class TestFichesExportRoleGating:
    """Both PII exports: 403 for the fiscaliste; 200 for user and superuser."""

    @pytest.fixture
    def role_env(self, tmp_path, monkeypatch):
        from komptine.auth import hash_password, save_users

        db_file = tmp_path / "fiches_roles.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        _seed_fiches_db(conn)
        conn.close()

        save_users(
            {
                "lawyer": {"password": hash_password("pw"), "role": "fiscaliste"},
                "clerk": {"password": hash_password("pw"), "role": "user"},
                "boss": {"password": hash_password("pw"), "role": "superuser"},
            }
        )
        return create_app()

    def test_fiscaliste_denied_both_exports(self, role_env):
        with TestClient(role_env) as c:
            for path in _PII_EXPORT_PATHS:
                r = c.get(path, params={"year": YEAR}, auth=("lawyer", "pw"))
                assert r.status_code == 403, f"fiscaliste must be denied {path}"

    def test_user_and_superuser_allowed(self, role_env):
        with TestClient(role_env) as c:
            for user in ("clerk", "boss"):
                for path in _PII_EXPORT_PATHS:
                    r = c.get(path, params={"year": YEAR}, auth=(user, "pw"))
                    assert r.status_code == 200, f"{user} must reach {path}"

    def test_409_when_year_already_filed(self, fiches_env):
        """The deposit endpoint refuses an income year already marked filed."""
        app, fake = fiches_env
        conn = fake()
        from komptine.fiches import mark_fiches_filed

        mark_fiches_filed(conn, YEAR, reference="BOW-REF-GUARD")
        conn.commit()
        conn.close()
        with TestClient(app) as c:
            r = c.get("/export/fiches.xml", params={"year": YEAR})
        assert r.status_code == 409
        issues = r.json()["detail"]["issues"]
        assert any("already marked filed" in i for i in issues)
