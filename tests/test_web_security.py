"""Web security: the headers, the files served, the escaping, the authentication.

Each rule below has its test:

- HTTP Basic credentials are refused unless KOMPTINE_BASIC_AUTH=1, and auth stays on
  when a server's users file is missing or empty;
- every response carries the security headers, and a stored file of an active
  type downloads as a sandboxed attachment;
- formula-looking text is stored as text in the Excel exports;
- the pages' JavaScript escapes third-party text, quotes included;
- a button's handler reads its values from ``data-`` attributes, the text of an
  exception is never served as markup, and no template names a user.

Test data is synthetic.
"""

from __future__ import annotations

import os
import re
import sqlite3
from decimal import Decimal
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from openpyxl import load_workbook

import komptine
from komptine.accounts import seed_accounts
from komptine.api import create_app
from komptine.journal import JournalEntryLine, create_journal_entry
from tests.dbtemplate import apply_schema

TEMPLATES = Path(komptine.__file__).parent / "templates"
DOC_ID = "a" * 32


def _post(conn, date, code, narration, lines, *, bank_tx=None):
    """Post one balanced entry from (account, debit, credit) triples."""
    return create_journal_entry(
        conn,
        date,
        code,
        narration,
        [JournalEntryLine(a, Decimal(d), Decimal(c)) for a, d, c in lines],
        bank_transaction_id=bank_tx,
    )


def _seed_books(conn) -> None:
    """Costs in every year from 2021 to 2025, and a 2024 purchase with its VAT, paid."""
    for year, amount in ((2021, "100"), (2022, "200"), (2023, "300"), (2024, "400"), (2025, "500")):
        _post(
            conn,
            f"{year}-06-15",
            "OD",
            f"Internal narration {year}",
            [("611", amount, "0"), ("440", "0", amount)],
        )
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        " document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, 'ch-audit-2024', 'purchase_invoice', 'Alpha NV', 'INV-1', '2024-02-01', "
        " '100.00', '21.00', '121.00', 'x.pdf')",
        (DOC_ID,),
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, '0.21', '100.00', '21.00', '82')",
        (DOC_ID,),
    )
    conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code, label) "
        "VALUES ('BE123', 'EUR', '550', 'Test bank')"
    )
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, currency, counterparty_name, "
        " import_batch) "
        "VALUES (1, 'BE123', '2024-02-10', '2024-02-10', '-121.00', 'EUR', 'Alpha NV', 'test')"
    )
    bank_entry = _post(
        conn,
        "2024-02-10",
        "FIN",
        "Bank: Alpha NV",
        [("611", "121", "0"), ("550", "0", "121")],
        bank_tx=1,
    )
    conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (1, ?, '121.00', ?)",
        (DOC_ID, bank_entry),
    )
    conn.executemany(
        "INSERT INTO vat_submissions "
        "(period_type, year, period, submission_date, grid_data, amount_due) "
        "VALUES ('quarter', ?, ?, ?, ?, '0')",
        [
            (2021, 4, "2022-01-20", '{"71": "11.11"}'),
            (2024, 1, "2024-04-20", '{"71": "22.22"}'),
            (2025, 1, "2025-04-20", '{"71": "33.33"}'),
        ],
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    """App + synthetic books."""
    from komptine.auth import hash_password, save_users

    db_file = tmp_path / "audit.db"

    def connect(*_args, **_kwargs):
        """Open the fixture's file-backed SQLite database."""
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    monkeypatch.setenv("KOMPTINE_AUTH", "1")
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
    monkeypatch.setattr("komptine.db.get_connection", connect)
    monkeypatch.setattr("komptine.api.get_connection", connect)
    monkeypatch.setattr("komptine.dashboard.get_connection", connect)
    conn = connect()
    apply_schema(conn)
    seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
    _seed_books(conn)
    conn.commit()
    conn.close()

    save_users(
        {
            "boss": {"password": hash_password("pw"), "role": "superuser"},
        }
    )
    return SimpleNamespace(app=create_app(), connect=connect)


def _signed_in(app, username):
    """A TestClient holding a real session for ``username`` (https: the cookie is Secure)."""
    client = TestClient(app, base_url="https://testserver")
    response = client.post(
        "/login", data={"username": username, "password": "pw"}, follow_redirects=False
    )
    assert response.status_code in (302, 303), response.status_code
    assert "komptine_session" in client.cookies, "login did not establish a session"
    return client


@pytest.fixture
def boss(env):
    """A signed-in superuser."""
    with _signed_in(env.app, "boss") as client:
        yield client


def _xlsx_text(content: bytes) -> str:
    """Every cell of every sheet of an .xlsx, as one searchable string."""
    wb = load_workbook(BytesIO(content))
    return "\n".join(
        str(v)
        for ws in wb.worksheets
        for row in ws.iter_rows(values_only=True)
        for v in row
        if v is not None
    )


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------
def test_basic_auth_is_refused_unless_enabled(env, monkeypatch):
    monkeypatch.delenv("KOMPTINE_BASIC_AUTH", raising=False)
    client = TestClient(env.app, base_url="https://testserver")
    refused = client.get("/openapi.json", auth=("boss", "pw"))
    assert refused.status_code == 401
    assert "Basic" not in refused.headers["www-authenticate"]

    monkeypatch.setenv("KOMPTINE_BASIC_AUTH", "1")
    assert client.get("/openapi.json", auth=("boss", "pw")).status_code == 200


def test_auth_fails_closed_when_the_users_file_empties(env):
    Path(os.environ["KOMPTINE_USERS_FILE"]).write_text("{}\n", encoding="utf-8")
    client = TestClient(env.app, base_url="https://testserver")
    response = client.get("/dashboard/journal?year=2024", follow_redirects=False)
    assert response.status_code == 302 and response.headers["location"] == "/login"
    assert client.get("/openapi.json").status_code == 401


def test_auth_enabled_only_opens_when_told(tmp_path, monkeypatch):
    from komptine.auth import auth_enabled

    users = tmp_path / "users.json"
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(users))
    monkeypatch.setenv("KOMPTINE_AUTH", "1")
    assert auth_enabled() is True  # no file: closed
    users.write_text("{}\n", encoding="utf-8")
    assert auth_enabled() is True  # empty file: closed
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    assert auth_enabled() is False  # explicitly open
    monkeypatch.delenv("KOMPTINE_AUTH")
    assert auth_enabled() is False  # never told: a dev or test setup


def test_serve_refuses_a_server_without_users(tmp_path, monkeypatch):
    from komptine.cli import main

    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "missing.json"))
    monkeypatch.delenv("KOMPTINE_AUTH", raising=False)
    monkeypatch.delenv("KOMPTINE_DB_PATH", raising=False)
    result = CliRunner().invoke(main, ["serve"])
    assert result.exit_code != 0
    assert "No user in the users file" in result.output


# ---------------------------------------------------------------------------
# Headers and stored files
# ---------------------------------------------------------------------------
def test_the_api_pages_keep_the_narrower_policy(boss):
    """FastAPI's /docs fetches its viewer from a CDN, which ``default-src 'self'`` would stop."""
    docs = boss.get("/docs")
    assert docs.status_code == 200
    policy = docs.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in policy and "default-src" not in policy


def test_every_response_carries_the_security_headers(env):
    client = TestClient(env.app, base_url="https://testserver")
    page = client.get("/login")
    assert page.headers["x-frame-options"] == "DENY"
    policy = page.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in policy
    # A page loads from this site and sends to this site, nowhere else.
    assert "default-src 'self'" in policy and "http" not in policy

    assert page.headers["referrer-policy"] == "same-origin"
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["x-content-type-options"] == "nosniff"

    refused = client.get("/openapi.json")
    assert refused.status_code == 401 and refused.headers["x-frame-options"] == "DENY"

    static = client.get("/static/style.css")
    assert static.status_code == 200 and static.headers.get("cache-control") != "no-store"


def test_a_page_with_its_own_policy_keeps_it(env, boss):
    from komptine.dashboard import TAX_ADVICE_CSP

    page = boss.get("/dashboard/tax-advice?year=2024")
    assert page.status_code == 200
    assert page.headers["content-security-policy"] == TAX_ADVICE_CSP
    assert page.headers["x-frame-options"] == "DENY"


def test_stored_file_headers():
    from komptine.utils import stored_file_headers

    pdf = stored_file_headers("facture d’acompte.pdf", "application/pdf")
    assert pdf["Content-Disposition"].startswith("inline;")
    assert "filename*=UTF-8''facture%20d%E2%80%99acompte.pdf" in pdf["Content-Disposition"]
    pdf["Content-Disposition"].encode("latin-1")  # a header the server can send
    assert pdf["Cache-Control"] == "no-store" and "Content-Security-Policy" not in pdf

    for active in ("text/html; charset=utf-8", "image/svg+xml", "application/xml", None):
        headers = stored_file_headers('a"b.html', active)
        assert headers["Content-Disposition"].startswith('attachment; filename="a_b.html"')
        assert headers["Content-Security-Policy"] == "sandbox"


def _store_file(env, monkeypatch, file_id, filename, content_type, data):
    """Record one stored file and serve its bytes from a fake storage."""
    import komptine.storage

    conn = env.connect()
    conn.execute(
        "INSERT INTO document_files (id, filename, content_type, file_size) VALUES (?, ?, ?, ?)",
        (file_id, filename, content_type, len(data)),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(komptine.storage, "is_configured", lambda: True)
    monkeypatch.setattr(
        komptine.storage, "download_file", lambda key: (data, filename, content_type)
    )


def test_an_active_stored_file_downloads_as_a_sandboxed_attachment(env, boss, monkeypatch):
    file_id = "e" * 32
    _store_file(env, monkeypatch, file_id, "facture.html", "text/html", b"<b>AUDIT-MARKER</b>")
    response = boss.get(f"/files/{file_id}")
    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["content-security-policy"] == "sandbox"
    assert response.headers["cache-control"] == "no-store"


def test_a_stored_pdf_opens_inline_whatever_its_name(env, boss, monkeypatch):
    file_id = "f" * 32
    _store_file(env, monkeypatch, file_id, "facture d’acompte.pdf", "application/pdf", b"%PDF")
    response = boss.get(f"/files/{file_id}")
    assert response.status_code == 200 and response.content == b"%PDF"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith('inline; filename="facture d_acompte.pdf"; filename*=UTF-8')
    assert response.headers["cache-control"] == "no-store"
    assert "content-security-policy" not in response.headers


# ---------------------------------------------------------------------------
# Excel exports
# ---------------------------------------------------------------------------
def test_formula_text_is_stored_as_text(tmp_path):
    from komptine.excel import write_vat_grid_detail_xlsx
    from komptine.vat import VatGridDetailItem

    item = VatGridDetailItem(
        document_id="a" * 32,
        supplier_or_customer='=HYPERLINK("https://x.example","Alpha NV")',
        document_number="=1+2",
        document_type="purchase_invoice",
        document_date="2024-01-01",
        entry_date="2024-01-02",
        journal_entry_id=1,
        vat_rate=Decimal("0.21"),
        base_amount=Decimal("100"),
        vat_amount=Decimal("21"),
        grid_contribution=Decimal("21"),
        source="document",
    )
    out = tmp_path / "grid.xlsx"
    write_vat_grid_detail_xlsx([item], "59", out)
    cells = [
        cell
        for ws in load_workbook(out).worksheets
        for row in ws.iter_rows()
        for cell in row
        if isinstance(cell.value, str) and cell.value.startswith("=")
    ]
    assert len(cells) == 2
    assert all(cell.data_type == "s" for cell in cells)


def test_every_excel_export_saves_through_the_text_guard():
    source = (Path(komptine.__file__).parent / "excel.py").read_text(encoding="utf-8")
    # The one save is _save_workbook's own: every writer goes through it.
    assert len(re.findall(r"\.save\(", source)) == 1, "a workbook is saved outside _save_workbook"


# ---------------------------------------------------------------------------
# The pages' JavaScript
# ---------------------------------------------------------------------------
def test_every_page_escape_helper_is_quote_safe():
    base = (TEMPLATES / "base_ledger.html").read_text(encoding="utf-8")
    assert "function escHtml(v)" in base and "&quot;" in base and "&#39;" in base
    helper = re.compile(r"function (escapeHtml|esc|_escapeHtml|escHtml)\s*\((\w+)\)\s*\{([^}]*)\}")
    seen = 0
    for path in TEMPLATES.rglob("*.html"):
        if path.name == "base_ledger.html":
            continue
        for match in helper.finditer(path.read_text(encoding="utf-8")):
            seen += 1
            assert "escHtml(" in match.group(3), f"{path.name}: {match.group(1)} is not quote-safe"
    assert seen >= 8


def test_third_party_text_is_escaped_where_pages_build_html():
    expected = {
        "bank.html": (
            "escHtml(d.freeComm)",
            "escHtml(d.structComm)",
            "escHtml(d.ref || '—')",
            "escHtml(d.cpIban || '—')",
            "escHtml(a.sup || a.id.substring(0, 12))",
            "escHtml(a.num || '—')",
            "escHtml(e.desc)",
            # the entity just assigned, and a currency code the symbol table does not know
            "display:block\">' + escHtml(name) + '</a>'",
            "escHtml(_ccySym(tx.currency))",
            "escHtml(_ccySym(txCcy))",
        ),
        "documents.html": (
            "escHtml(a.cp || '—')",
            "escHtml(e.desc)",
            "escHtml(d.sourceFile || d.fileKey)",
            "'&nbsp;' + _escapeHtml(sym) + '</td>'",
            "totalValue.textContent = _formatEuros(total) + sym;",
        ),
        "journal.html": ("escHtml(aeAccounts[i].label)", "escHtml(aeFxCurrencies[i])"),
        "entry.html": ("escHtml(edAccounts[i].label)", "escHtml(edFxCurrencies[i])"),
        "matching.html": ("var warnText = escHtml(w.text || String(w));", "escHtml(w.entity_name)"),
        "year_end.html": ("escHtml(e.details)", "escHtml(w.waiver_reason || '')"),
    }
    for name, needles in expected.items():
        text = (TEMPLATES / name).read_text(encoding="utf-8")
        for needle in needles:
            assert needle in text, f"{name}: {needle}"


def test_the_escape_helper_loads_before_the_page_scripts(env, boss):
    page = boss.get("/dashboard/bank?year=2024")
    assert page.status_code == 200
    assert page.text.index("function escHtml(v)") < page.text.index("<body")


def test_script_data_reaches_the_pages_as_json(env, boss):
    """A label is data: JSON in the page's script, escaped once where the script builds HTML.

    Written as ``"{{ a.label }}"`` it reached the script already HTML-escaped, so
    the page's own escaping showed « d&#39;établissement » for every apostrophe,
    and a backslash or a newline in a label broke the whole script.
    """
    from jinja2.utils import htmlsafe_json_dumps

    from komptine.accounts import add_account

    # An apostrophe, markup, an ampersand and a trailing backslash.
    label = "Frais d'essai <b>&</b> " + chr(92)
    conn = env.connect()
    add_account(conn, "61998", label, "expense")
    conn.commit()
    conn.close()
    # What |tojson writes for an apostrophe: an escape, neither a quote nor an entity.
    apostrophe = str(htmlsafe_json_dumps("'")).strip('"')
    pages = (
        ("/dashboard/journal?year=2024", "aeAccounts"),
        ("/dashboard/journal/1", "edAccounts"),
        ("/dashboard/year-end?year=2024", "wageAccounts"),
    )
    for url, name in pages:
        page = boss.get(url)
        assert page.status_code == 200, url
        block = page.text.split(f"var {name} = [", 1)[1].split("];", 1)[0]
        assert apostrophe in block, f"{url}: no apostrophe written as JSON"
        for entity in ("&#39;", "&lt;", "&gt;", "&amp;", "&#34;"):
            assert entity not in block, f"{url}: {entity} in the script's data"
    journal = boss.get("/dashboard/journal?year=2024").text
    assert f"label: {htmlsafe_json_dumps(label)}" in journal


def test_inline_handlers_take_no_text_from_the_template():
    """A value inside the JavaScript of an ``on…=`` attribute is only ever an id or a year.

    The browser decodes the attribute before it compiles the handler, so the
    template's HTML escaping does not hold there: an apostrophe in a name ended
    the string (the confirmation was skipped) and a crafted name ran as script.
    Text reaches a handler through a ``data-`` attribute and ``this.dataset``.
    """
    numbers_and_ids = {
        "e.entry_id",
        "r.year",
        "r.expiry_year",
        "r.booked.entry_id",
        "r.write_off_booked.entry_id",
        "d.id",
    }
    handler = re.compile(r'\son\w+\s*=\s*"([^"]*)"')
    value = re.compile(r"\{\{\s*(.*?)\s*\}\}")
    in_a_string = re.compile(r"'[^']*\{\{[^}]*\}\}")
    found = set()
    for path in TEMPLATES.rglob("*.html"):
        for source in handler.findall(path.read_text(encoding="utf-8")):
            if in_a_string.search(source):
                found.update(value.findall(source))
    assert found, "the scan matched nothing: it no longer reads the handlers"
    assert found <= numbers_and_ids, sorted(found - numbers_and_ids)
    for name, needle in (
        ("rules.html", "this.dataset.entity"),
        ("entities.html", "registerIban(this.dataset.iban"),
        ("vehicles.html", "this.dataset.description"),
    ):
        assert needle in (TEMPLATES / name).read_text(encoding="utf-8"), name


def test_the_upload_page_encodes_the_file_id_it_puts_in_a_path():
    """``file_id`` comes from the link that opened the page: it stays one path segment.

    Left as it was, ``file_id=../journal/…`` made the page send its POST to another
    route, under the session of whoever followed the link.
    """
    text = (TEMPLATES / "upload_document.html").read_text(encoding="utf-8")
    assert "'/files/' + urlFileId" not in text and "'/files/' + fid" not in text
    assert text.count("'/files/' + encodeURIComponent(urlFileId)") == 3
    assert "'/files/' + encodeURIComponent(fid)" in text


# ---------------------------------------------------------------------------
# Handlers that take a value, the text of an exception, a user's name
# ---------------------------------------------------------------------------
PAY_SLIP_ID = "b" * 32
WAIVE_HANDLER = "waiveWageItem(this.dataset.itemType, this.dataset.refId, this.dataset.amount)"
REVOKE_HANDLER = "revokeWageWaiver(Number(this.dataset.waiverId))"


class _Buttons(HTMLParser):
    """The buttons of a page as a browser reads them: attributes decoded, text gathered."""

    def __init__(self):
        super().__init__()
        self.buttons: list[dict] = []
        self._open: dict | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "button":
            self._open = {"attrs": dict(attrs), "text": ""}

    def handle_data(self, data):
        if self._open is not None:
            self._open["text"] += data

    def handle_endtag(self, tag):
        if tag == "button" and self._open is not None:
            self.buttons.append(self._open)
            self._open = None


def _buttons(page_text: str, label: str) -> list[dict]:
    """The attributes of every button of the page whose text is ``label``."""
    parser = _Buttons()
    parser.feed(page_text)
    return [b["attrs"] for b in parser.buttons if b["text"].strip() == label]


def _seed_wage_findings(env):
    """A payroll entity with one 2024 finding of each kind.

    A pay slip no payment matches, a payment booked outside 62, and a balance
    left on 62: the three item types the reconciliation card lists.
    """
    conn = env.connect()
    payroll = conn.execute(
        "INSERT INTO entities (name) VALUES ('Secrétariat social Exemple')"
    ).lastrowid
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('payroll_entity_id', ?)", (str(payroll),)
    )
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        " document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        " source_file, description, entity_id) "
        "VALUES (?, 'ch-audit-slip', 'purchase_invoice', 'Secrétariat social Exemple', "
        " 'SLIP-1', '2024-03-31', '1500.00', '0', '1500.00', 'x.pdf', 'Salaire mars', ?)",
        (PAY_SLIP_ID, payroll),
    )
    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
        " currency, counterparty_name, import_batch, entity_id) "
        "VALUES (70, 'BE123', '2024-04-05', '2024-04-05', '-250.00', 'EUR', "
        " 'Secrétariat social Exemple', 't', ?)",
        (payroll,),
    )
    _post(
        conn,
        "2024-04-05",
        "FIN",
        "Bank: payroll",
        [("6130", "250", "0"), ("550", "0", "250")],
        bank_tx=70,
    )
    _post(conn, "2024-05-05", "OD", "Wages", [("62", "80", "0"), ("440", "0", "80")])
    conn.commit()
    conn.close()


def test_the_waive_button_carries_its_item_once_per_finding(env, boss):
    """Each « Waive » button holds a whole handler and its item's three values, as text.

    Written as ``onclick="waiveWageItem({{ item.item_type | tojson }}, …)"`` the
    attribute ended at the first quote ``tojson`` wrote: the browser kept
    ``waiveWageItem(`` and the button did nothing. The values are strings, as the
    endpoint requires them: a bank transaction's ``ref_id`` is its id as text.
    """
    from komptine.year_close import wage_reconciliation

    _seed_wage_findings(env)
    conn = env.connect()
    findings = wage_reconciliation(conn, 2024)["unexplained"]
    conn.close()
    assert sorted(f["item_type"] for f in findings) == ["bank_tx", "document", "residual"]

    page = boss.get("/dashboard/year-end?year=2024")
    assert page.status_code == 200
    waive = _buttons(page.text, "Waive")
    assert [b["onclick"] for b in waive] == [WAIVE_HANDLER] * len(findings)
    carried = [(b["data-item-type"], b["data-ref-id"], b["data-amount"]) for b in waive]
    assert carried == [(f["item_type"], f["ref_id"], f["amount"]) for f in findings]
    assert ("bank_tx", "70", "-250.00") in carried
    assert ("document", PAY_SLIP_ID, "1500.00") in carried

    # What the handler sends is what the endpoint takes: the item leaves the list
    # and gets a « Revoke » button that carries the waiver's id.
    for item_type, ref_id, amount in carried:
        created = boss.post(
            "/wage-reconciliation/waiver",
            json={
                "year": 2024,
                "item_type": item_type,
                "ref_id": ref_id,
                "amount": amount,
                "explanation": "Vérifié sur pièce.",
            },
        )
        assert created.status_code == 200, created.text
    # A number where the endpoint wants text is refused: why the values stay strings.
    as_number = boss.post(
        "/wage-reconciliation/waiver",
        json={
            "year": 2024,
            "item_type": "bank_tx",
            "ref_id": 70,
            "amount": "-250.00",
            "explanation": "x",
        },
    )
    assert as_number.status_code == 422

    after = boss.get("/dashboard/year-end?year=2024")
    assert _buttons(after.text, "Waive") == []
    revoke = _buttons(after.text, "Revoke")
    assert [b["onclick"] for b in revoke] == [REVOKE_HANDLER] * len(findings)
    conn = env.connect()
    waiver_ids = [
        str(row["id"])
        for row in conn.execute("SELECT id FROM wage_reconciliation_waivers ORDER BY id")
    ]
    conn.close()
    assert sorted(b["data-waiver-id"] for b in revoke) == sorted(waiver_ids)
    assert boss.delete(f"/wage-reconciliation/waiver/{waiver_ids[0]}").status_code == 200
    assert len(_buttons(boss.get("/dashboard/year-end?year=2024").text, "Waive")) == 1


def test_no_inline_handler_is_written_with_tojson():
    """``tojson`` writes a string between double quotes: the handler's attribute ends there."""
    in_a_handler = re.compile(r'\son\w+\s*=\s*"[^"]*\|\s*tojson')
    for path in TEMPLATES.rglob("*.html"):
        found = in_a_handler.findall(path.read_text(encoding="utf-8"))
        assert not found, f"{path.name}: {found}"
    text = (TEMPLATES / "year_end.html").read_text(encoding="utf-8")
    assert f'onclick="{WAIVE_HANDLER}"' in text and f'onclick="{REVOKE_HANDLER}"' in text


def test_no_handler_built_by_page_javascript_holds_escaped_text():
    """Escaping a value for HTML does not make it safe inside a handler's JavaScript.

    The browser decodes the attribute before it compiles the handler, so
    ``'onclick="f(\\'' + escapeHtml(code) + '\\')"'`` gives the quote back to the
    script: the value goes into a ``data-`` attribute and the handler reads it.
    """
    # A handler's source, from its opening quote to the next one: in the script's
    # own string it starts right after the quote that opens the string.
    escaped_in_a_handler = re.compile(
        r'(?<![\w-])on[a-z]+="[^"\n]*(?:escapeHtml|escHtml|_escapeHtml|(?<![\w.])esc)\('
    )
    for path in TEMPLATES.rglob("*.html"):
        found = escaped_in_a_handler.findall(path.read_text(encoding="utf-8"))
        assert not found, f"{path.name}: {found}"
    bank = (TEMPLATES / "bank.html").read_text(encoding="utf-8")
    for needle in (
        "'data-rule=\"' + escapeHtml(d.rule.rule_id) + '\" "
        "data-account=\"' + escapeHtml(p.account_code) + '\" '",
        'onclick="auditUpdateRule(Number(this.dataset.rule), this.dataset.account)"',
        "'data-source=\"' + escapeHtml(p.account_code) + '\" "
        "data-target=\"' + escapeHtml(d.rule.default_account_code) + '\" "
        "data-entity=\"' + escapeHtml(d.entity_id) + '\" '",
        'onclick="auditRebook(this.dataset.source, this.dataset.target, '
        'Number(this.dataset.entity))"',
    ):
        assert needle in bank, needle


def test_no_dashboard_route_answers_an_exception_text_as_html():
    """A route's own HTML body is a literal, or text escaped where it is built."""
    source = (Path(komptine.__file__).parent / "dashboard.py").read_text(encoding="utf-8")
    assert "HTMLResponse(str(" not in source
    bodies = re.findall(r"\bHTMLResponse\(\s*(.{12})", source)
    assert len(bodies) >= 4, "the scan no longer reads the routes' own responses"
    assert all(body.startswith(('"', "html.escape(")) for body in bodies), bodies


def test_an_error_that_echoes_the_form_is_answered_as_plain_text(env, boss):
    """The refusal quotes what the form sent: it is text, whatever it holds."""
    typed = "<svg/onload=alert(1)>"
    refused = boss.post(
        "/dashboard/export/filing/social",
        data={"year": "2024", "joint_committees": typed},
        follow_redirects=False,
    )
    assert refused.status_code == 400
    assert refused.text == f"commission paritaire invalide: {typed!r}"
    assert refused.headers["content-type"] == "text/plain; charset=utf-8"
    assert refused.headers["x-content-type-options"] == "nosniff"


def test_the_275u_refusal_is_escaped_before_its_line_breaks(env, boss, monkeypatch):
    """The one refusal that stays HTML, for its line breaks, shows markup as text."""
    import komptine.form275u
    from komptine.exceptions import ValidationError

    def refuse(*_args, **_kwargs):
        raise ValidationError("275U 2024 : refusé :\n  - <b>Alpha</b> & Cie « d'essai »")

    monkeypatch.setattr(komptine.form275u, "write_form275u_pdf_file", refuse)
    refused = boss.get("/dashboard/form-275u.pdf?year=2024")
    assert refused.status_code == 409
    assert refused.headers["content-type"].startswith("text/html")
    assert refused.text == (
        "275U 2024 : refusé :<br>  - &lt;b&gt;Alpha&lt;/b&gt; &amp; Cie « d&#x27;essai »"
    )


def test_no_template_names_a_user():
    """A page is the same for every user of a role: no template compares a username."""
    names_a_user = re.compile(r"auth_user\s*[!=]=\s*['\"]|['\"]\s*[!=]=\s*auth_user")
    for path in TEMPLATES.rglob("*.html"):
        found = names_a_user.findall(path.read_text(encoding="utf-8"))
        assert not found, f"{path.name} compares the signed-in user to a name"
    document = (TEMPLATES / "document.html").read_text(encoding="utf-8")
    assert "<script>fetch('/files/" not in document
