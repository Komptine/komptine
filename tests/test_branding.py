"""The display name (KOMPTINE_DISPLAY_NAME): what a deployment shows, and only that.

A deployment shows the name it is configured with: the pages, the messages, the generated
files, and the names of what the browser keeps, so users stay signed in.
Commands and variables keep the program's name, komptine.
"""

from __future__ import annotations

import ast
import re
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner

from komptine.branding import (
    DisplayNameError,
    display_name,
    name_slug,
    session_cookie,
    year_cookie,
)
from tests.dbtemplate import apply_schema


def test_the_default_is_komptine(monkeypatch):
    monkeypatch.delenv("KOMPTINE_DISPLAY_NAME", raising=False)
    assert (display_name(), name_slug(), session_cookie(), year_cookie()) == (
        "Komptine",
        "komptine",
        "komptine_session",
        "komptine_year",
    )


def test_a_deployment_named_otherwise(monkeypatch):
    monkeypatch.setenv("KOMPTINE_DISPLAY_NAME", "Exemple")
    assert (display_name(), session_cookie(), year_cookie()) == (
        "Exemple",
        "exemple_session",
        "exemple_year",
    )


def test_the_browser_names_are_plain_ascii(monkeypatch):
    monkeypatch.setenv("KOMPTINE_DISPLAY_NAME", "Compta Générale")
    assert display_name() == "Compta Générale"
    assert session_cookie() == "compta_generale_session"


def test_an_accent_typed_as_a_letter_and_a_mark_is_composed(monkeypatch):
    import unicodedata

    decomposed = unicodedata.normalize("NFD", "Compta Générale")
    assert decomposed != "Compta Générale"
    monkeypatch.setenv("KOMPTINE_DISPLAY_NAME", decomposed)
    assert display_name() == "Compta Générale"
    assert session_cookie() == "compta_generale_session"


@pytest.mark.parametrize(
    "value", ["", "   ", "<b>x</b>", "A&B", 'say "hi"', "x" * 41, "Счёт", "-x", "a\nb"]
)
def test_a_name_that_is_not_plain_text_is_refused(monkeypatch, value):
    monkeypatch.setenv("KOMPTINE_DISPLAY_NAME", value)
    with pytest.raises(DisplayNameError):
        display_name()


def test_the_command_refuses_to_start_on_a_bad_name(monkeypatch):
    from komptine.cli import main

    monkeypatch.setenv("KOMPTINE_DISPLAY_NAME", "<script>")
    result = CliRunner().invoke(main, ["accounts", "list"])
    assert result.exit_code == 1
    assert "KOMPTINE_DISPLAY_NAME" in result.output


def test_the_app_refuses_to_start_on_a_bad_name(monkeypatch):
    from komptine.api import create_app

    monkeypatch.setenv("KOMPTINE_DISPLAY_NAME", "a&b")
    with pytest.raises(DisplayNameError):
        create_app()


# ---------------------------------------------------------------------------
# The pages and the session
# ---------------------------------------------------------------------------


@pytest.fixture
def site(tmp_path, monkeypatch):
    """An app with one superuser, on a database file of its own."""
    from komptine.auth import hash_password, save_users

    db_file = tmp_path / "branding.db"

    def fake(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    monkeypatch.setenv("KOMPTINE_AUTH", "1")
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    monkeypatch.setattr("komptine.dashboard.get_connection", fake)
    conn = fake()
    apply_schema(conn)
    conn.commit()
    conn.close()
    save_users({"boss": {"password": hash_password("pw"), "role": "superuser"}})

    def open_site():
        from fastapi.testclient import TestClient

        from komptine.api import create_app

        return TestClient(create_app(), base_url="https://testserver")

    return open_site


def _sign_in(client) -> str:
    response = client.post(
        "/login", data={"username": "boss", "password": "pw"}, follow_redirects=False
    )
    assert response.status_code == 302, response.text
    return response.headers["set-cookie"]


@pytest.mark.parametrize(("name", "slug"), [(None, "komptine"), ("Exemple", "exemple")])
def test_the_pages_show_the_display_name_and_the_browser_keeps_its_slug(
    site, monkeypatch, name, slug
):
    if name is None:
        monkeypatch.delenv("KOMPTINE_DISPLAY_NAME", raising=False)
    else:
        monkeypatch.setenv("KOMPTINE_DISPLAY_NAME", name)
    shown = name or "Komptine"
    with site() as client:
        login = client.get("/login").text
        assert f"<title>Login — {shown}</title>" in login and f"<h1>{shown}</h1>" in login
        cookie = _sign_in(client)
        assert cookie.startswith(f"{slug}_session=")
        assert f"{slug}_session" in client.cookies
        bank = client.get("/dashboard/bank")
        assert bank.status_code == 200
        assert f'<div class="nav-brand-logo">{shown}</div>' in bank.text
        assert f"'{slug}_bank_filters'" in bank.text
        assert f'document.cookie="{slug}_year=' in bank.text
        assert "Komptine" not in bank.text if name else "Exemple" not in bank.text


def test_a_session_cookie_of_another_name_signs_nobody_in(site, monkeypatch):
    """The cookie is looked up by the deployment's name: another name's cookie is ignored."""
    monkeypatch.setenv("KOMPTINE_DISPLAY_NAME", "Exemple")
    with site() as client:
        _sign_in(client)
        token = client.cookies.get("exemple_session")
        client.cookies.clear()
        client.cookies.set("komptine_session", token)
        response = client.get("/dashboard/bank", follow_redirects=False)
        assert response.status_code == 302 and response.headers["location"] == "/login"
        client.cookies.clear()
        client.cookies.set("exemple_session", token)
        assert client.get("/dashboard/bank", follow_redirects=False).status_code == 200


def test_the_api_names_the_display_name(site, monkeypatch):
    monkeypatch.setenv("KOMPTINE_DISPLAY_NAME", "Exemple")
    monkeypatch.delenv("KOMPTINE_BASIC_AUTH", raising=False)
    with site() as client:
        assert client.get("/openapi.json").status_code == 401
        refused = client.get("/accounts")
        assert refused.status_code == 401
        assert refused.headers["www-authenticate"] == 'Bearer realm="Exemple"'


# ---------------------------------------------------------------------------
# The messages and the files
# ---------------------------------------------------------------------------


def test_a_message_names_the_display_name_and_a_command_the_program(monkeypatch, db_conn):
    from komptine.exceptions import ValidationError
    from komptine.vat_filing import end_vat_filing

    monkeypatch.setenv("KOMPTINE_DISPLAY_NAME", "Exemple")
    with pytest.raises(ValidationError, match="^Exemple does not prepare this company's VAT"):
        end_vat_filing(db_conn, from_quarter="2026-Q3", basis="no filing", username="tester")


def test_the_workbook_names_its_source_by_the_display_name(monkeypatch, db_conn, tmp_path):
    from openpyxl import load_workbook

    from komptine.excel import write_workbook_xlsx

    monkeypatch.setenv("KOMPTINE_DISPLAY_NAME", "Exemple")
    out = tmp_path / "wb.xlsx"
    write_workbook_xlsx(db_conn, out, 2025, company_name=None)
    rows = {r[0]: r[1] for r in load_workbook(out)["Summary"].iter_rows(values_only=True)}
    assert rows["Source"] == "Exemple operational ledger"
    assert rows["Company"] == "Exemple"


# ---------------------------------------------------------------------------
# No message names the product by a literal
# ---------------------------------------------------------------------------

_PACKAGE = Path(__file__).resolve().parents[1] / "src" / "komptine"

#: Runtime strings that keep the program's name on purpose: a worker's last-resort stderr
#: lines (logs), the provenance tag of the shipped rates (stored, read back), the
#: repository one clones.
_KEPT = ("CRASH pid=", "ERROR pid=", "komptine seed", "or clone komptine")
_LOGGERS = {"logger", "log", "logging", "_log", "_logger"}


def _prose(text: str) -> list[int]:
    """Where ``text`` names the product in prose (not a command, an identifier, a path)."""
    from komptine.cli import main

    commands = set(main.commands)  # `komptine vat …` cites a command
    found = []
    for m in re.finditer("komptine", text, re.IGNORECASE):
        before, after = text[: m.start()][-1:], text[m.end() : m.end() + 2]
        if before and (before.isalnum() or before in "_./~-<{"):
            continue
        if after[:1] and (after[0].isalnum() or after[0] in "_/-"):
            continue
        if after[:1] == "." and len(after) == 2 and (after[1].isalpha() or after[1] == "_"):
            continue
        word = re.match(r" ([a-z][a-z0-9-]*)", text[m.end() :])
        if (word and word.group(1) in commands) or text[m.end() :].startswith(
            (" <", " …", " command")
        ):
            continue
        if before == "`" and after[:1] == "`":
            continue
        found.append(m.start())
    return found


def test_no_runtime_message_names_the_product_by_a_literal():
    """A message a person reads says display_name(); a command says komptine (naming.md)."""
    offenders = []
    for path in sorted(_PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        skip: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Expr) and isinstance(node.value, (ast.Constant, ast.JoinedStr)):
                skip.update(id(n) for n in ast.walk(node.value))  # docstrings, bare strings
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                for deco in node.decorator_list:  # CLI help, route docs
                    skip.update(id(n) for n in ast.walk(deco))
                if getattr(node, "name", "") == "guide":  # the API's guide for agents
                    skip.update(id(n) for n in ast.walk(node))
            func = getattr(node, "func", None)
            if (
                isinstance(node, ast.Call)
                and isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in _LOGGERS
            ):
                skip.update(id(n) for n in ast.walk(node))  # log lines
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if id(node) in skip or any(kept in node.value for kept in _KEPT):
                continue
            if node.value.strip().lower() == "komptine":
                continue  # a token: a logger's or a package's name, a stored answer
            if _prose(node.value):
                offenders.append(f"{path.relative_to(_PACKAGE)}:{node.lineno}: {node.value[:80]}")
    assert offenders == []


def test_no_template_names_the_product_by_a_literal():
    """Pages say {{ display_name() }}; a command shown in <code> or a title keeps komptine."""
    offenders = []
    for path in sorted((_PACKAGE / "templates").rglob("*.html")):
        text = path.read_text(encoding="utf-8")
        text = re.sub(r"\{#.*?#\}", "", text, flags=re.S)  # Jinja comments: never served
        text = re.sub(r"<code[^>]*>.*?</code>", "", text, flags=re.S)  # commands
        text = re.sub(r'title="komptine [^"]*"', "", text)  # a command as a tooltip
        for m in re.finditer(r"(?<![\w.-])komptine(?![\w-])", text, re.IGNORECASE):
            line = text[: m.start()].count("\n") + 1
            offenders.append(f"{path.name}:{line}")
    assert offenders == []
