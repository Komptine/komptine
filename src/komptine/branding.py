"""The name a deployment shows: ``KOMPTINE_DISPLAY_NAME``, « Komptine » by default.

The program is komptine: its package, its command, its environment variables, its module
paths and its machine identifiers say so on every deployment. What a person sees takes the
display name instead, set per deployment, so that a deployment that ran under another name
keeps showing that name after an upgrade:

- the web interface: titles, menu, the login page, every note and message a page shows;
- the messages a person reads, whoever prints them (the CLI, the API, a page): errors,
  warnings, the notes of a fill sheet, the audit's checks;
- the files it generates: the SAF-T's software fields, the workbook's « Source » line, the
  Intervat declarant references;
- what the browser keeps for it: the session cookie, the remembered year and language, and
  the pages' stored filters are named after the display name (« Compta Exemple » gives
  ``compta_exemple_session``), so a deployment that keeps its name keeps everyone signed in.

What one types or a program parses keeps the program's name: the commands
(``komptine vat prepare``), the variables (``KOMPTINE_AUTH``), module paths, file and
folder names, format identifiers (``komptine-doctor/1``), the logs, the CLI's help and the
API's documentation for agents (``/guide``, the routes' texts).
"""

from __future__ import annotations

import os
import re
import unicodedata

DISPLAY_NAME_ENV = "KOMPTINE_DISPLAY_NAME"
DEFAULT_DISPLAY_NAME = "Komptine"
MAX_LENGTH = 40

#: Plain text: letters and digits of any script, inner spaces, hyphens, dots and the
#: typographic apostrophe; a letter or digit first and last. Nothing a page, an XML file
#: or an HTTP header would have to escape (no < > & " ' \ or control character).
_PLAIN = re.compile(r"[^\W_](?:[^\W_]| |-|\.|’)*")


class DisplayNameError(ValueError):
    """``KOMPTINE_DISPLAY_NAME`` is not a name a deployment can show."""


def _check(name: str) -> str:
    if not name:
        raise DisplayNameError(f"{DISPLAY_NAME_ENV} is empty: give the name to show, or unset it")
    if len(name) > MAX_LENGTH:
        raise DisplayNameError(f"{DISPLAY_NAME_ENV} is longer than {MAX_LENGTH} characters")
    if not _PLAIN.fullmatch(name):
        raise DisplayNameError(
            f"{DISPLAY_NAME_ENV}={name!r} is not plain text: letters, digits, spaces, '-', '.'"
            " and '’' only, starting and ending with a letter or a digit"
        )
    if not _slug(name):
        raise DisplayNameError(
            f"{DISPLAY_NAME_ENV}={name!r} holds no Latin letter or digit: the browser's cookie"
            " is named after it"
        )
    return name


def _slug(name: str) -> str:
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "_", folded.lower()).strip("_")


def display_name() -> str:
    """The name this deployment shows (``KOMPTINE_DISPLAY_NAME``, else « Komptine »).

    Read on every call, so that a value set after import (``compta``, a test) holds.
    Raises :class:`DisplayNameError` on a value that is not plain text. An accent typed as
    a letter and a combining mark (NFD, as some systems store it) is composed first (NFC).
    """
    raw = os.environ.get(DISPLAY_NAME_ENV)
    if raw is None:
        return DEFAULT_DISPLAY_NAME
    return _check(unicodedata.normalize("NFC", raw.strip()))


def name_slug() -> str:
    """The display name as an identifier for the browser: « Komptine » → ``komptine``,
    « Compta Exemple » → ``compta_exemple``. Prefixes the cookies and stored filters."""
    return _slug(display_name())


def session_cookie() -> str:
    """The session cookie's name: ``<slug>_session`` (``komptine_session`` by default)."""
    return f"{name_slug()}_session"


def year_cookie() -> str:
    """The cookie that remembers the dashboard's year: ``<slug>_year``."""
    return f"{name_slug()}_year"


def lang_cookie() -> str:
    """The cookie that remembers the dashboard's language: ``<slug>_lang``."""
    return f"{name_slug()}_lang"


def check_display_name() -> None:
    """Refuse to start on an invalid display name (raises :class:`DisplayNameError`)."""
    display_name()


def install(env) -> None:
    """Give a Jinja environment ``display_name()`` and ``name_slug()``."""
    env.globals["display_name"] = display_name
    env.globals["name_slug"] = name_slug
