"""The dashboard's languages: English by default, French and Dutch, one catalogue each.

Every message a page uses has a translation in every catalogue, with the same placeholders
and tags; a page follows the switch's cookie; without one it is in English. Adding a
language is adding one file.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from jinja2 import Environment
from markupsafe import Markup

from komptine import i18n
from tests.dbtemplate import apply_schema


@pytest.fixture
def locales(tmp_path, monkeypatch):
    """A locales folder of the test's own: write catalogues into it."""
    monkeypatch.setattr(i18n, "LOCALES_DIR", tmp_path)
    i18n.catalogues.cache_clear()
    yield tmp_path
    i18n.catalogues.cache_clear()


def _write(folder, code, name, messages):
    data = {"language": name, "messages": messages}
    (folder / f"{code}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# The shipped catalogues
# ---------------------------------------------------------------------------


def test_every_call_fills_its_message_s_placeholders():
    assert i18n.call_problems() == []


def test_every_catalogue_translates_every_message_the_pages_use():
    """A message added, changed or removed in a page is added, changed or removed in every
    catalogue: ``python -m komptine.i18n update <code>`` lists what to translate."""
    assert i18n.check() == []


def test_the_switch_offers_english_french_and_dutch_english_first():
    assert i18n.languages() == [("en", "English"), ("fr", "Français"), ("nl", "Nederlands")]


# ---------------------------------------------------------------------------
# translate()
# ---------------------------------------------------------------------------


def test_a_message_without_translation_shows_in_english(locales):
    _write(locales, "fr", "Français", {"Bank": "Banque", "Empty": ""})
    assert i18n.translate("fr", "Bank") == "Banque"
    assert i18n.translate("fr", "Unknown") == "Unknown"
    assert i18n.translate("fr", "Empty") == "Empty"
    assert i18n.translate("en", "Bank") == "Bank"


def test_placeholders_are_filled_and_a_plain_message_stays_plain(locales):
    _write(locales, "fr", "Français", {"Year {year}": "Année {year}"})
    text = i18n.translate("fr", "Year {year}", year="<2024>")
    assert text == "Année <2024>" and not isinstance(text, Markup)


def test_an_html_message_escapes_its_values(locales):
    _write(locales, "fr", "Français", {"<strong>{n}</strong> lines": "<strong>{n}</strong> lignes"})
    text = i18n.translate("fr", "<strong>{n}</strong> lines", n="<b>")
    assert isinstance(text, Markup)
    assert text == "<strong>&lt;b&gt;</strong> lignes"


def test_a_context_tells_two_meanings_apart(locales):
    _write(locales, "fr", "Français", {"Close": "Fermer", "closing\x04Close": "Clôture"})
    assert i18n.translate("fr", "Close") == "Fermer"
    assert i18n.translate("fr", "Close", ctx="closing") == "Clôture"


def test_a_template_translates_in_its_page_s_language(locales):
    _write(locales, "nl", "Nederlands", {"Bank": "Bank", "Year {year}": "Jaar {year}"})
    env = Environment(autoescape=True)
    i18n.install(env)
    page = env.from_string('<h1>{{ _("Year {year}", year=y) }}</h1>')
    assert page.render(lang="nl", y="<1>") == "<h1>Jaar &lt;1&gt;</h1>"
    with pytest.raises(RuntimeError, match="without a language"):
        page.render(y=1)


# ---------------------------------------------------------------------------
# An engine's messages: printed as written, shown translated
# ---------------------------------------------------------------------------


def test_an_engine_message_prints_what_the_engine_always_printed():
    found = i18n.M_("{n} documents have no entity linked", n=3)
    assert found == "3 documents have no entity linked"
    assert isinstance(found, str) and hash(found) == hash("3 documents have no entity linked")
    assert json.dumps({"details": found}) == '{"details": "3 documents have no entity linked"}'
    assert {found: 1}["3 documents have no entity linked"] == 1
    assert type(found + "!") is str and type(f"{found}") is str


def test_an_engine_message_written_in_french_keeps_its_french(locales):
    _write(locales, "nl", "Nederlands", {"Year {year} is closed": "Boekjaar {year} is afgesloten"})
    found = i18n.M_("Year {year} is closed", fr="Exercice {year} clôturé", year=2024)
    assert found == "Exercice 2024 clôturé"
    assert found.render("en") == "Year 2024 is closed"
    assert found.render("fr") == "Exercice 2024 clôturé"
    assert found.render("nl") == "Boekjaar 2024 is afgesloten"


def test_an_engine_message_renders_its_messages_and_falls_back_to_english(locales):
    _write(
        locales, "fr", "Français", {"Blocked: {why}": "Bloqué : {why}", "no rate": "pas de taux"}
    )
    found = i18n.M_("Blocked: {why}", why=i18n.M_("no rate"))
    assert found.render("fr") == "Bloqué : pas de taux"
    assert i18n.translate("fr", "Blocked: {why}", why=i18n.M_("no rate")) == found.render("fr")
    assert i18n.M_("Untranslated {x}", x=1).render("fr") == "Untranslated 1"
    joined = i18n.join_messages("; ", [i18n.M_("no rate"), "data"])
    assert joined == "no rate; data" and joined.render("fr") == "pas de taux; data"
    assert i18n.localize_data("fr", {"a": [found, 1], "b": ("x",)}) == {
        "a": ["Bloqué : pas de taux", 1],
        "b": ["x"],
    }


def test_a_page_shows_an_engine_message_in_its_language(locales):
    _write(locales, "fr", "Français", {"{n} unbooked": "{n} non comptabilisées", "Bank": "Banque"})
    env = Environment(autoescape=True)
    i18n.install(env)
    found = i18n.M_("{n} unbooked", n="<2>")
    page = env.from_string("<p>{{ m }}</p><i>{{ m | tojson }}</i><b>{{ _(m) | tojson }}</b>")
    assert page.render(lang="fr", m=found) == (
        "<p>&lt;2&gt; non comptabilisées</p>"
        '<i>"\\u003c2\\u003e unbooked"</i>'
        '<b>"\\u003c2\\u003e non comptabilis\\u00e9es"</b>'
    )
    assert env.from_string("{{ m }}").render(m=found) == "&lt;2&gt; unbooked"
    assert env.from_string("{{ x }}|{{ n }}").render(lang="fr", x="Bank", n=None) == "Bank|None"
    with pytest.raises(TypeError, match="already holds"):
        i18n.translate("fr", found, n=1)


def test_engine_marks_are_read_and_their_french_checked():
    source = (
        'a = M_("Closed {year}", year=y)\n'
        'b = M_("Closed", fr="Clôturé")\n'
        'c = M_("Due {d}", fr="Dû {date}", d=x)\n'
    )
    found = list(i18n.python_uses(source, "m.py"))
    assert [(u.key, u.names, u.own) for u in found] == [
        ("Closed {year}", frozenset({"year"}), frozenset()),
        ("Closed", frozenset(), frozenset({"fr"})),
        ("Due {d}", frozenset({"d"}), frozenset({"fr"})),
    ]
    assert i18n.call_problems(found) == [
        "m.py:3: its fr= text: its {placeholders} differ from the English"
    ]
    assert i18n.own_languages(found) == {"Closed": frozenset({"fr"}), "Due {d}": frozenset({"fr"})}


def test_a_message_written_in_french_in_the_code_needs_no_french_catalogue_entry(locales):
    _write(locales, "fr", "Français", {"Closed": "Clôturé"})
    _write(locales, "nl", "Nederlands", {"Closed": "Afgesloten"})
    used, own = {"Closed": ["m.py:1"]}, {"Closed": frozenset({"fr"})}
    assert i18n.check(used, own) == ["fr: 'Closed' is written in the code (fr=): remove it"]
    _write(locales, "fr", "Français", {})
    i18n.catalogues.cache_clear()
    assert i18n.check(used, own) == []


# ---------------------------------------------------------------------------
# What the checks catch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("english", "translation", "problem"),
    [
        ("Bank", "", "not translated"),
        ("Year {year}", "Année", "placeholders"),
        ("Year {year}", "Année {annee}", "placeholders"),
        ("Year {year}", "Année {year} {", "does not format"),
        ("<strong>Bank</strong>", "Banque", "tags"),
        ("Bank & cash", "Banque &amp; caisse", "plain text"),
    ],
)
def test_a_wrong_translation_is_named(english, translation, problem):
    assert problem in " ".join(i18n.translation_problems(english, translation))


def test_an_html_message_may_drop_its_entities():
    assert i18n.translation_problems("Journal &amp; Ledger", "Journal et grand livre") == []


def test_a_call_must_fill_exactly_the_placeholders():
    source = '{{ _("Year {year}") }} {{ _("Year {year}", year=1, extra=2) }} {{ _("Ok {a}", a=1) }}'
    problems = i18n.call_problems(list(i18n.template_uses(source, "t.html")))
    assert len(problems) == 2 and all("Year {year}" in p for p in problems)


def test_python_marks_are_read():
    source = (
        'x = N_("Marked")\n'
        'y = _t(request, "Translated {n}", n=1)\n'
        'z = i18n.translate(lang, "Called", ctx="here")\n'
        "w = _t(request, label)\n"
    )
    found = {use.key: use.names for use in i18n.python_uses(source)}
    assert found == {
        "Marked": None,
        "Translated {n}": frozenset({"n"}),
        "here\x04Called": frozenset(),
    }


def test_a_stale_or_missing_message_is_named(locales):
    _write(locales, "fr", "Français", {"Old": "Ancien"})
    problems = i18n.check({"New": ["page.html:1"]})
    assert "fr: missing 'New' (used at page.html:1)" in problems
    assert "fr: 'Old' is no longer used: remove it" in problems


# ---------------------------------------------------------------------------
# Adding a language
# ---------------------------------------------------------------------------


def test_a_new_language_is_one_file(locales, monkeypatch):
    monkeypatch.setattr(i18n, "used_messages", lambda: {"Bank": ["x"], "Year {year}": ["y"]})
    path = i18n.update("de")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {"language": "de", "messages": {"Bank": "", "Year {year}": ""}}
    data = {"language": "Deutsch", "messages": {"Bank": "Bank", "Year {year}": "Jahr {year}"}}
    path.write_text(json.dumps(data), encoding="utf-8")
    i18n.catalogues.cache_clear()
    assert ("de", "Deutsch") in i18n.languages()
    assert i18n.translate("de", "Year {year}", year=2024) == "Jahr 2024"
    i18n.update("de")
    assert json.loads(path.read_text(encoding="utf-8"))["messages"]["Bank"] == "Bank"


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("fr.json", "{not json"),
        ("fr.json", json.dumps({"messages": {}})),
        ("fr.json", json.dumps({"language": " ", "messages": {}})),
        ("fr.json", json.dumps({"language": "Français", "messages": {"a": 1}})),
        ("en.json", json.dumps({"language": "English", "messages": {}})),
        ("French.json", json.dumps({"language": "Français", "messages": {}})),
    ],
)
def test_a_file_that_is_not_a_catalogue_is_refused(locales, name, content):
    (locales / name).write_text(content, encoding="utf-8")
    with pytest.raises(i18n.CatalogueError):
        i18n.catalogues()


# ---------------------------------------------------------------------------
# The pages
# ---------------------------------------------------------------------------


@pytest.fixture
def site(tmp_path, monkeypatch):
    """An app with a superuser, on a database file of its own."""
    from komptine.auth import hash_password, save_users

    db_file = tmp_path / "i18n.db"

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
    save_users(
        {
            "boss": {"password": hash_password("pw"), "role": "superuser"},
        }
    )

    from fastapi.testclient import TestClient

    from komptine.api import create_app

    with TestClient(create_app(), base_url="https://testserver") as client:
        yield client


def test_a_page_is_in_english_without_a_choice(site):
    page = site.get("/dashboard/bank", auth=("boss", "pw")).text
    assert '<html lang="en">' in page
    assert '<div class="nav-group-title">Reconcile</div>' in page
    assert 'aria-pressed="true">EN</button>' in page


@pytest.mark.parametrize(
    ("code", "label"), [("fr", "Rapprocher"), ("nl", "Afstemmen"), ("en", "Reconcile")]
)
def test_a_page_follows_the_switch_s_cookie(site, code, label):
    site.cookies.set("komptine_lang", code)
    page = site.get("/dashboard/bank", auth=("boss", "pw")).text
    assert f'<html lang="{code}">' in page
    assert f'<div class="nav-group-title">{label}</div>' in page
    assert f'aria-pressed="true">{code.upper()}</button>' in page


def test_a_language_the_dashboard_does_not_speak_shows_english(site):
    site.cookies.set("komptine_lang", "xx")
    assert '<html lang="en">' in site.get("/dashboard/bank", auth=("boss", "pw")).text


def test_the_switch_writes_the_deployment_s_cookie(site):
    page = site.get("/dashboard/bank", auth=("boss", "pw")).text
    assert 'document.cookie = "komptine_lang" + ' in page


def test_a_document_is_a_piece(site):
    """The glossary's Document → « Pièce » on the supporting documents' labels."""
    assert i18n.translate("fr", "Document type") == "Type de pièce"
    assert i18n.translate("fr", "Document {id}", id="abc") == "Pièce abc"
    nav = "<span>{label}</span>"
    site.cookies.set("komptine_lang", "fr")
    page = site.get("/dashboard/bank?year=2024", auth=("boss", "pw")).text
    assert nav.format(label="Pièces") in page
    assert nav.format(label="Documents") not in page


def test_the_login_page_follows_the_switch(site):
    assert '<label for="username">Username</label>' in site.get("/login").text
    site.cookies.set("komptine_lang", "nl")
    page = site.get("/login").text
    assert '<label for="username">Gebruikersnaam</label>' in page
    failed = site.post("/login", data={"username": "boss", "password": "no"})
    assert failed.status_code == 401
    assert "Ongeldige gebruikersnaam of wachtwoord" in failed.text


def test_a_message_from_the_route_follows_the_switch(site):
    site.cookies.set("komptine_lang", "fr")
    response = site.get("/dashboard/biztax/fill-sheet?year=all", auth=("boss", "pw"))
    assert response.status_code == 400
    assert response.text == "Choisissez d&#x27;abord une année précise."


# ---------------------------------------------------------------------------
# The engines' messages on the pages, the API unchanged
# ---------------------------------------------------------------------------


def test_a_page_shows_an_engine_label_in_the_reader_s_language(site):
    url = "/dashboard/vat/grid-detail?year=2025&period=1&grid=54"
    assert "Output VAT" in site.get(url, auth=("boss", "pw")).text
    site.cookies.set("komptine_lang", "fr")
    assert i18n.translate("fr", "Output VAT") in site.get(url, auth=("boss", "pw")).text
    site.cookies.set("komptine_lang", "nl")
    assert i18n.translate("nl", "Output VAT") in site.get(url, auth=("boss", "pw")).text


def test_the_sanity_page_s_checks_follow_the_switch_and_the_api_keeps_its_text(site, tmp_path):
    conn = sqlite3.connect(tmp_path / "i18n.db")
    (code,) = conn.execute("SELECT code FROM accounts ORDER BY code LIMIT 1").fetchone()
    conn.execute(
        "INSERT INTO journal_entries (id, entry_date, journal_code, description)"
        " VALUES (1, '2025-03-01', 'OD', 'unbalanced')"
    )
    conn.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit) VALUES (1, ?, '10.00')",
        (code,),
    )
    conn.commit()
    conn.close()
    site.cookies.set("komptine_lang", "nl")
    checks = site.get("/dashboard/sanity/checks?year=2025", auth=("boss", "pw")).json()["checks"]
    names = {check["name"] for check in checks}
    assert i18n.translate("nl", "Balanced entries") in names
    assert "Balanced entries" not in names
    api = site.get("/fiscal-periods/readiness-check?year=2025", auth=("boss", "pw")).json()
    page = site.get("/dashboard/year-end/readiness-check?year=2025", auth=("boss", "pw")).json()
    assert api["ready"] == page["ready"]
    api_rows = api["errors"] + api["warnings"]
    page_rows = page["errors"] + page["warnings"]
    assert api_rows, "an empty year has checks to report"
    for english, dutch in zip(api_rows, page_rows, strict=True):
        assert dutch["name"] == i18n.translate("nl", english["name"]) != english["name"]


def test_every_engine_message_s_french_is_written_once():
    """A message that carries its own French (``fr=``) has none in the French catalogue,
    and the French catalogue translates every other one: ``check`` proves both."""
    own = i18n.own_languages()
    assert own, "the engines write French messages"
    french = i18n.catalogues()["fr"].messages
    assert not [key for key, languages in own.items() if "fr" in languages and key in french]
