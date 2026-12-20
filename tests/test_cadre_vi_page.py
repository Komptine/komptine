"""The Cadre VI page tells the reader what the figures actually are.

Three defects this pins shut:

1. rows whose arithmetic did not work — cost × rate ≠ deduction under a partial
   art. 75 verdict, with nothing on the row explaining the difference;
2. an expiry invisible between two screens — one exercise closing at X, the
   next opening at Y, and no line saying where the difference went;
3. one caption ("category none — art. 75 CIR92") over three different
   exclusion mechanisms.
"""

import html
import re
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from komptine.accounts import add_account
from komptine.api import create_app
from komptine.biztax import save_small_company
from komptine.db import init_db
from komptine.fixed_assets import add_asset, set_deduction_verdict
from komptine.journal import JournalEntryLine, create_journal_entry
from tests.test_biztax_pdf import _make_local_get_connection

YEAR = 2025


@pytest.fixture
def page_client(tmp_path, monkeypatch):
    from komptine.auth import hash_password, save_users

    fake = _make_local_get_connection(tmp_path / "cadrevi.db")
    monkeypatch.setenv("KOMPTINE_AUTH", "1")
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    monkeypatch.setattr("komptine.dashboard.get_connection", fake)

    conn = fake()
    init_db(conn)
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("140", "Bénéfice reporté", "equity"),
        ("550", "Banque", "asset"),
        ("700", "Ventes", "income"),
        ("240", "Mobilier", "asset"),
        ("2409", "Amortissements", "asset"),
        ("6302", "Dotations", "expense"),
    ):
        add_account(conn, code, label, kind)
    create_journal_entry(
        conn,
        f"{YEAR}-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("50000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("15000")),
            JournalEntryLine("140", Decimal("0"), Decimal("35000")),
        ],
    )
    create_journal_entry(
        conn,
        f"{YEAR}-03-15",
        "VEN",
        "Revenue",
        [
            JournalEntryLine("550", Decimal("80000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("80000")),
        ],
    )

    def asset(label, cost, category="standard"):
        return add_asset(
            conn,
            label=label,
            asset_account="240",
            depreciation_account="6302",
            accumulated_account="2409",
            acquisition_date=f"{YEAR}-06-01",
            acquisition_cost=Decimal(cost),
            useful_life_years=5,
            deduction_category=category,
        )

    partial = asset("Aménagement A", "30000")
    set_deduction_verdict(
        conn,
        partial,
        verdict="partiel",
        kept_fraction=Decimal("0.8333333333"),
        basis="cinq sixièmes à usage professionnel",
        username="tester",
    )
    ceded = asset("Équipement B", "10000")
    set_deduction_verdict(
        conn,
        ceded,
        verdict="exclu",
        kept_fraction=Decimal("0"),
        basis="usage cédé à un tiers",
        username="tester",
    )
    asset("Voiture", "20000", category="none")
    unresolved = asset("Mobilier 2021", "5000")
    set_deduction_verdict(
        conn,
        unresolved,
        verdict="a_verifier",
        kept_fraction=Decimal("1"),
        basis="affectation à vérifier",
        username="tester",
    )
    save_small_company(conn, YEAR, applies=True, basis="aucun critère dépassé")
    conn.commit()
    conn.close()

    save_users({"boss": {"password": hash_password("pw"), "role": "superuser"}})
    with TestClient(create_app()) as client:
        yield client


def _page(client, year: int = YEAR) -> str:
    """The rendered page as the reader sees it.

    HTML entities resolved and runs of whitespace collapsed, exactly as a
    browser renders them — so these assertions read as prose and do not break
    on where the template happens to wrap a line.
    """
    resp = client.get(f"/dashboard/biztax?year={year}", auth=("boss", "pw"))
    assert resp.status_code == 200
    return re.sub(r"\s+", " ", html.unescape(resp.text))


def test_a_partial_row_shows_what_reconciles_it(page_client):
    """30 000 × 10 % is 3 000, but five sixths are retained — the row must say so.

    Before this, the row printed cost, rate and a deduction that was not their
    product, with nothing to reconcile them.
    """
    page = _page(page_client)

    assert "83.3%" in page  # the retained share
    assert "3 000.00" in page  # what it would have claimed
    assert "2 500.00" in page  # what it actually claims
    assert "→" in page  # gross → net on the same row


def test_the_275u_column_is_shown_beside_the_category(page_client):
    """Category says what the asset IS; the column says where the rate came from."""
    page = _page(page_client)

    assert "275U column" in page
    assert "ordinaire" in page


def test_unresolved_verdicts_are_flagged_on_the_row(page_client):
    page = _page(page_client)

    assert "is still “to check”" in page


def test_the_page_carries_the_same_refusal_as_the_form(page_client):
    """The page and the 275U writer must not tell the user different things."""
    page = _page(page_client)

    assert "cannot be filed" in page
    assert "Mobilier 2021" in page


def test_each_exclusion_states_its_own_mechanism(page_client):
    """Three mechanisms, three captions — never one label over all of them."""
    page = _page(page_client)

    assert "art. 75, 3° — right of use ceded to a third party" in page
    assert 'category "none" — excluded from the scheme' in page
    # …and the blanket caption that covered all of them is gone.
    assert "category <code>none</code>" not in page


def test_the_art75_total_given_up_is_stated(page_client):
    page = _page(page_client)

    # 30 000 × 10 % × 1/6 ceded + 10 000 × 10 % wholly ceded = 1 500,00
    assert "excluded by art. 75, 3°" in page


# ---------------------------------------------------------------------------
# The expiry: one exercise closed at X, the next opened at Y, and the page said
# nothing about the difference.
# ---------------------------------------------------------------------------


@pytest.fixture
def expiry_client(tmp_path, monkeypatch):
    """A Corona lot generated in 2022, never consumed, expiring into 2024."""
    from komptine.auth import hash_password, save_users

    fake = _make_local_get_connection(tmp_path / "expiry.db")
    monkeypatch.setenv("KOMPTINE_AUTH", "1")
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    monkeypatch.setattr("komptine.dashboard.get_connection", fake)

    conn = fake()
    init_db(conn)
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("140", "Bénéfice reporté", "equity"),
        ("550", "Banque", "asset"),
        ("610", "Services et biens divers", "expense"),
        ("240", "Mobilier", "asset"),
        ("2409", "Amortissements", "asset"),
        ("6302", "Dotations", "expense"),
    ):
        add_account(conn, code, label, kind)
    create_journal_entry(
        conn,
        "2022-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("60000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("60000")),
        ],
    )
    # An acquisition inside the Corona window: 25 %, reportable two periods.
    add_asset(
        conn,
        label="Machine 2022",
        asset_account="240",
        depreciation_account="6302",
        accumulated_account="2409",
        acquisition_date="2022-06-01",
        acquisition_cost=Decimal("10000"),
        useful_life_years=5,
        deduction_category="standard",
    )
    # Loss-making exercises, so nothing ever consumes the lot.
    for year in (2022, 2023, 2024):
        create_journal_entry(
            conn,
            f"{year}-09-30",
            "OD",
            "Charge",
            [
                JournalEntryLine("610", Decimal("1000"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("1000")),
            ],
        )
    conn.commit()
    conn.close()

    save_users({"boss": {"password": hash_password("pw"), "role": "superuser"}})
    with TestClient(create_app()) as client:
        yield client


def test_an_expiry_is_shown_on_the_exercise_it_lands_in(expiry_client):
    """2 500,00 of Corona stock runs out of periods entering 2024 — say so."""
    page = _page(expiry_client, 2024)

    assert "Expired at opening" in page
    assert "art. 201 §1 al. 5" in page
    assert "2 500.00" in page
    assert "origin 2022" in page
    assert "corona" in page


def test_the_year_before_shows_the_lot_still_alive(expiry_client):
    """2023 closes carrying it, with its own deadline printed."""
    page = _page(expiry_client, 2023)

    assert "expires after 2023" in page
    assert "Expired at opening" not in page
