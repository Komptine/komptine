"""A file whose movements are all dated before the opening of the books is refused:
an import cannot be undone (open point 3).

The account is the IBAN of the public ISO 13616 examples (see ``tests/synthetic.py``).
"""

from __future__ import annotations

import csv
import sqlite3

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from komptine.api import create_app
from komptine.bank import import_bank_csv
from komptine.cli import main
from komptine.exceptions import ValidationError
from tests.dbtemplate import apply_schema

IBAN = "BE68539007547034"

_BNP_FIELDS = [
    "Volgnummer",
    "Uitvoeringsdatum",
    "Valutadatum",
    "Bedrag",
    "Valuta rekening",
    "Rekeningnummer",
    "Type verrichting",
    "Tegenpartij",
    "Naam van de tegenpartij",
    "Mededeling",
    "Details",
    "Status",
    "Reden van weigering",
]


def _bnp_csv(tmp_path, *days: str, name: str = "export.csv"):
    """A BNP Paribas Fortis CSV export with one movement on each day (DD/MM/YYYY), its
    sequence number made of its date so that two files never share a reference."""
    path = tmp_path / name
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=_BNP_FIELDS, delimiter=";")
        writer.writeheader()
        for on in days:
            writer.writerow(
                {
                    "Volgnummer": f"{on[6:]}-{on[3:5]}{on[:2]}",
                    "Uitvoeringsdatum": on,
                    "Valutadatum": on,
                    "Bedrag": "-100,00",
                    "Valuta rekening": "EUR",
                    "Rekeningnummer": IBAN,
                    "Type verrichting": "Overschrijving",
                    "Tegenpartij": "",
                    "Naam van de tegenpartij": "Alpha NV",
                    "Mededeling": "Invoice",
                    "Details": "",
                    "Status": "Aanvaard",
                    "Reden van weigering": "",
                }
            )
    return path


def _register_account(conn):
    conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES ('550', 'Bank', 'asset')"
    )
    conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, 'EUR', '550')",
        (IBAN,),
    )


def _open_books(conn, on="2025-01-01"):
    conn.execute(
        "INSERT INTO journal_entries (entry_date, journal_code, description)"
        " VALUES (?, 'OUV', 'Opening balance')",
        (on,),
    )


def _held(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM bank_transactions").fetchone()[0]


@pytest.fixture
def bank_db(db_conn):
    _register_account(db_conn)
    return db_conn


def test_a_file_wholly_before_the_opening_is_refused(bank_db, tmp_path):
    _open_books(bank_db)
    path = _bnp_csv(tmp_path, "03/03/2024", "31/12/2024")

    with pytest.raises(
        ValidationError, match="before the opening of the books on 2025-01-01"
    ) as no:
        import_bank_csv(bank_db, path, IBAN, "bnp")
    assert "(2, from 2024-03-03 to 2024-12-31)" in str(no.value)
    assert "--allow-before-opening" in str(no.value)
    assert _held(bank_db) == 0


def test_it_imports_on_the_humans_word(bank_db, tmp_path):
    _open_books(bank_db)
    path = _bnp_csv(tmp_path, "03/03/2024", "31/12/2024")

    assert import_bank_csv(bank_db, path, IBAN, "bnp", allow_before_opening=True).inserted == 2


def test_a_file_that_reaches_the_opening_imports(bank_db, tmp_path):
    """The first statement often starts in December: one movement from the opening day on
    is enough."""
    _open_books(bank_db)
    straddling = _bnp_csv(tmp_path, "30/12/2024", "02/01/2025")
    assert import_bank_csv(bank_db, straddling, IBAN, "bnp").inserted == 2

    opening_day = _bnp_csv(tmp_path, "01/01/2025", name="opening-day.csv")
    assert import_bank_csv(bank_db, opening_day, IBAN, "bnp").inserted == 1


def test_the_first_opening_entry_is_the_opening(bank_db, tmp_path):
    """A later year reopened on an OUV entry of its own does not move the books' opening."""
    _open_books(bank_db, "2024-01-01")
    _open_books(bank_db, "2026-01-01")
    path = _bnp_csv(tmp_path, "03/03/2025")
    assert import_bank_csv(bank_db, path, IBAN, "bnp").inserted == 1


def test_books_without_an_opening_entry_refuse_nothing(bank_db, tmp_path):
    """A company constituted in komptine has no earlier year: its capital deposit is often
    dated before the deed."""
    path = _bnp_csv(tmp_path, "03/03/2024")
    assert import_bank_csv(bank_db, path, IBAN, "bnp").inserted == 1


# ---------------------------------------------------------------------------
# CLI and API
# ---------------------------------------------------------------------------


@pytest.fixture
def connect(tmp_path, monkeypatch):
    """A file-backed database with the account registered and the books opened, as the CLI
    and the API open it."""
    for key in ("TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN", "R2_ENDPOINT_URL", "R2_BUCKET_NAME"):
        monkeypatch.delenv(key, raising=False)
    db_file = tmp_path / "books.db"

    def _connect(*_args, **_kwargs):
        # The API runs the import in a worker thread.
        conn = sqlite3.connect(
            str(db_file), detect_types=sqlite3.PARSE_DECLTYPES, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    _register_account(seed)
    _open_books(seed)
    seed.commit()
    seed.close()
    # komptine.db last: a module first imported by monkeypatch while komptine.db is already
    # patched would bind the fake at import, and "restore" the fake after the test.
    for target in (
        "komptine.api.get_connection",
        "komptine.dashboard.get_connection",
        "komptine.cli.get_connection",
        "komptine.db.get_connection",
    ):
        monkeypatch.setattr(target, _connect)
    return _connect


def test_the_cli_refuses_then_imports_with_the_flag(connect, tmp_path):
    path = _bnp_csv(tmp_path, "03/03/2024")
    args = ["import", "bank", str(path), "--bank-account", IBAN, "--format", "bnp"]

    refused = CliRunner().invoke(main, args)
    assert refused.exit_code == 1
    assert "before the opening of the books on 2025-01-01" in refused.output

    imported = CliRunner().invoke(main, [*args, "--allow-before-opening"])
    assert imported.exit_code == 0, imported.output
    assert "Bank import: 1 inserted" in imported.output


def test_the_api_refuses_then_imports_with_the_flag(connect, monkeypatch, tmp_path):
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    content = _bnp_csv(tmp_path, "03/03/2024").read_bytes()
    with TestClient(create_app()) as client:

        def post(**params):
            return client.post(
                "/bank/import",
                params={"bank_account": IBAN, "fmt": "bnp", **params},
                files={"file": ("export.csv", content)},
            )

        refused = post()
        assert refused.status_code == 400
        assert "before the opening of the books" in refused.text

        imported = post(allow_before_opening="true")
        assert imported.status_code == 200, imported.text
        assert imported.json()["inserted"] == 1
