"""The languages of the web dashboard: English, French and Dutch, one file per language.

The pages are written in English, in the templates and in ``dashboard.py``: English is the
source language and has no catalogue. Every other language is one file,
``locales/<code>.json``::

    {"language": "Français", "messages": {"Bank": "Banque", "Year {year}": "Année {year}"}}

``language`` is the language's own name, which the switch shows; ``messages`` maps each
English message to its translation. A template marks a message with ``_("Bank")``; Python
translates one with :func:`translate` and marks a message written in one place and
translated in another with :func:`N_`.

A message holds ``{name}`` placeholders, filled from the call's keywords
(``_("Year {year}", year=year)``); one that a page's script fills is passed as itself
(``_("{n} selected", n="{n}") | tojson``, then ``.replace("{n}", …)`` in the script).
A message holding a tag or an entity (``<strong>``, ``&amp;``) is HTML, and so is its
translation; any other is plain text, escaped like data. Two meanings of one English
message are told apart with ``ctx`` (``_("Account", ctx="user")``); the catalogue keys it
``user\\x04Account``, as gettext does.

Adding a language is adding one file: ``python -m komptine.i18n update <code>`` writes
``locales/<code>.json`` with every message the pages use, the ones to translate empty; fill
them in and set ``language``. The switch lists it at once. ``tests/test_i18n.py`` refuses a
catalogue with a message missing, empty, no longer used, or whose placeholders or tags
differ from the English.

The switch at the top right of every page writes the choice in a cookie
(:func:`komptine.branding.lang_cookie`). Without one a page is in English.

A message an engine writes (an audit check, a warning, a blocker) is made with :func:`M_`:
a :class:`Message`, the very string the engine always wrote, so the CLI and the API print it
unchanged, which also carries its English text and values. A page shows it in the reader's
language: the dashboard's templates translate every :class:`Message` they output, and
``dashboard._t`` and ``_()`` accept one. An engine whose text is French gives its English as
the message and its own French as ``fr=``, which the CLI and the API keep printing.

What is not translated: the name of an account or a rubric (data), the official forms' codes,
the files komptine generates. ``design/i18n.md`` gives the reasons.
"""

from __future__ import annotations

import ast
import functools
import json
import re
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from jinja2 import Environment, nodes, pass_context
from markupsafe import Markup

from komptine.branding import lang_cookie

if TYPE_CHECKING:
    from jinja2.runtime import Context
    from starlette.requests import Request

SOURCE_LANGUAGE = "en"
SOURCE_LANGUAGE_NAME = "English"
DEFAULT_LANGUAGE = "en"

PACKAGE_DIR = Path(__file__).parent
LOCALES_DIR = PACKAGE_DIR / "locales"
TEMPLATES_DIR = PACKAGE_DIR / "templates"

#: gettext's separator between a message's context and the message.
CONTEXT_SEPARATOR = "\x04"

_LANGUAGE_CODE = re.compile(r"[a-z]{2,3}")
_HTML = re.compile(r"<[A-Za-z/!]|&(?:[A-Za-z][A-Za-z0-9]*|#[0-9]+|#[xX][0-9A-Fa-f]+);")
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_TAG = re.compile(r"</?([A-Za-z][A-Za-z0-9]*)")


class CatalogueError(ValueError):
    """A file in ``locales/`` that is not a catalogue the dashboard can read."""


@dataclass(frozen=True)
class Catalogue:
    """One language: its code, its own name, and its translations keyed by English message."""

    code: str
    name: str
    messages: dict[str, str]


def _read_catalogue(path: Path) -> Catalogue:
    code = path.stem
    if not _LANGUAGE_CODE.fullmatch(code) or code == SOURCE_LANGUAGE:
        raise CatalogueError(
            f"{path.name}: a catalogue is named after its language's ISO 639 code, in lower"
            f" case, and {SOURCE_LANGUAGE} is the source language, which has none"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CatalogueError(f"{path.name}: not JSON ({exc})") from exc
    if not isinstance(data, dict) or set(data) != {"language", "messages"}:
        raise CatalogueError(f'{path.name}: expected {{"language": ..., "messages": {{...}}}}')
    name, messages = data["language"], data["messages"]
    if not isinstance(name, str) or not name.strip():
        raise CatalogueError(f"{path.name}: 'language' is the language's own name")
    if not isinstance(messages, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in messages.items()
    ):
        raise CatalogueError(f"{path.name}: 'messages' maps each English message to a string")
    return Catalogue(code, name.strip(), messages)


@functools.cache
def catalogues() -> dict[str, Catalogue]:
    """Every language the dashboard speaks, by code: English, then each file in ``locales/``."""
    found = {SOURCE_LANGUAGE: Catalogue(SOURCE_LANGUAGE, SOURCE_LANGUAGE_NAME, {})}
    for path in sorted(LOCALES_DIR.glob("*.json")):
        catalogue = _read_catalogue(path)
        found[catalogue.code] = catalogue
    return found


def languages() -> list[tuple[str, str]]:
    """``(code, own name)`` of each language, English first, then by code: the switch's order."""
    found = catalogues()
    order = sorted(found, key=lambda code: (code != SOURCE_LANGUAGE, code))
    return [(code, found[code].name) for code in order]


def is_language(code: object) -> bool:
    """Whether ``code`` names a language the dashboard speaks."""
    return isinstance(code, str) and code in catalogues()


def is_html(message: str) -> bool:
    """Whether a message is HTML (holds a tag or an entity) rather than plain text."""
    return _HTML.search(message) is not None


def message_key(message: str, ctx: str | None = None) -> str:
    """The catalogue's key for a message: the message, after its context if it has one."""
    return f"{ctx}{CONTEXT_SEPARATOR}{message}" if ctx else message


def translate(lang: str, message: str, /, *, ctx: str | None = None, **values: object) -> str:
    """``message`` in language ``lang``, its ``{name}`` placeholders filled from ``values``.

    A message without a translation shows in English: ``tests/test_i18n.py`` keeps every
    shipped catalogue complete. An HTML message comes back as :class:`~markupsafe.Markup`,
    its values escaped; a plain one as a string, which the template escapes.
    """
    if isinstance(message, Message):
        if ctx is not None or values:
            raise TypeError("an engine's Message already holds its context and its values")
        return message.render(lang)
    text = catalogues()[lang].messages.get(message_key(message, ctx)) or message
    if is_html(message):
        text = Markup(text)
    if not values:
        return text
    return text.format(**{name: localize(lang, value) for name, value in values.items()})


def N_(message: str) -> str:  # noqa: N802 - gettext's name for "mark, translate later"
    """Mark a message written here and translated where it is shown (``_(label)``)."""
    return message


class Message(str):
    """A message an engine writes, as it always wrote it, that a page shows translated.

    It *is* the engine's string: comparisons, dictionary keys, JSON and the CLI see the same
    text as before. It also keeps the English message, its context, its values and the
    engine's own text in another language (``own``), from which :meth:`render` writes it in
    any language. Whatever builds a new string from it (concatenation, an f-string,
    ``str.join``, a database round trip) gives a plain string, shown as it is: build the
    whole sentence with :func:`M_`, a list with :func:`join_messages`.
    """

    english: str
    ctx: str | None
    values: dict[str, object]
    own: dict[str, str]

    def render(self, lang: str) -> str:
        """The message in language ``lang``, its values rendered in it too."""
        template = self.own.get(lang)
        if template is None:
            template = catalogues()[lang].messages.get(message_key(self.english, self.ctx))
        if not template:
            template = self.english
        if is_html(self.english):
            template = Markup(template)
        if not self.values:
            return template
        return template.format(**{k: localize(lang, v) for k, v in self.values.items()})


class _JoinedMessages(Message):
    separator: str
    parts: tuple[object, ...]

    def render(self, lang: str) -> str:
        return self.separator.join(str(localize(lang, part)) for part in self.parts)


def M_(  # noqa: N802 - a marker, like N_
    message: str, /, *, ctx: str | None = None, fr: str | None = None, **values: object
) -> Message:
    """An engine's message: ``message`` (English) with its ``{name}`` placeholders filled.

    The result prints as ``message`` formatted, or as ``fr`` formatted when the engine's own
    text is French (``M_("Year {year} is closed", fr="Exercice {year} clôturé", year=y)``),
    so the CLI and the API keep printing what they printed. A page shows it in its reader's
    language. A value is formatted as an f-string's ``{value}`` would: format a number or a
    ``!r`` in the call (``amount=f"{x:.2f}"``), never in the placeholder.
    """
    source = message if fr is None else fr
    found = Message(source.format(**values) if values else source)
    found.english = message
    found.ctx = ctx
    found.values = values
    found.own = {} if fr is None else {"fr": fr}
    return found


def join_messages(separator: str, parts: Iterable[object]) -> Message:
    """``separator.join(parts)``, each part a :class:`Message` translated where it is shown."""
    parts = tuple(parts)
    found = _JoinedMessages(separator.join(str(part) for part in parts))
    found.english = str(found)
    found.ctx = None
    found.values = {}
    found.own = {}
    found.separator = separator
    found.parts = parts
    return found


def localize(lang: str, value: object) -> object:
    """``value`` for a page in ``lang``: a :class:`Message` rendered, anything else as it is."""
    return value.render(lang) if isinstance(value, Message) else value


def localize_data(lang: str, data: object) -> object:
    """``data`` (dicts, lists, tuples) with every :class:`Message` in it rendered in ``lang``:
    for the JSON a page's script fetches and shows."""
    if isinstance(data, Message):
        return data.render(lang)
    if isinstance(data, dict):
        return {key: localize_data(lang, value) for key, value in data.items()}
    if isinstance(data, list | tuple):
        return [localize_data(lang, value) for value in data]
    return data


def request_language(request: Request) -> str:
    """The language of the request's page: the switch's cookie, else English."""
    cached = getattr(request.state, "lang", None)
    if cached is not None:
        return cached
    chosen = request.cookies.get(lang_cookie())
    lang = chosen if is_language(chosen) else DEFAULT_LANGUAGE
    request.state.lang = lang
    return lang


def template_context(request: Request) -> dict:
    """What every page's template gets (a Starlette context processor): the page's language,
    the languages the switch offers and the cookie it writes."""
    return {
        "lang": request_language(request),
        "languages": languages(),
        "lang_cookie": lang_cookie(),
    }


@pass_context
def _gettext(context: Context, message: str, /, *, ctx: str | None = None, **values: object):
    lang = context.get("lang")
    if lang is None:
        raise RuntimeError(
            "a template translated a message without a language: render it through the"
            " dashboard's templates, and import a macro that translates 'with context'"
        )
    return translate(lang, message, ctx=ctx, **values)


@pass_context
def _finalize(context: Context, value: object) -> object:
    if isinstance(value, Message):
        lang = context.get("lang")
        # A macro imported without context has no language: the engine's text, as printed.
        return value if lang is None else value.render(lang)
    return value


def install(env: Environment) -> None:
    """Give a Jinja environment ``_()`` (``{{ _("Bank") }}``, ``{{ _("Year {year}", year=y) }}``)
    and translate every engine :class:`Message` its templates output (``{{ check.details }}``).
    A filter applied first (``| tojson``, ``| truncate``) sees the engine's text: write
    ``_(value) | tojson``."""
    if env.finalize is not None:
        raise RuntimeError("this Jinja environment already has a finalize")
    env.globals["_"] = _gettext
    env.finalize = _finalize


# --------------------------------------------------------------------------------------------
# The messages the pages use, for the tests and for ``python -m komptine.i18n``
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Use:
    """One place a message is translated: its catalogue key, and the values the call fills.

    ``names`` is ``None`` where the call cannot be read: values passed as ``**mapping``, or a
    message marked with :func:`N_` and translated elsewhere.
    """

    where: str
    key: str
    names: frozenset[str] | None
    #: The languages the call writes itself (``M_(…, fr="…")``): no catalogue translates it.
    own: frozenset[str] = frozenset()
    #: The call's own text in those languages, when it is a literal, to check its placeholders.
    own_texts: tuple[tuple[str, str], ...] = ()


def _key(message: object, ctx: object) -> str | None:
    if not isinstance(message, str):
        return None
    return message_key(message, ctx if isinstance(ctx, str) else None)


def template_uses(source: str, where: str = "<template>") -> Iterator[Use]:
    """Each ``_("…")`` whose message is a literal, in a template's source."""
    for call in Environment().parse(source).find_all(nodes.Call):
        if not (isinstance(call.node, nodes.Name) and call.node.name == "_" and call.args):
            continue
        first = call.args[0]
        ctx = next((kw.value for kw in call.kwargs if kw.key == "ctx"), None)
        key = _key(
            first.value if isinstance(first, nodes.Const) else None,
            ctx.value if isinstance(ctx, nodes.Const) else None,
        )
        if key is None:
            continue
        names = (
            None
            if call.dyn_kwargs is not None
            else frozenset(kw.key for kw in call.kwargs if kw.key != "ctx")
        )
        yield Use(f"{where}:{call.lineno}", key, names)


#: Python callables whose argument at this position is a message.
_PYTHON_MARKERS = {"N_": 0, "M_": 0, "translate": 1, "_t": 1}
#: Keywords of :func:`M_` that are not values.
_OWN_LANGUAGES = ("fr",)


def python_uses(source: str, where: str = "<python>") -> Iterator[Use]:
    """Each literal message a Python source marks (:func:`N_`) or translates."""
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        position = _PYTHON_MARKERS.get(name)
        if position is None or len(node.args) <= position:
            continue
        message = node.args[position]
        ctx = next((kw.value for kw in node.keywords if kw.arg == "ctx"), None)
        key = _key(
            message.value if isinstance(message, ast.Constant) else None,
            ctx.value if isinstance(ctx, ast.Constant) else None,
        )
        if key is None:
            continue
        unreadable = name == "N_" or any(kw.arg is None for kw in node.keywords)
        own = {
            kw.arg: kw.value for kw in node.keywords if name == "M_" and kw.arg in _OWN_LANGUAGES
        }
        skip = {"ctx", *own}
        names = (
            None if unreadable else frozenset(kw.arg for kw in node.keywords if kw.arg not in skip)
        )
        own_texts = tuple(
            (code, text.value)
            for code, text in sorted(own.items())
            if isinstance(text, ast.Constant) and isinstance(text.value, str)
        )
        yield Use(f"{where}:{node.lineno}", key, names, frozenset(own), own_texts)


def uses() -> list[Use]:
    """Every place the pages translate a literal message: the templates, then the code."""
    found: list[Use] = []
    for path in sorted(TEMPLATES_DIR.rglob("*.html")):
        where = path.relative_to(PACKAGE_DIR).as_posix()
        found += template_uses(path.read_text(encoding="utf-8"), where)
    for path in sorted(PACKAGE_DIR.rglob("*.py")):
        where = path.relative_to(PACKAGE_DIR).as_posix()
        found += python_uses(path.read_text(encoding="utf-8"), where)
    return found


def used_messages() -> dict[str, list[str]]:
    """Every message the pages use, keyed as in a catalogue, with where each is used."""
    used: dict[str, list[str]] = {}
    for use in uses():
        used.setdefault(use.key, []).append(use.where)
    return used


def own_languages(found: list[Use] | None = None) -> dict[str, frozenset[str]]:
    """The messages that every use writes itself in some language (``M_(…, fr="…")``), with
    those languages: their catalogues do not translate them."""
    own: dict[str, frozenset[str]] = {}
    for use in uses() if found is None else found:
        own[use.key] = own[use.key] & use.own if use.key in own else use.own
    return {key: languages for key, languages in own.items() if languages}


def call_problems(found: list[Use] | None = None) -> list[str]:
    """Each call whose values do not fill its message's placeholders exactly."""
    problems = []
    for use in uses() if found is None else found:
        wanted = set(_PLACEHOLDER.findall(_english(use.key)))
        for code, text in use.own_texts:
            problems += [
                f"{use.where}: its {code}= text: {p}" for p in translation_problems(use.key, text)
            ]
        if use.names is None:
            continue
        if wanted != use.names:
            problems.append(
                f"{use.where}: {_english(use.key)!r} has placeholders {sorted(wanted)}"
                f" but the call passes {sorted(use.names)}"
            )
    return problems


def _english(key: str) -> str:
    return key.split(CONTEXT_SEPARATOR, 1)[-1]


def translation_problems(key: str, translation: str) -> list[str]:
    """What is wrong with one translation of the English message keyed ``key``."""
    english = _english(key)
    if not translation.strip():
        return ["not translated"]
    problems = []
    if set(_PLACEHOLDER.findall(english)) != set(_PLACEHOLDER.findall(translation)):
        problems.append("its {placeholders} differ from the English")
    else:
        try:
            translation.format(**dict.fromkeys(_PLACEHOLDER.findall(english), ""))
        except (IndexError, KeyError, ValueError) as exc:
            problems.append(f"it does not format ({exc}): write a brace as {{{{ or }}}}")
    if is_html(english):
        if sorted(_TAG.findall(english)) != sorted(_TAG.findall(translation)):
            problems.append("its tags differ from the English")
    elif is_html(translation):
        problems.append("the English is plain text: no tag or entity (write the character)")
    return problems


def check(
    used: dict[str, list[str]] | None = None, own: dict[str, frozenset[str]] | None = None
) -> list[str]:
    """Every problem of every catalogue against the messages the pages use (none = ready)."""
    if used is None:
        found = uses()
        used = {}
        for use in found:
            used.setdefault(use.key, []).append(use.where)
        own = own_languages(found)
    own = {} if own is None else own
    problems = []
    for code, catalogue in sorted(catalogues().items()):
        if code == SOURCE_LANGUAGE:
            continue
        for key in sorted(used):
            if key not in catalogue.messages and code not in own.get(key, ()):
                problems.append(f"{code}: missing {key!r} (used at {used[key][0]})")
        for key, translation in sorted(catalogue.messages.items()):
            if key not in used:
                problems.append(f"{code}: {key!r} is no longer used: remove it")
                continue
            if code in own.get(key, ()):
                problems.append(f"{code}: {key!r} is written in the code (fr=): remove it")
                continue
            problems += [f"{code}: {key!r}: {p}" for p in translation_problems(key, translation)]
    return problems


def update(code: str) -> Path:
    """Write ``locales/<code>.json`` with every used message: kept if translated, else empty."""
    if not _LANGUAGE_CODE.fullmatch(code) or code == SOURCE_LANGUAGE:
        raise CatalogueError(f"{code!r}: give a language's ISO 639 code other than 'en'")
    path = LOCALES_DIR / f"{code}.json"
    current = _read_catalogue(path) if path.exists() else Catalogue(code, code, {})
    own = own_languages()
    keys = {key for key in used_messages() if code not in own.get(key, ())}
    messages = {key: current.messages.get(key, "") for key in sorted(keys)}
    data = {"language": current.name, "messages": messages}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    catalogues.cache_clear()
    return path


def main(argv: list[str]) -> int:
    """``python -m komptine.i18n check`` | ``update <code>``."""
    if argv == ["check"]:
        problems = call_problems() + check()
        print("\n".join(problems) if problems else "Every catalogue is complete.")
        return 1 if problems else 0
    if len(argv) == 2 and argv[0] == "update":
        path = update(argv[1])
        empty = sum(1 for v in _read_catalogue(path).messages.values() if not v)
        print(f"{path}: {empty} message(s) to translate.")
        return 0
    print("usage: python -m komptine.i18n check | update <code>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
