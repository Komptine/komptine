"""Routes that answered 500, and a flag that was always true.

- ``GET /positions/{id}`` imported a function that never existed.
- ``POST /journal/recalculate-vat`` read a field ``RecalcResult`` lacks, after its
  real run had already deleted, rebooked and committed.
- ``has_file`` read ``file_key is not None``, but ``file_key`` is ``NOT NULL DEFAULT ''``.
- ``POST /auth/tokens`` let ``issue_token``'s ``ValueError`` through.
- ``/dashboard/vat/grid-detail`` without ``period`` raised a ``KeyError``.

Later, the same kind:

- ``/dashboard/vat/detail`` read ``?period=Q1`` with ``int()``, and both VAT detail pages
  passed a quarter outside 1–4 or a month outside 1–12 down to the date arithmetic
  (``KeyError``, ``IllegalMonthError``); an unknown ``period_type`` was read as a month.
- ``/dashboard/biztax`` and its fill sheet let ``biztax``'s « nothing to compute yet »
  ``ValueError`` through on a new company's books, before its first journal entry.
- ``/dashboard/year-end`` computed the year after and the year before « All years », which
  Bank, Documents and By contact hand to every page of the menu (``TypeError``).
"""

from __future__ import annotations

import html
import re
import sqlite3
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from komptine.auth import hash_password, save_users
from tests.dbtemplate import apply_schema


@pytest.fixture
def connect(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
    save_users({"boss": {"password": hash_password("pw"), "role": "superuser"}})
    db_file = tmp_path / "books.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    seed.execute("INSERT INTO company_info (key, value) VALUES ('name', 'Exemple SRL')")
    seed.commit()
    seed.close()
    for target in (
        "komptine.api.get_connection",
        "komptine.dashboard.get_connection",
        "komptine.db.get_connection",
    ):
        monkeypatch.setattr(target, _connect)
    return _connect


@pytest.fixture
def client(connect, monkeypatch):
    from komptine.api import create_app

    monkeypatch.setenv("KOMPTINE_AUTH", "1")
    with TestClient(create_app()) as c:
        yield c


BOSS = ("boss", "pw")


def test_a_position_is_read_with_its_latest_valuation(client, connect):
    from komptine.fx import set_rate
    from komptine.positions import create_position

    conn = connect()
    conn.execute("INSERT INTO accounts (code, label, account_type) VALUES ('5101', 'P', 'asset')")
    set_rate(conn, "USD", "EUR", "2025-12-31", Decimal("0.90"))
    pid = create_position(
        conn, "5101", "USD", "2025-03-01", Decimal("100"), Decimal("0.95"), "impairment_only"
    )
    conn.commit()
    conn.close()

    response = client.get(f"/positions/{pid}", auth=BOSS)

    assert response.status_code == 200, response.text
    valuation = response.json()["latest_valuation"]
    assert (valuation["carrying_eur"], valuation["impairment_eur"]) == ("90.00", "5.00")


def test_the_vat_recalculation_answers_with_its_details(client, connect):
    conn = connect()
    for code, kind in (("550", "asset"), ("6110", "expense"), ("411", "asset")):
        conn.execute(
            "INSERT INTO accounts (code, label, account_type) VALUES (?, ?, ?)", (code, code, kind)
        )
    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
        "bank_ref, import_batch, account_code) "
        "VALUES (1, 'BE', '2025-02-10', '2025-02-10', '-121.00', 'r1', 'b', '550')"
    )
    conn.execute(
        "INSERT INTO journal_entries (id, entry_date, journal_code, description, "
        "bank_transaction_id) VALUES (1, '2025-02-10', 'ACH', 'Ancienne écriture', 1)"
    )
    for account, debit, credit in (
        ("6110", "100.00", "0"),
        ("411", "21.00", "0"),
        ("550", "0", "121.00"),
    ):
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (1, ?, ?, ?)",
            (account, debit, credit),
        )
    conn.commit()
    conn.close()

    response = client.post("/journal/recalculate-vat?dry_run=true", auth=BOSS)

    assert response.status_code == 200, response.text
    assert response.json()["details"] == [
        {"old_entry_id": 1, "new_entry_id": 0, "bank_tx_id": 1, "had_document": False}
    ]


def test_has_file_says_whether_a_file_is_stored(client, connect):
    conn = connect()
    for doc_id, file_key in (("a" * 32, ""), ("b" * 32, "b" * 32)):
        conn.execute(
            "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            "source_file, file_key) VALUES (?, ?, 'purchase_invoice', 'Alpha NV', ?, "
            "'2025-03-01', '100.00', '0', '100.00', 'x.pdf', ?)",
            (doc_id, f"ch-{doc_id}", doc_id[:4], file_key),
        )
    conn.commit()
    conn.close()

    assert client.get(f"/documents/{'a' * 32}", auth=BOSS).json()["has_file"] is False
    assert client.get(f"/documents/{'b' * 32}", auth=BOSS).json()["has_file"] is True
    listed = {d["id"]: d["has_file"] for d in client.get("/documents", auth=BOSS).json()}
    assert listed == {"a" * 32: False, "b" * 32: True}


def test_a_token_with_a_blank_label_is_a_400(client):
    response = client.post("/auth/tokens", json={"label": "  "}, auth=BOSS)
    assert response.status_code == 400, response.text


def test_a_token_for_an_unknown_owner_is_a_400(client):
    response = client.post(
        "/auth/tokens", json={"username": "nobody", "label": "script"}, auth=BOSS
    )
    assert response.status_code == 400, response.text


@pytest.mark.parametrize("suffix", ["", ".xlsx"])
def test_a_grid_detail_without_its_period_is_a_400(client, suffix):
    response = client.get(f"/dashboard/vat/grid-detail{suffix}?year=2025&grid=59", auth=BOSS)
    assert response.status_code == 400, response.text


@pytest.mark.parametrize(
    "query",
    [
        "year=2025&period=Q1",
        "year=twenty&period=1",
        "year=all&period=1",
        "year=2025&period=5",
        "year=2025&period=0",
        "year=2025&period=13&period_type=month",
        "year=2025&period=1&period_type=week",
    ],
)
def test_the_vat_detail_page_refuses_a_period_it_cannot_read(client, query):
    response = client.get(f"/dashboard/vat/detail?{query}", auth=BOSS)
    assert response.status_code == 400, response.text
    assert "period" in response.json()["detail"]


@pytest.mark.parametrize(
    "query", ["year=2025&period=1", "year=2025&period=4", "year=2025&period=12&period_type=month"]
)
def test_the_vat_detail_page_still_shows_a_quarter_or_a_month(client, query):
    assert client.get(f"/dashboard/vat/detail?{query}", auth=BOSS).status_code == 200


@pytest.mark.parametrize("suffix", ["", ".xlsx"])
@pytest.mark.parametrize(
    "query", ["year=2025&period=5&grid=54", "year=2025&period=13&period_type=month&grid=54"]
)
def test_a_grid_detail_of_a_period_out_of_range_is_a_400(client, suffix, query):
    response = client.get(f"/dashboard/vat/grid-detail{suffix}?{query}", auth=BOSS)
    assert response.status_code == 400, response.text
    assert "period" in response.json()["detail"]


def test_the_biztax_page_of_empty_books_says_there_is_nothing_to_compute(client):
    response = client.get("/dashboard/biztax?year=2025", auth=BOSS)
    assert response.status_code == 200, response.text
    assert "The books hold no journal entry up to 2025: nothing to compute yet." in response.text


def test_the_biztax_page_of_empty_books_says_it_in_the_page_s_language(client):
    client.cookies.set("komptine_lang", "fr")
    response = client.get("/dashboard/biztax?year=2025", auth=BOSS)
    assert response.status_code == 200, response.text
    page = html.unescape(response.text)
    assert "La comptabilité ne contient aucune écriture jusqu'en 2025" in page


def test_the_fill_sheet_of_empty_books_sends_to_the_biztax_page(client):
    response = client.get(
        "/dashboard/biztax/fill-sheet?year=2025", auth=BOSS, follow_redirects=False
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/dashboard/biztax?year=2025"


@pytest.fixture
def two_years_of_books(connect):
    """A bank cost in 2024 and another in 2025."""
    from komptine.journal import JournalEntryLine, create_journal_entry

    conn = connect()
    conn.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES "
        "('5500', 'Bank', 'asset'), ('6130', 'Fees', 'expense')"
    )
    for day in ("2024-05-02", "2025-03-03"):
        create_journal_entry(
            conn,
            day,
            "FIN",
            "Bank: fees",
            [
                JournalEntryLine("6130", Decimal("10.00"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("10.00")),
            ],
        )
    conn.commit()
    conn.close()


def test_the_year_end_page_with_all_years_opens_on_the_latest(client, two_years_of_books):
    response = client.get("/dashboard/year-end?year=all", auth=BOSS)
    assert response.status_code == 200, response.text
    assert response.context["year"] == 2025
    # The page's script posts the year it shows: a number, never « all ».
    assert "{year: 2025," in response.text
    assert "year: all" not in response.text


@pytest.mark.parametrize("page", ["bank", "documents", "entities"])
def test_every_page_of_the_menu_opens_with_all_years(client, two_years_of_books, page):
    shown = client.get(f"/dashboard/{page}?year=all", auth=BOSS)
    assert shown.status_code == 200, shown.text
    links = {
        html.unescape(link)
        for link in re.findall(r'href="(/dashboard/[^"#]*)"', shown.text)
        if "year=all" in link
    }
    assert "/dashboard/year-end?year=all" in links
    answers = {link: client.get(link, auth=BOSS).status_code for link in sorted(links)}
    assert {link for link, status in answers.items() if status != 200} == set()
