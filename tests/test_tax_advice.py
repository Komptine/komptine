"""The tax advice: ``komptine tax facts`` and the published « Conseil fiscal » page."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import pytest
from click.testing import CliRunner

from komptine.accounts import add_account
from komptine.biztax import (
    compute_tax_return,
    save_biztax_filing_data,
    save_linked_companies,
    save_sme_rate,
)
from komptine.biztax_fillsheet import compute_fill_sheet
from komptine.cli import main
from komptine.db import get_memory_connection, init_db
from komptine.exceptions import ValidationError
from komptine.fixed_assets import add_asset
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.tax_advice import (
    MAX_ADVICE_CHARS,
    NoBooksError,
    facts_text,
    load_advice,
    publish_advice,
    render_advice,
    tax_facts,
)
from tests.dbtemplate import apply_schema
from tests.synthetic import fake_vat

ADVICE = """# Conseil fiscal 2025

## En bref

- La rémunération du dirigeant (30.000,00 €) est sous le seuil de 45.000 €.

| Poste | Montant |
|---|---|
| Impôt | 24.827,50 |

<script>alert(1)</script>
"""

#: The in-route refusal's answer, distinct from the middleware's « You do not have access ».
REFUSED = "Réservé aux utilisateurs comptables."  # the API's refusal
# The dashboard's is in the reader's language, English by default.
REFUSED_EN = "Accounting users only."


def _books(conn) -> None:
    """A synthetic SRL: 150,000 of sales, 30,000 paid to its director, a restaurant bill."""
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("141", "Bénéfice reporté", "equity"),
        ("550", "Banque", "asset"),
        ("700", "Ventes", "income"),
        ("6130", "Restaurant", "expense"),
        ("6185", "Rémunérations des dirigeants", "expense"),
    ):
        add_account(conn, code, label, kind)

    def entry(on, journal, text, debit, credit, amount):
        create_journal_entry(
            conn,
            on,
            journal,
            text,
            [
                JournalEntryLine(debit, Decimal(amount), Decimal("0")),
                JournalEntryLine(credit, Decimal("0"), Decimal(amount)),
            ],
        )

    create_journal_entry(
        conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("20000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("18600")),
            JournalEntryLine("141", Decimal("0"), Decimal("1400")),
        ],
    )
    entry("2025-03-01", "VEN", "Sales", "550", "700", "150000")
    entry("2025-06-30", "FIN", "Director", "6185", "550", "30000")
    entry("2025-09-15", "FIN", "Restaurant", "6130", "550", "1000")
    save_sme_rate(conn, 2025, applies=True, basis="art. 215 al. 3 — conditions checked")
    conn.commit()


@pytest.fixture
def books(db_conn):
    _books(db_conn)
    return db_conn


def test_tax_facts_gathers_the_figures_of_the_exercise(books):
    facts = tax_facts(books, 2025, linked_conn=None)

    assert facts["format"] == "komptine-tax-facts/1"
    assert facts["exercise"]["from"] == "2025-01-01"
    assert facts["exercise"]["assessment_year"] == 2026
    assert (facts["final"], facts["blockers"]) == (True, [])
    assert facts["accounts"]["turnover"] == "150000.00"
    assert facts["accounts"]["result_before_tax"] == "119000.00"
    assert facts["director_remuneration"] == {
        "account": "6185",
        "amount": "30000.00",
        "threshold": "45000.00",
        "minimum": "45000.00",
        "minimum_confirmed": True,
        "shortfall": "15000.00",
        "condition_met": False,
        "applies": True,
        "period_index": None,
    }
    restaurant = next(r for r in facts["non_deductible_expenses"]["rows"] if r["account"] == "6130")
    assert (restaurant["expense"], restaurant["non_deductible"]) == ("1000.00", "310.00")
    equity = facts["accounts"]["equity"]
    assert equity["capital"] == "18600.00"
    assert Decimal(equity["total"]) == Decimal(equity["capital"]) + Decimal(
        equity["result_carried_forward"]
    )
    assert facts["corporate_tax"]["reduced_rate_applied"] is True
    assert facts["corporate_tax"]["reduced_rate_decision"] is True
    assert facts["advance_payments"]["paid"] == ["0.00", "0.00", "0.00", "0.00"]


def test_tax_facts_are_the_figures_of_the_return(books):
    facts = tax_facts(books, 2025, linked_conn=None)
    fiscal = compute_tax_return(books, 2025).fiscal_tax

    cent = Decimal("0.01")
    assert facts["corporate_tax"]["taxable_base"] == str(fiscal.taxable_base.quantize(cent))
    assert facts["corporate_tax"]["tax"] == str(fiscal.computed_total.quantize(cent))
    assert facts["corporate_tax"]["total_due"] == str(fiscal.total_with_majoration.quantize(cent))
    # The provision in the accounts is the same tax.
    assert facts["accounts"]["tax"] == facts["corporate_tax"]["total_due"]


def test_tax_facts_serialise_and_read_as_text(books):
    facts = tax_facts(books, 2025, linked_conn=None)

    assert json.loads(json.dumps(facts)) == facts
    text = facts_text(facts)
    assert "director_remuneration:\n  account: 6185\n" in text
    assert "  condition_met: False\n" in text
    assert not text.startswith("NOT FINAL")


def test_a_return_with_a_blocker_is_not_final(books):
    """A figure the fill sheet cannot place keeps the facts from reading as final."""
    save_biztax_filing_data(books, 2025, "IX", {"cotisation_distincte": "1500"})
    save_biztax_filing_data(books, 2025, "XI", {"precompte_mobilier": "800"})

    facts = tax_facts(books, 2025, linked_conn=None)

    assert facts["final"] is False
    assert facts["blockers"] == list(compute_fill_sheet(books, 2025).blockers)
    assert [b.split(" saisi")[0] for b in facts["blockers"]] == ["Cadre IX", "Cadre XI"]
    assert facts_text(facts).startswith("NOT FINAL: the BizTax fill sheet has 2 blocker(s)")


@pytest.mark.parametrize("year", [2019, 2027], ids=["before-the-books", "not-booked-yet"])
def test_a_year_without_books_is_refused(books, year):
    """Zeros everywhere would read as « no tax due, remuneration condition met »."""
    with pytest.raises(NoBooksError, match=f"no journal entry in the exercise {year}"):
        tax_facts(books, year, linked_conn=None)


def _expiring_books() -> sqlite3.Connection:
    """A machine bought in 2022 at the corona rate, then three loss years: its 2,500 of
    investment deduction can be carried to 2023 only, and is lost in 2024."""
    conn = get_memory_connection()
    init_db(conn)
    for code, label, kind in (
        ("100", "Capital", "equity"),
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
    return conn


def test_investment_deduction_lots_say_when_they_expire():
    """An expiry is reported, never silently subtracted."""
    conn = _expiring_books()
    lot = {
        "origin_year": 2022,
        "column": "ordinaire",
        "regime": "corona",
        "amount": "2500.00",
        "last_year": 2023,
        "rule": "art. 201 §1 al. 5 CIR92",
    }
    try:
        y2022 = tax_facts(conn, 2022, linked_conn=None)
        y2023 = tax_facts(conn, 2023, linked_conn=None)
        y2024 = tax_facts(conn, 2024, linked_conn=None)
    finally:
        conn.close()

    assert y2022["investment_deduction"]["lots"]["carried_out"] == [lot]
    assert (
        "investment deduction: 2500.00 carried out from 2022 (corona) can be deducted until"
        " 2023 only (art. 201 §1 al. 5 CIR92)"
    ) in y2022["warnings"]

    deduction = y2023["investment_deduction"]
    assert (deduction["carried_in"], deduction["expired"]) == ("2500.00", "0.00")
    assert deduction["lots"]["carried_in"] == deduction["lots"]["carried_out"] == [lot]
    assert (
        "investment deduction: 2500.00 carried out from 2022 (corona) could be deducted until"
        " 2023 only: it is lost (art. 201 §1 al. 5 CIR92)"
    ) in y2023["warnings"]

    deduction = y2024["investment_deduction"]
    assert (deduction["carried_in"], deduction["expired"]) == ("0.00", "2500.00")
    assert deduction["lots"]["expired"] == [lot]
    assert deduction["lots"]["carried_out"] == []
    assert (
        "investment deduction: 2500.00 from 2022 (corona) expired — its last year was 2023"
        " (art. 201 §1 al. 5 CIR92)"
    ) in y2024["warnings"]


def test_an_asset_rate_reads_as_the_percentage_it_was_computed_at():
    """The register's rate is already a percentage: 25 % of 10,000 is the 2,500 deducted."""
    conn = _expiring_books()
    try:
        facts = tax_facts(conn, 2022, linked_conn=None)
    finally:
        conn.close()

    (machine,) = facts["investment_deduction"]["assets"]
    assert (machine["cost"], machine["rate_pct"], machine["deduction"]) == (
        "10000.00",
        "25.00",
        "2500.00",
    )
    assert "cost=10000.00, category=standard, rate_pct=25.00, deduction=2500.00\n" in facts_text(
        facts
    )


def test_publish_replaces_the_advice_and_keeps_the_earlier_text_in_the_audit(db_conn):
    publish_advice(db_conn, 2025, "First draft", username="agent")
    published = publish_advice(db_conn, 2025, "  Final advice\n", username="jean")
    db_conn.commit()

    assert (published.content, published.published_by) == ("Final advice", "jean")
    assert load_advice(db_conn, 2025).content == "Final advice"
    assert load_advice(db_conn, 2024) is None
    rows = db_conn.execute(
        "SELECT username, changes FROM audit_log WHERE entity_type = 'tax_advice' ORDER BY id"
    ).fetchall()
    assert [r["username"] for r in rows] == ["agent", "jean"]
    assert json.loads(rows[1]["changes"])["content"] == {
        "old": "First draft",
        "new": "Final advice",
    }


@pytest.mark.parametrize(
    ("content", "username", "message"),
    [
        ("  \n", "agent", "is empty"),
        ("Advice", " ", "needs a username"),
        ("x" * (MAX_ADVICE_CHARS + 1), "agent", "at most"),
    ],
    ids=["empty", "unsigned", "too-long"],
)
def test_publish_refuses(db_conn, content, username, message):
    with pytest.raises(ValidationError, match=message):
        publish_advice(db_conn, 2025, content, username=username)


def test_the_advice_renders_as_html_without_running_any():
    html = render_advice(ADVICE)

    assert "<h2>En bref</h2>" in html
    assert "<td>24.827,50</td>" in html
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_nothing_in_the_advice_loads_by_itself():
    """An image is a link showing its address; a protocol-relative address stays text."""
    html = render_advice(
        "![impôt](https://evil.example/p.png?d=24827)\n\n![](https://evil.example/q.png)\n\n"
        "![t](//evil.example/r.png) [x](//evil.example/phish) [SPF](https://ok.example/a)"
    )

    assert "<img" not in html
    assert (
        '<a href="https://evil.example/p.png?d=24827" rel="noopener noreferrer">'
        "impôt (https://evil.example/p.png?d=24827)</a>"
    ) in html
    assert (
        '<a href="https://evil.example/q.png" rel="noopener noreferrer">'
        "https://evil.example/q.png</a>"
    ) in html
    assert 'href="//' not in html
    assert "![t](//evil.example/r.png) [x](//evil.example/phish)" in html
    assert '<a href="https://ok.example/a">SPF</a>' in html


# ---------------------------------------------------------------------------
# CLI, dashboard and API
# ---------------------------------------------------------------------------

LINKED_VAT = fake_vat(3)
LINKED = f"{LINKED_VAT[2:6]}.{LINKED_VAT[6:9]}.{LINKED_VAT[9:]}"


class _Remote(sqlite3.Connection):
    """The linked company's database, as ``intercompany.get_intercompany_connection``."""

    def _close_real(self) -> None:
        self.close()


def _linked_company() -> _Remote:
    remote = sqlite3.connect(":memory:", factory=_Remote)
    remote.row_factory = sqlite3.Row
    init_db(remote)
    for key, value in (("name", "Beta SRL"), ("vat_number", LINKED_VAT)):
        remote.execute("INSERT INTO company_info (key, value) VALUES (?, ?)", (key, value))
    for code, label, kind in (("100", "Capital", "equity"), ("550", "Banque", "asset")):
        add_account(remote, code, label, kind)
    create_journal_entry(
        remote,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("400"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("400")),
        ],
    )
    remote.commit()
    return remote


@pytest.fixture
def app_db(tmp_path, monkeypatch):
    """A file-backed database with the books, users of each role, and auth on."""
    from komptine.auth import hash_password, save_users

    db_file = tmp_path / "books.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(
            str(db_file), detect_types=sqlite3.PARSE_DECLTYPES, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    _books(seed)
    seed.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('name', 'Alpha NV')")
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
    monkeypatch.setenv("KOMPTINE_AUTH", "1")
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
    save_users(
        {
            "boss": {"password": hash_password("pw"), "role": "superuser"},
            "clerk": {"password": hash_password("pw"), "role": "user"},
            "lawyer": {"password": hash_password("pw"), "role": "fiscaliste"},
        }
    )
    return _connect


@pytest.fixture
def client(app_db):
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def in_route_only(monkeypatch):
    """The middleware's role allowlists and API role matrix out of the way: only
    the routes' own gates remain.

    Without this, a test of a read-only role could pass on the middleware's 403 alone and
    never see whether the route itself refuses (both must refuse).
    """
    monkeypatch.setattr("komptine.auth.is_dashboard_allowed", lambda path, user: True)
    monkeypatch.setattr("komptine.auth.is_api_allowed", lambda method, template, user: True)


def test_cli_facts_publish_and_show(app_db, tmp_path):
    runner = CliRunner()
    facts = runner.invoke(main, ["tax", "facts", "--year", "2025", "--json"])
    assert facts.exit_code == 0, facts.output
    assert json.loads(facts.output)["director_remuneration"]["shortfall"] == "15000.00"

    text = runner.invoke(main, ["tax", "facts", "--year", "2025"])
    assert "corporate_tax:" in text.output

    refused = runner.invoke(main, ["tax", "facts", "--year", "2027"])
    assert refused.exit_code != 0
    assert "no journal entry in the exercise 2027" in refused.output

    path = tmp_path / "conseil-fiscal-2025.md"
    path.write_text(ADVICE, encoding="utf-8")
    published = runner.invoke(
        main, ["advice", "publish", str(path), "--year", "2025", "--username", "agent"]
    )
    assert published.exit_code == 0, published.output
    assert "/dashboard/tax-advice?year=2025" in published.output

    shown = runner.invoke(main, ["advice", "show", "--year", "2025"])
    assert "## En bref" in shown.output
    missing = runner.invoke(main, ["advice", "show", "--year", "2024"])
    assert missing.exit_code != 0 and "no tax advice published for 2024" in missing.output


def test_facts_read_the_linked_company_like_the_fill_sheet(app_db, monkeypatch):
    """The callers open the linked company's database: no false 1871 blocker."""
    conn = app_db()
    save_linked_companies(
        conn,
        2025,
        linked=True,
        enterprise_numbers=[LINKED],
        basis="same sole shareholder (synthetic)",
        username="agent",
    )
    conn.commit()
    conn.close()
    runner = CliRunner()

    alone = json.loads(runner.invoke(main, ["tax", "facts", "--year", "2025", "--json"]).output)
    assert alone["final"] is False  # no intercompany connection: 1872–1874 to add by hand
    assert any("INTERCOMPANY_DB_URL" in b for b in alone["blockers"])

    monkeypatch.setenv("INTERCOMPANY_DB_URL", "libsql://linked.example")
    monkeypatch.setattr("komptine.intercompany.get_intercompany_connection", _linked_company)
    linked = json.loads(runner.invoke(main, ["tax", "facts", "--year", "2025", "--json"]).output)
    assert (linked["final"], linked["blockers"]) == (True, [])


def test_dashboard_page(client, app_db):
    empty = client.get("/dashboard/tax-advice?year=2025", auth=("boss", "pw"))
    assert empty.status_code == 200
    assert "No tax advice has been published" in empty.text
    # The menu's link, and nothing else yet: no advice is published.
    assert empty.text.count('href="/dashboard/tax-advice?year=2025"') == 1

    conn = app_db()
    publish_advice(conn, 2025, ADVICE + "\n![impôt](https://evil.example/p.png)\n", username="a")
    conn.commit()
    conn.close()

    page = client.get("/dashboard/tax-advice?year=2025", auth=("clerk", "pw"))
    assert page.status_code == 200
    assert "<h2>En bref</h2>" in page.text
    assert "Published by a" in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text
    assert "<img" not in page.text
    # The menu's link and the list of published advices.
    assert page.text.count('href="/dashboard/tax-advice?year=2025"') == 2
    assert 'class="nav-item is-active">\n      <span>Tax advice</span>' in page.text

    home = client.get("/dashboard/explications", auth=("clerk", "pw"))
    # The menu's link and the home page's box.
    assert home.text.count('href="/dashboard/tax-advice?year=') == 2


def test_the_advice_page_forbids_remote_content(client):
    csp = client.get("/dashboard/tax-advice?year=2025", auth=("clerk", "pw")).headers[
        "content-security-policy"
    ]
    directives = dict(d.strip().split(" ", 1) for d in csp.split(";"))
    assert directives["default-src"] == "'none'"
    assert directives["img-src"] == "'self' data:"
    assert directives["frame-ancestors"] == "'none'"
    assert directives["object-src"] == "'none'"
    assert directives["font-src"] == "'self'"
    assert "googleapis" not in csp and "gstatic" not in csp


def test_the_read_only_role_sees_no_link_to_the_advice(client):
    shown = client.get("/dashboard/pnl", auth=("lawyer", "pw"))
    assert shown.status_code == 200
    assert "/dashboard/tax-advice" not in shown.text


def test_dashboard_page_is_refused_to_the_read_only_role(client):
    refused = client.get("/dashboard/tax-advice?year=2025", auth=("lawyer", "pw"))
    assert refused.status_code == 403


@pytest.mark.parametrize(
    "path",
    [
        "/dashboard/tax-advice?year=2025",
        "/biztax/facts?year=2025",
        "/tax-advice/2025",
        "/audit-log/tax_advice/2025",
        "/audit-log/playbook_step/2025:06",
    ],
)
def test_the_routes_themselves_refuse_the_read_only_role(client, app_db, in_route_only, path):
    """Refused in the route, not only by the middleware's allowlists."""
    conn = app_db()
    publish_advice(conn, 2025, "First draft", username="agent")
    publish_advice(conn, 2025, "Final advice", username="agent")
    conn.commit()
    conn.close()

    refused = client.get(path, auth=("lawyer", "pw"))
    assert refused.status_code == 403
    english = path.startswith("/dashboard")
    assert (REFUSED_EN if english else REFUSED) in refused.text
    assert "draft" not in refused.text


def test_the_advice_audit_trail_stays_readable_to_the_accounting_users(
    client, app_db, in_route_only
):
    conn = app_db()
    publish_advice(conn, 2025, "First draft", username="agent")
    publish_advice(conn, 2025, "Final advice", username="agent")
    conn.commit()
    conn.close()

    for user in ("boss", "clerk"):
        trail = client.get("/audit-log/tax_advice/2025", auth=(user, "pw"))
        assert trail.status_code == 200
        assert trail.json()[0]["changes"]["content"] == {
            "old": "First draft",
            "new": "Final advice",
        }
    # Other trails are not affected by the advice gate (the route's own; the API
    # role matrix keeps every audit trail from fiscaliste anyway).
    other = client.get("/audit-log/document/doc001", auth=("lawyer", "pw"))
    assert other.status_code == 200 and other.json() == []


def test_api(client):
    facts = client.get("/biztax/facts?year=2025", auth=("boss", "pw"))
    assert facts.status_code == 200 and facts.json()["format"] == "komptine-tax-facts/1"
    for year in (2019, 2027):  # before the books, not booked yet: never a 500
        no_books = client.get(f"/biztax/facts?year={year}", auth=("boss", "pw"))
        assert no_books.status_code == 409
        assert "no journal entry" in no_books.json()["detail"]

    assert client.get("/tax-advice/2025", auth=("boss", "pw")).status_code == 404
    put = client.put("/tax-advice/2025", json={"content": ADVICE}, auth=("boss", "pw"))
    assert put.status_code == 200, put.text
    assert put.json()["published_by"] == "boss"
    got = client.get("/tax-advice/2025", auth=("clerk", "pw"))
    assert got.json()["content"].startswith("# Conseil fiscal 2025")

    assert client.put("/tax-advice/2025", json={}, auth=("boss", "pw")).status_code == 400
    assert client.get("/tax-advice/2025", auth=("lawyer", "pw")).status_code == 403
    assert (
        client.put("/tax-advice/2025", json={"content": "x"}, auth=("lawyer", "pw")).status_code
        == 403
    )
