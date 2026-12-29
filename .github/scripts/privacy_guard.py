"""Privacy guard: no client data may enter the repository through a pull request.

Run by CI on every pull request (`.github/workflows/privacy.yml`), and locally before pushing:

    python .github/scripts/privacy_guard.py --base origin/master

A pull request from a fork adds ``--from-fork``, as CI does for one. With ``--all`` the guard
reads every file of the tree instead, as CI does on every push to master.

On a pull request it reads every commit the branch adds, never the history before it: each
commit's message, the names of its author and committer, and the whole content of each file the
commit adds or changes, taken from git's objects. A file the branch deletes or moves later is
read all the same, and neither `.gitattributes` nor a diff driver can hide what a file holds. It
fails on:

* a file of a kind that carries client documents or data (PDF, image, SVG, spreadsheet,
  database, SQL, JSON or log file, XBRL/XML filing, iXBRL, notebook, e-mail, archive, key,
  environment file, users file), or any binary file, outside the paths the allowlist admits;
* an IBAN, a Belgian enterprise/VAT number or a Belgian national register number (NISS),
  that passes its check digits, however it is spaced, dotted, dashed or slashed, with or
  without `BE` — unless the allowlist names that exact value as synthetic or public;
* a structured communication (`+++123/4567/89002+++`) that passes its check digits, which names
  one payment, under the same condition;
* something that looks like a credential (Anthropic, GitHub, AWS/R2 or Turso token, private key,
  a filled-in secret variable in any syntax, a password in a URL, a Slack webhook, a key beside
  an access-key or secret name), or a production database or bucket address;
* an e-mail address outside the reserved example domains, an absolute home directory;
* a document carried by text: a base64 `data:` URI, a long base64 run or a block of base64
  lines, inline XBRL facts in an HTML file;
* once the allowlist names the identities that may commit (`identity:` lines, the noreply
  addresses of the accounts that commit here), a commit whose author or committer is
  anyone else: a commit keeps its addresses for good. From a fork (``--from-fork``) a commit
  may carry instead any GitHub noreply address an account can have, and GitHub itself as the
  committer of what is done on its website — never a person's or a company's own address;
* a commit whose author or committer line cannot be read;
* from a fork, a commit that does not hold `.github/` as the base it builds on does, however
  the path is spelled and whatever merge brought it there: the checks, the workflows that run
  them and the allowlist are the maintainers'. So are the settings an agent runs with
  (`.mcp.json`, `.claude.json`, `.claude/settings*`).

This guard is the only gate. CI runs this script as the base branch has it now, not as the
branch or the commit it started from has it: a branch cannot weaken the check that runs on it,
nor keep an older one.

The allowlist (`.github/privacy-allowlist.txt`) is the base branch's too, as it stands, never
the branch's. A branch of the repository that changes it fails until a code owner of the
allowlist (`.github/CODEOWNERS`, as the base branch has it) has approved its latest commit; CI
passes the approvals with `--approved-by`. A fork's change to it is never taken.

Values are printed masked. Names of real people and companies cannot be recognised by a pattern:
the reviewers look for those.
"""

from __future__ import annotations

import argparse
import codecs
import difflib
import fnmatch
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path

ALLOWLIST = ".github/privacy-allowlist.txt"
CODEOWNERS = ".github/CODEOWNERS"

#: Kinds of file that carry documents or data rather than code.
BLOCKED_EXTENSIONS = {
    # scans, images, office documents, notebooks, iXBRL renderings
    ".pdf", ".png", ".jpg", ".jpeg", ".jfif", ".gif", ".heic", ".heif", ".avif", ".tif",
    ".tiff", ".webp", ".bmp", ".svg", ".svgz", ".psd", ".doc", ".docx", ".odt", ".rtf",
    ".pages", ".ppt", ".pptx", ".odp", ".key", ".xhtml", ".ipynb",
    # spreadsheets, statements, filings, data, logs
    ".xlsx", ".xlsm", ".xls", ".ods", ".numbers", ".csv", ".tsv", ".xbrl", ".xml", ".coda",
    ".cod", ".sta", ".mt940", ".ofx", ".qif", ".db", ".sqlite", ".sqlite3", ".dump", ".bak",
    ".parquet", ".pkl", ".pickle", ".log", ".json", ".jsonl", ".ndjson", ".sql",
    # mail, archives, keys
    ".eml", ".msg", ".mbox", ".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".xz",
    ".pem", ".p12", ".pfx", ".jks", ".kdbx", ".gpg",
}  # fmt: skip

#: IBAN length per country (the ISO 13616 registry). A candidate is cut at its country's length,
#: so a word or a number written right after it ("… 7034 EUR", "…7034_2024") cannot hide it.
_IBAN_LENGTHS = {
    "AD": 24, "AE": 23, "AL": 28, "AT": 20, "AZ": 28, "BA": 20, "BE": 16, "BG": 22, "BH": 22,
    "BI": 27, "BR": 29, "BY": 28, "CH": 21, "CR": 22, "CY": 28, "CZ": 24, "DE": 22, "DJ": 27,
    "DK": 18, "DO": 28, "EE": 20, "EG": 29, "ES": 24, "FI": 18, "FK": 18, "FO": 18, "FR": 27,
    "GB": 22, "GE": 22, "GI": 23, "GL": 18, "GR": 27, "GT": 28, "HN": 28, "HR": 21, "HU": 28,
    "IE": 22, "IL": 23, "IQ": 23, "IS": 26, "IT": 27, "JO": 30, "KW": 30, "KZ": 20, "LB": 28,
    "LC": 32, "LI": 21, "LT": 20, "LU": 20, "LV": 21, "LY": 25, "MC": 27, "MD": 24, "ME": 22,
    "MK": 19, "MN": 20, "MR": 27, "MT": 31, "MU": 30, "NI": 28, "NL": 18, "NO": 15, "OM": 23,
    "PK": 24, "PL": 28, "PS": 29, "PT": 25, "QA": 29, "RO": 24, "RS": 22, "RU": 33, "SA": 24,
    "SC": 31, "SD": 18, "SE": 24, "SI": 19, "SK": 24, "SM": 27, "SO": 23, "ST": 25, "SV": 28,
    "TL": 23, "TN": 24, "TR": 26, "UA": 29, "VA": 22, "VG": 24, "XK": 20, "YE": 30,
}  # fmt: skip

# An IBAN starts with its country and check digits, glued to anything but a letter.
_IBAN_START = re.compile(r"(?<![A-Za-z])([A-Za-z]{2})(\d\d)")
# A hash (an MD5 document id, a commit id) is not an identifier, whatever its characters spell.
_HASH = re.compile(r"[0-9a-f]{32,}")
# Between the groups of a number: any width of space, a tab, a hyphen or a dash, repeated.
_DASHES = "-‐‑‒–"
_SEP = r"[\s\-‐-–]"
# Between the digit groups of an enterprise or national register number: a space, a dash, a
# dot or a slash (0123.456.749, 0123/456/749, YYMMDD/XXX/CC).
_GROUP_SEP = rf"(?:{_SEP}|[./])"
_ENTERPRISE_PATTERNS = (
    # BE0123456749, be 0123.456.749, BE 123 456 749 (nine digits, the old spelling), BE 0123/456/749
    re.compile(
        rf"(?<![A-Za-z])[Bb][Ee](?:{_SEP}|[.:])*"
        rf"([01]?\d{{3}}{_GROUP_SEP}*\d{{3}}{_GROUP_SEP}*\d{{3}})(?!\d)"
    ),
    # 0123.456.749, 0123 456 749, 0123-456-749, 0123/456/749, and the nine digits 123.456.749
    re.compile(rf"(?<![\d.,])([01]?\d{{3}}{_GROUP_SEP}+\d{{3}}{_GROUP_SEP}+\d{{3}})(?!\d|[.,]\d)"),
    # 0123456749: ten bare digits, starting with 0 or 1; or nine (123456749). Not the id of
    # a GitHub account in its noreply address (`123456749+login@users.noreply.github.com`,
    # which GitHub writes in a `Co-authored-by:` trailer): one id in 97 has the right key.
    re.compile(
        r"(?<![\d.+/])([01]\d{9}|\d{9})"
        r"(?![\d./]|\+[^@\s]*@(?i:users\.noreply\.github\.com))"
    ),
)
# A run of digit groups, one space, dash, dot or slash between two of them: a national register
# number is read out of consecutive groups whose lengths are a way of writing it
# (YYMMDDXXXCC, YYMMDD-XXX-CC, YY.MM.DD-XXX.CC, YYMMDD XXXCC, YY.MM.DD-XXXCC, YYMMDD/XXX/CC).
#: A structured communication in its printed form: 3, 4 and 5 digits between slashes.
_STRUCTURED = re.compile(r"(?<![\d/])(\d{3})/(\d{4})/(\d{5})(?![\d/])")
_DIGIT_RUN = re.compile(rf"(?<![\d.,])\d+(?:{_GROUP_SEP}\d+)*")
_NISS_GROUPINGS = {(11,), (6, 5), (6, 3, 2), (2, 2, 2, 3, 2), (2, 2, 2, 5)}

#: The names a secret goes by: the env variables komptine reads, boto3's keyword arguments, and
#: any name ending in a secret key, a password or a token (KOMPTINE_SECRET_KEY, password, TOKEN).
_SECRET_NAME = (
    r"[A-Za-z0-9_]*(?:SECRET_ACCESS_KEY|ACCESS_KEY_ID|SECRET_KEY|API_KEY|PASSWORD|PASSWD|TOKEN)"
)

_PATTERNS = {
    "Anthropic API key": re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
    "GitHub token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"),
    "AWS/R2 access key": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "JWT (e.g. a Turso token)": re.compile(
        r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    ),
    # komptine's own secret variables, filled in with any value; any other secret name in any
    # syntax (NAME=value, NAME: value, "NAME": "value", name="value", env["NAME"] = "value",
    # setenv("NAME", "value")): a value of twelve characters or more, with a digit, that is
    # neither code (os.environ[...]) nor the name of another variable. After a comma the value
    # is quoted, so that prose ("invalid token", retries=3) is not taken for one.
    "filled-in secret variable": re.compile(
        r"\b(?:TURSO_AUTH_TOKEN|R2_SECRET_ACCESS_KEY|R2_ACCESS_KEY_ID|ANTHROPIC_API_KEY|"
        r"GITHUB_ISSUES_TOKEN|INTERCOMPANY_AUTH_TOKEN)\s*=\s*['\"]?[A-Za-z0-9_\-./+=]{12,}"
        rf"|(?i:\b{_SECRET_NAME}\b)['\"]?\]?[ \t]*(?:(?:=>|[=:])[ \t]*['\"]?|,[ \t]*['\"])"
        r"(?![A-Z][A-Z0-9_]*(?![A-Za-z0-9_\-./+=]))(?=[A-Za-z_\-./+=]*[0-9])"
        r"[A-Za-z0-9_\-./+=]{12,}(?![A-Za-z0-9_\-./+=(\[])"
    ),
    # scheme://user:password@host, unless the password is a placeholder (${VAR}, <password>,
    # {password}, %s, ***, the word itself) or the host a reserved name.
    "password in a URL": re.compile(
        r"\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s/:@'\"<>]*:"
        r"(?![$<{%\[*]|(?i:pass(?:word|wd)?|pwd|secret|token|changeme|x+)@)[^\s/@'\"<>]+@"
        r"(?!localhost\b|[A-Za-z0-9.\-]*\.(?:example|test|invalid|localhost)\b)[A-Za-z0-9]"
    ),
    "Slack webhook": re.compile(
        r"\bhooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9_/+\-]{20,}"
    ),
    # A test or an example uses a reserved domain (libsql://db.example); a turso.io host is a
    # real database, whatever its name.
    "production database address": re.compile(
        r"\blibsql://(?![A-Za-z0-9.-]*\.(?:example|test|invalid|localhost)\b)(?!localhost\b)"
        r"[A-Za-z0-9.-]+|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.turso\.io\b"
    ),
    # An account's R2 endpoint, also in a jurisdiction (<account>.eu.r2…), or its public bucket.
    "production bucket address": re.compile(
        r"(?i)\b[a-f0-9]{32}\.(?:[a-z0-9-]+\.)?r2\.cloudflarestorage\.com\b"
        r"|\bpub-[a-f0-9]{32}\.r2\.dev\b"
    ),
    "absolute home directory": re.compile(
        r"/home/[a-z][a-z0-9_-]*/|/Users/[A-Za-z][\w.-]*/|[A-Za-z]:\\Users\\[A-Za-z][\w.-]*"
    ),
}
#: An R2 key id (32 hex), an R2 secret (64 hex), an AWS secret (40 characters of base64), as a
#: credential when an access-key or secret name sits on its line or the line above.
_HEX_KEY = re.compile(r"(?<![0-9A-Za-z])(?:[0-9A-Fa-f]{64}|[0-9A-Fa-f]{32})(?![0-9A-Za-z])")
_BASE64_KEY = re.compile(r"(?<![A-Za-z0-9/+])[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=])")
_KEY_CONTEXT = re.compile(
    r"(?i)access[\W_]{0,3}key|key[\W_]{0,3}id|secret(?!ar)|(?<![a-z])aws(?![a-z])|credential"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)\b")
#: Domains an example address may use (RFC 2606 and the like), and project addresses.
_EMAIL_DOMAINS_OK = re.compile(
    r"(?:^|\.)(?:example\.(?:com|org|net)|example|test|invalid|localhost|"
    r"users\.noreply\.github\.com)$|^anthropic\.com$",
    re.IGNORECASE,
)
#: A document carried by text: a base64 data: URI, a long base64 run, a block of base64 lines
#: (MIME, PEM, a wrapped string literal), inline XBRL facts.
_DATA_URI = re.compile(r"(?i)\bdata:[a-z0-9.+-]+/[a-z0-9.+-]+(?:;[a-z0-9.+-]+=[^;,\s]+)*;base64,")
_BASE64_RUN = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{100,}={0,2}")
_BASE64_LINE = re.compile(
    r"""[ \t]*[bB]?["']?([A-Za-z0-9+/]{60,}={0,2})["']?[ \t]*[,)+\\]?[ \t]*"""
)
_IXBRL = re.compile(
    r"(?i)<ix:(?:nonfraction|nonnumeric|header|references|resources|continuation)\b"
    r"|xbrl\.org/2013/inlinexbrl"
)

# Never in text: the control characters other than tab, line feed, VT, form feed and CR.
_CONTROLS = re.compile("[\x00-\x08\x0e-\x1f\x7f]")
_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)


@dataclass(frozen=True)
class Finding:
    path: str | None  # None: the finding is in the message of ``commit``
    line: int | None
    kind: str
    value: str
    commit: str | None = None

    def render(self) -> str:
        if self.path is None and self.line is None:
            where = f"commit {self.commit[:12]}"
        elif self.path is None:
            where = f"commit {self.commit[:12]}, message line {self.line}"
        else:
            where = f"{self.path}:{self.line}" if self.line else self.path
            if self.commit:
                where += f" (commit {self.commit[:12]})"
        return f"{where}: {self.kind}{f' {mask(self.value)}' if self.value else ''}"


def mask(value: str) -> str:
    compact = "".join(value.split())
    if len(compact) <= 6:
        return "…"
    return f"{compact[:4]}…{compact[-2:]}"


def _compact(value: str) -> str:
    return "".join(ch for ch in value.upper() if ch.isascii() and ch.isalnum())


def iban_is_valid(candidate: str) -> bool:
    """ISO 13616 check digits: the rearranged number is 1 modulo 97."""
    iban = _compact(candidate)
    if not (15 <= len(iban) <= 34 and iban[:2].isalpha() and iban[2:4].isdigit()):
        return False
    rearranged = iban[4:] + iban[:4]
    digits = "".join(str(int(ch, 36)) for ch in rearranged)
    return int(digits) % 97 == 1


def enterprise_number_is_valid(candidate: str) -> bool:
    """A Belgian enterprise number: 10 digits, the last two the modulo-97 key."""
    digits = re.sub(r"\D", "", candidate)
    if len(digits) == 9:
        digits = "0" + digits
    if len(digits) != 10 or digits[0] not in "01":
        return False
    return 97 - int(digits[:8]) % 97 == int(digits[8:])


def national_number_is_valid(candidate: str) -> bool:
    """A Belgian national register number (NISS): YYMMDD, a serial, a modulo-97 key.

    The key is 97 minus the remainder of the first nine digits, or of the same digits
    after a 2 for a birth from 2000 on. A bis number adds 20 or 40 to the month, and an
    unknown month or day is written 00.
    """
    digits = re.sub(r"\D", "", candidate)
    if len(digits) != 11:
        return False
    month, day = int(digits[2:4]), int(digits[4:6])
    if month > 52 or month % 20 > 12 or day > 31:
        return False
    key = int(digits[9:])
    return key in (97 - int(digits[:9]) % 97, 97 - int("2" + digits[:9]) % 97)


def structured_communication_is_valid(candidate: str) -> bool:
    """Twelve digits whose last two are the first ten modulo 97 (97 for a zero)."""
    digits = "".join(ch for ch in candidate if ch.isdigit())
    return len(digits) == 12 and int(digits[10:]) == (int(digits[:10]) % 97 or 97)


def _normalised(value: str) -> str:
    """An identifier as the allowlist compares it: letters and digits in capitals, and an
    enterprise number as its ten digits, without BE."""
    compact = _compact(value)
    if re.fullmatch(r"(?:BE)?[01]?\d{9}", compact):
        return compact.removeprefix("BE").rjust(10, "0")
    return compact


def _path_matches(pattern: str, path: str) -> bool:
    """A glob in which ``*`` and ``?`` stay within one directory: segment by segment."""
    parts, names = pattern.split("/"), path.split("/")
    return len(parts) == len(names) and all(map(fnmatch.fnmatchcase, names, parts))


@dataclass(frozen=True)
class Allowlist:
    paths: tuple[str, ...]
    values: frozenset[str]
    #: The e-mail addresses that may author or commit; empty, nobody's is checked.
    identities: frozenset[str] = frozenset()

    @classmethod
    def parse(cls, text: str, source: str = ALLOWLIST) -> Allowlist:
        paths: list[str] = []
        values: set[str] = set()
        identities: set[str] = set()
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            kind, _, rest = line.partition(":")
            if kind == "path" and rest.strip():
                paths.append(rest.strip())
            elif kind == "value" and rest.strip():
                values.add(_normalised(rest))
            elif kind == "identity" and "@" in rest:
                identities.add(rest.strip().lower())
            else:
                raise ValueError(f"{source}: cannot read line {raw!r}")
        return cls(tuple(paths), frozenset(values), frozenset(identities))

    @classmethod
    def read(cls, path: Path) -> Allowlist:
        return cls.parse(path.read_text(encoding="utf-8") if path.is_file() else "", str(path))

    def admits_path(self, path: str) -> bool:
        return any(_path_matches(pattern, path) for pattern in self.paths)

    def admits_value(self, value: str) -> bool:
        return _normalised(value) in self.values


def _owner_pattern_matches(pattern: str, path: str) -> bool:
    """A CODEOWNERS pattern (gitignore-like) against a path of the repository."""
    body = pattern.strip("/")
    regex = "".join(
        {"**": ".*", "*": "[^/]*", "?": "[^/]"}.get(token, re.escape(token))
        for token in re.split(r"(\*\*|\*|\?)", body)
    )
    if "/" not in pattern.rstrip("/"):  # a bare name matches at any depth
        regex = "(?:.*/)?" + regex
    if pattern.endswith("/"):
        regex += "/.*"
    elif not re.search(r"[*?]", body.rsplit("/", 1)[-1]):
        regex += "(?:/.*)?"  # a plain name also covers what is under it
    return re.fullmatch(regex, path) is not None


def code_owners(text: str, path: str) -> frozenset[str]:
    """The GitHub users a CODEOWNERS file makes owners of ``path``: the last matching line wins."""
    owners: frozenset[str] = frozenset()
    for raw in text.splitlines():
        pattern, *names = raw.split("#", 1)[0].split() or [""]
        if pattern and _owner_pattern_matches(pattern, path):
            owners = frozenset(n[1:] for n in names if n.startswith("@") and "/" not in n)
    return owners


def _blocked_file(path: str) -> str | None:
    name = path.rsplit("/", 1)[-1].lower()
    if name.startswith("users") and name.endswith(".json"):
        return "users file"
    if (name == ".env" or name.endswith(".env") or name.startswith(".env.")) and (
        name != ".env.example"
    ):
        return "environment file"
    suffix = "." + name.rsplit(".", 1)[-1] if "." in name else ""
    if suffix in BLOCKED_EXTENSIONS:
        return f"{suffix} file"
    return None


def _is_separator(ch: str) -> bool:
    return ch.isspace() or ch in _DASHES or ch == "."


def _in_hash(position: int, hashes: list[tuple[int, int]]) -> bool:
    return any(start <= position < end for start, end in hashes)


def _mixed(token: str) -> bool:
    """Upper case, lower case and digits: what base64 of a document always holds."""
    return (
        any(c.isupper() for c in token)
        and any(c.islower() for c in token)
        and any(c.isdigit() for c in token)
    )


def _ibans(text: str, hashes: list[tuple[int, int]]) -> list[str]:
    """The IBANs of ``text`` whose check digits are right, compact and in capitals.

    Compact (``BE68539007547034``) or in groups of four separated by spaces (any number of
    them, as ``pdftotext -layout`` writes), tabs, dots or dashes, in either case. The search
    resumes right after each candidate's country and check digits, so a second IBAN glued to
    or following the first is read on its own.
    """
    found = []
    for match in _IBAN_START.finditer(text):
        length = _IBAN_LENGTHS.get(match.group(1).upper())
        if length is None or _in_hash(match.start(), hashes):
            continue
        compact, i = match.group(0).upper(), match.end()
        while len(compact) < length and i < len(text):
            if text[i].isascii() and text[i].isalnum():
                compact += text[i].upper()
                i += 1
            elif _is_separator(text[i]) and len(compact) % 4 == 0:
                while i < len(text) and _is_separator(text[i]):
                    i += 1
            else:
                break
        if len(compact) == length and iban_is_valid(compact):
            found.append(compact)
    return found


def _enterprise_numbers(text: str, hashes: list[tuple[int, int]]) -> list[str]:
    """The Belgian enterprise numbers of ``text`` whose key is right, as ten digits."""
    found: list[str] = []
    for pattern in _ENTERPRISE_PATTERNS:
        for match in pattern.finditer(text):
            digits = re.sub(r"\D", "", match.group(1)).rjust(10, "0")
            if (
                digits not in found
                and not _in_hash(match.start(), hashes)
                and enterprise_number_is_valid(digits)
            ):
                found.append(digits)
    return found


def _national_numbers(text: str, hashes: list[tuple[int, int]]) -> list[str]:
    """The Belgian national register numbers of ``text`` whose key is right, as eleven digits."""
    found: list[str] = []
    for match in _DIGIT_RUN.finditer(text):
        if _in_hash(match.start(), hashes):
            continue
        groups = re.split(_GROUP_SEP, match.group(0))
        for index in range(len(groups)):
            for grouping in _NISS_GROUPINGS:
                part = groups[index : index + len(grouping)]
                digits = "".join(part)
                if (
                    tuple(map(len, part)) == grouping
                    and digits not in found
                    and national_number_is_valid(digits)
                ):
                    found.append(digits)
    return found


def _keys(text: str, before: str) -> list[str]:
    """Key-shaped values of ``text`` with an access-key or secret name beside them: on their
    line, or on the line above it (``before``)."""
    found = []
    for pattern, needs_mixed in ((_HEX_KEY, False), (_BASE64_KEY, True)):
        for match in pattern.finditer(text):
            if needs_mixed and not _mixed(match.group(0)):
                continue
            around = f"{before} {text[: match.start()]} {text[match.end() :]}"
            if _KEY_CONTEXT.search(around):
                found.append(match.group(0))
    return found


def scan_line(
    path: str | None, number: int, text: str, allow: Allowlist, before: str = ""
) -> list[Finding]:
    """The client identifiers, credentials and documents one line carries.

    ``before`` is the line above it, where the name of a key on this line may stand.
    """
    if not text.isascii():  # zero-width and other invisible characters split nothing
        text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    findings: list[Finding] = []
    for kind, pattern in _PATTERNS.items():
        for match in pattern.finditer(text):
            findings.append(Finding(path, number, kind, match.group(0)))
    for match in _EMAIL_RE.finditer(text):
        if not _EMAIL_DOMAINS_OK.search(match.group(1)) and not allow.admits_value(match.group(0)):
            findings.append(Finding(path, number, "e-mail address", match.group(0)))
    hashes = [match.span() for match in _HASH.finditer(text)]
    for value in _ibans(text, hashes):
        if not allow.admits_value(value):
            findings.append(Finding(path, number, "IBAN", value))
    for value in _enterprise_numbers(text, hashes):
        if not allow.admits_value(value):
            findings.append(Finding(path, number, "Belgian enterprise/VAT number", value))
    for value in _national_numbers(text, hashes):
        if not allow.admits_value(value):
            findings.append(Finding(path, number, "Belgian national register number", value))
    for match in _STRUCTURED.finditer(text):
        value = match.group(0)
        if structured_communication_is_valid(value) and not allow.admits_value(value):
            findings.append(Finding(path, number, "structured communication", value))
    for value in _keys(text, before):
        if not allow.admits_value(value):
            findings.append(Finding(path, number, "access key or secret", value))
    for match in _DATA_URI.finditer(text):
        findings.append(Finding(path, number, "embedded document (data: URI)", match.group(0)))
    for match in _BASE64_RUN.finditer(text):
        if _mixed(match.group(0)):
            findings.append(Finding(path, number, "embedded document (base64)", match.group(0)))
    if (path or "").lower().endswith((".html", ".htm")) and _IXBRL.search(text):
        findings.append(Finding(path, number, "inline XBRL document", ""))
    return findings


def _base64_line(line: str) -> str | None:
    """The base64 a line of a block carries (60 characters or more, mixed), or None."""
    encoded = _BASE64_LINE.fullmatch(line.rstrip("\r"))
    return encoded.group(1) if encoded and _mixed(encoded.group(1)) else None


def scan_lines(
    path: str | None, lines: list[str], added: set[int], allow: Allowlist
) -> list[Finding]:
    """What the ``added`` lines of ``lines`` (their indexes) carry: each line, read with the
    line above it, and every block of three base64 lines or more that holds one of them."""
    findings = [
        finding
        for i in sorted(added)
        for finding in scan_line(path, i + 1, lines[i], allow, lines[i - 1] if i else "")
    ]
    block: list[int] = []
    for i, line in enumerate([*lines, ""]):  # the empty line ends the last block
        if _base64_line(line) is not None:
            block.append(i)
            continue
        touched = sorted(added.intersection(block))
        if len(block) >= 3 and touched:
            value = _base64_line(lines[touched[0]]) or ""
            findings.append(Finding(path, touched[0] + 1, "embedded document (base64)", value))
        block = []
    return findings


def text_of(data: bytes | None) -> str | None:
    """A file's text, or None for a binary file: one that holds a control character.

    UTF-8, UTF-16 or UTF-32 after a byte-order mark, or else legacy text (Latin-1, Windows-1252),
    read as Latin-1, which keeps every ASCII letter and digit where it is.
    """
    if data is None:
        return None
    for bom, codec in _BOMS:
        if data.startswith(bom):
            try:
                text = data[len(bom) :].decode(codec)
            except UnicodeDecodeError:
                return None
            break
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
    return None if _CONTROLS.search(text) else text


def _lines(text: str) -> list[str]:
    """Lines split on '\\n' only: a CR, a form feed or a U+2028 stays inside its line."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def _added(old: list[str] | None, new: list[str]) -> set[int]:
    """The indexes of the lines of ``new`` that are not lines of ``old``."""
    if old is None:
        return set(range(len(new)))
    opcodes = difflib.SequenceMatcher(None, old, new).get_opcodes()
    return {j for tag, _i1, _i2, j1, j2 in opcodes if tag != "equal" for j in range(j1, j2)}


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout


class _Objects:
    """Blobs and commits, read through one ``git cat-file --batch``."""

    def __init__(self, repo: Path) -> None:
        self._git = subprocess.Popen(
            ["git", "cat-file", "--batch"], cwd=repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )

    def __enter__(self) -> _Objects:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._git.stdin.close()
        self._git.stdout.close()
        self._git.wait()

    def read(self, name: str) -> bytes | None:
        """The content of the object ``name`` (an id or ``rev:path``), or None if there is none."""
        self._git.stdin.write(name.encode() + b"\n")
        self._git.stdin.flush()
        header = self._git.stdout.readline()
        if header.endswith((b" missing\n", b" ambiguous\n")):
            return None
        _oid, _type, size = header.split()
        data = self._git.stdout.read(int(size))
        self._git.stdout.read(1)  # the newline after the content
        return data

    def text(self, name: str) -> str | None:
        return text_of(self.read(name))


#: What follows `author ` or `committer ` in a commit: the name, the address, the date. Git
#: takes the first `<…>` of the line for the address, where a looser pattern would take the
#: last: a line that is not exactly this one is reported, never guessed at.
_IDENTITY = re.compile(rb"([^<>\n]*)<([^<>\n]*)> \d+ [+-]\d{4}")
#: The address GitHub gives an account that keeps its own private: `ID+login@…`, or the older
#: `login@…`; an app's login ends in `[bot]`. A login is letters and digits, with single
#: hyphens inside: an address no account can have (a first and a last name with a dot) is not
#: one.
_GITHUB_NOREPLY = re.compile(
    r"(?:\d+\+)?[a-z0-9]+(?:-[a-z0-9]+)*(?:\[bot\])?@users\.noreply\.github\.com", re.IGNORECASE
)
#: GitHub's own address: the committer of what is done on its website (a suggestion applied, a
#: branch updated with its base), never an author.
_GITHUB_ITSELF = re.compile(r"noreply@github\.com", re.IGNORECASE)
_NOT_NAMED = "is none of the allowlist's identities"
_NOT_NOREPLY = "has no GitHub noreply address"
#: The checks, the workflows that run them and the allowlist: `.github/CODEOWNERS` names who
#: owns them.
_CHECKS = ".github"
_NOT_A_FORKS = "changed by a pull request from a fork: the checks are the maintainers'"
#: What an agent reads in a checkout before anything else, and acts on: the commands to run
#: (hooks, servers) and where to send its key.
_AGENT_SETTINGS = (
    "changed by a pull request from a fork: the settings an agent runs with are the maintainers'"
)


def _folded(name: str) -> str:
    """One name of a path as a file system that folds names holds it (NTFS, APFS, HFS+):
    without invisible characters, an NTFS stream (``name:stream``) or trailing dots and
    spaces, and in one case."""
    visible = "".join(ch for ch in name if unicodedata.category(ch) != "Cf")
    # Upper case first, as NTFS folds: a dotless ı is an I there.
    return visible.split(":", 1)[0].rstrip(". ").upper().lower()


def _maintainers_own(path: str) -> str | None:
    """Why a pull request from a fork may not change ``path``, or None if it may.

    `.github` is matched as any file system resolves it, its short NTFS name included
    (``GITHUB~1``): on Windows or macOS a checkout writes `.GitHub/x` into `.github/`. In its
    place, a file, a link or a submodule counts too.
    """
    *folders, name = map(_folded, re.split(r"[/\\]", path))
    top = folders[0] if folders else name
    if top == _CHECKS or re.fullmatch(r"github~\d+", top):
        return _NOT_A_FORKS
    if name in (".mcp.json", ".claude.json") or (
        folders[-1:] == [".claude"] and name.startswith("settings")
    ):
        return _AGENT_SETTINGS
    return None


def _may_commit(role: str, email: str, allow: Allowlist, from_fork: bool) -> bool:
    if email.lower() in allow.identities:
        return True
    if not from_fork:
        return False
    return bool(
        _GITHUB_NOREPLY.fullmatch(email)
        or (role == "committer" and _GITHUB_ITSELF.fullmatch(email))
    )


def _identities(headers: bytes, allow: Allowlist, from_fork: bool = False) -> list[Finding]:
    """What is wrong with the author and the committer of a commit.

    Their names are read like a line of the message: a commit keeps them for good, like its
    addresses. Who may be either: on a branch of the repository, only those the allowlist's
    identities name, so that an account a maintainer did not mean to commit with never signs a
    commit; from a fork, one of them or anyone under a GitHub noreply address, GitHub itself
    being allowed as the committer. Nobody's address is checked until the allowlist names an
    identity. A commit that does not hold one line for each, written as git writes it, is
    reported: what cannot be read is not passed.
    """
    why = _NOT_NOREPLY if from_fork else _NOT_NAMED
    found: list[Finding] = []
    for role in ("author", "committer"):
        lines = re.findall(rb"^%b (.*)$" % role.encode(), headers, re.M)
        identity = _IDENTITY.fullmatch(lines[0]) if len(lines) == 1 else None
        if identity is None:
            found.append(Finding(None, None, f"{role} line cannot be read", ""))
            continue
        name, email = (part.decode("utf-8", "replace").strip() for part in identity.groups())
        found += [
            replace(finding, line=None, kind=f"{role}'s name: {finding.kind}")
            for finding in scan_line(None, 0, name, allow)
        ]
        if allow.identities and not _may_commit(role, email, allow, from_fork):
            found.append(Finding(None, None, f"{role} {why}", email))
    return found


def _commits(repo: Path, base: str, head: str) -> list[tuple[str, list[str]]]:
    """``(commit, parents)`` for every commit of ``base..head``, oldest first."""
    out = _git(repo, "rev-list", "--reverse", "--topo-order", "--parents", f"{base}..{head}")
    return [
        (sha, parents) for sha, *parents in (line.split() for line in out.decode().splitlines())
    ]


def _tree_changes(repo: Path, parent: str | None, commit: str) -> dict[str, tuple[str, ...]]:
    """``path: (status, new mode, old blob, new blob)`` of what ``commit`` changes from ``parent``.

    No rename detection: a moved file is a new file, read whole.
    """
    args = ["diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", "--no-commit-id"]
    out = _git(repo, *args, *([parent, commit] if parent else ["--root", commit]))
    fields = out.split(b"\0")[:-1]  # every field ends with a NUL
    changes = {}
    for meta, path in zip(fields[0::2], fields[1::2], strict=True):
        _old_mode, new_mode, old, new, status = meta.removeprefix(b":").decode().split()
        changes[path.decode("utf-8", "replace")] = (status[0], new_mode, old, new)
    return changes


def _maintainers_paths(repo: Path, base: str, commit: str) -> list[tuple[str, str]]:
    """The maintainers' paths that ``commit`` does not hold as the base it builds on does (its
    merge base with ``base``), each with the reason.

    Compared with that base and not with the commit's parents: a merge that keeps the fork's
    side of `.github/` (``git merge -s ours``), or takes it from an older base, differs there
    from one of its parents in nothing. A branch updated with its base holds the base's files,
    and reports nothing.
    """
    builds_on = subprocess.run(["git", "merge-base", base, commit], cwd=repo, capture_output=True)
    if builds_on.returncode:  # no history in common: all it holds is its own
        listed = _git(repo, "ls-tree", "-r", "-z", "--name-only", commit).split(b"\0")[:-1]
        paths = [path.decode("utf-8", "replace") for path in listed]
    else:
        paths = list(_tree_changes(repo, builds_on.stdout.decode().strip(), commit))
    return [(path, why) for path in sorted(paths) if (why := _maintainers_own(path))]


def _scan_file(
    objects: _Objects, path: str, status: str, new: str, olds: list[str], allow: Allowlist
) -> list[Finding]:
    """What one file adds, compared with its version in each parent of the commit."""
    if all(old == new for old in olds):
        return []  # only its mode changed
    admitted = allow.admits_path(path)
    kind = _blocked_file(path)
    if kind is not None and not admitted:
        return [Finding(path, None, f"{kind} added ({status})", "")]
    text = objects.text(new)
    if text is None:
        return [] if admitted else [Finding(path, None, f"binary file added ({status})", "")]
    lines = _lines(text)
    added = set(range(len(lines)))
    for old in olds:
        before = None if set(old) == {"0"} else objects.text(old)
        added &= _added(None if before is None else _lines(before), lines)
    return scan_lines(path, lines, added, allow)


def scan(
    repo: Path, base: str, head: str, allow: Allowlist, from_fork: bool = False
) -> list[Finding]:
    """Everything the commits of ``base..head`` add: their messages, who made them and their
    files.

    A merge commit adds only what none of its parents has, so updating a branch with its base
    reports nothing of the base. ``from_fork``: the commits are an outside contributor's, who
    commits under a GitHub noreply address, and none of them holds anything of the
    maintainers' (`.github/`, an agent's settings) otherwise than the base it builds on.
    """
    findings: list[Finding] = []
    seen: set[tuple[str | None, ...]] = set()
    with _Objects(repo) as objects:
        for commit, parents in _commits(repo, base, head):
            headers, _, message = (objects.read(commit) or b"").partition(b"\n\n")
            lines = _lines(message.decode("utf-8", "replace"))
            found = [
                replace(f, commit=commit)
                for f in _identities(headers, allow, from_fork)
                + scan_lines(None, lines, set(range(len(lines))), allow)
            ]
            if from_fork:  # a deletion included
                found += [
                    Finding(path, None, why, "", commit)
                    for path, why in _maintainers_paths(repo, base, commit)
                ]
            changes = [_tree_changes(repo, parent, commit) for parent in parents or [None]]
            for path in sorted(set(changes[0]).intersection(*changes[1:])):
                status, mode, _old, new = changes[0][path]
                if status == "D" or mode == "160000":  # deleted, or a submodule
                    continue
                olds = [change[path][2] for change in changes]
                found += [
                    replace(f, commit=commit)
                    for f in _scan_file(objects, path, status, new, olds, allow)
                ]
            for finding in found:
                key = (finding.path, finding.kind, finding.value)
                if finding.path is None:
                    key += (commit,)
                if key not in seen:
                    seen.add(key)
                    findings.append(finding)
    return findings


def scan_tree(repo: Path, head: str, allow: Allowlist) -> list[Finding]:
    """Everything the files of ``head`` hold, whatever commit brought them."""
    findings: list[Finding] = []
    with _Objects(repo) as objects:
        for entry in _git(repo, "ls-tree", "-r", "-z", head).split(b"\0")[:-1]:
            meta, _, name = entry.partition(b"\t")
            _mode, kind, blob = meta.decode().split()
            if kind == "blob":
                path = name.decode("utf-8", "replace")
                findings += _scan_file(objects, path, "A", blob, ["0" * 40], allow)
    return findings


def _escape(text: str, prop: bool = False) -> str:
    """Escape for a GitHub Actions annotation (a property also escapes ':' and ',')."""
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", default="origin/master", help="Branch the pull request targets.")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--repo", default=".", type=Path)
    parser.add_argument("--all", action="store_true", help="Read every file of --head instead.")
    parser.add_argument(
        "--from-fork",
        action="store_true",
        help="The pull request comes from a fork: its commits carry a GitHub noreply address, "
        "and it changes nothing under .github/ nor an agent's settings.",
    )
    parser.add_argument(
        "--approved-by",
        nargs="*",
        default=[],
        metavar="LOGIN",
        help="GitHub users who approved the latest commit (CI reads them from the pull request).",
    )
    args = parser.parse_args(argv)

    repo = args.repo
    if args.all:
        with _Objects(repo) as objects:
            allow = Allowlist.parse(objects.text(f"{args.head}:{ALLOWLIST}") or "")
        return _report(scan_tree(repo, args.head, allow))
    merge_base = _git(repo, "merge-base", args.base, args.head).decode().strip()
    with _Objects(repo) as objects:
        held = objects.text(f"{args.base}:{ALLOWLIST}")
        before = objects.text(f"{merge_base}:{ALLOWLIST}")
        after = objects.text(f"{args.head}:{ALLOWLIST}")
        # Until the base has a CODEOWNERS, the branch that adds it names the owners.
        owners_file = objects.text(f"{args.base}:{CODEOWNERS}")
        if owners_file is None:
            owners_file = objects.text(f"{args.head}:{CODEOWNERS}") or ""

    findings: list[Finding] = []
    # In force: the allowlist of the base branch as it stands, wherever the branch started. An
    # entry withdrawn since admits nothing more, and an owner removed since approves nothing.
    allowlist = held
    # A fork's change to the allowlist is never taken, whoever approves its pull request: the
    # scan reports it with the rest of `.github/`. A branch whose copy is the base's own brings
    # no change to approve.
    if after not in (before, held) and not args.from_fork:
        owners = sorted(code_owners(owners_file, ALLOWLIST), key=str.lower)
        approvals = {login.lower() for login in args.approved_by}
        approvers = [owner for owner in owners if owner.lower() in approvals]
        if before != held:
            # The branch's copy may still hold what the base has withdrawn.
            why = (
                "changed by this branch, and on the base branch since it started: rebase the "
                "branch, so that a code owner approves the change that merges"
            )
            findings.append(Finding(ALLOWLIST, None, why, ""))
        elif approvers:
            allowlist = after
            print(
                f"::notice file={ALLOWLIST}::The allowlist changes in this pull request: "
                f"{', '.join(f'@{a}' for a in approvers)} approved its latest commit."
            )
        else:
            who = (
                f"a code owner ({', '.join(f'@{o}' for o in owners)}) approves the pull "
                "request's latest commit, then re-runs this check"
                if owners
                else f"{CODEOWNERS} names no owner of it, so nobody can approve the change"
            )
            findings.append(Finding(ALLOWLIST, None, f"changed by this branch: {who}", ""))
    findings += scan(repo, args.base, args.head, Allowlist.parse(allowlist or ""), args.from_fork)
    return _report(findings)


def _report(findings: list[Finding]) -> int:
    """Print the findings as GitHub annotations; the exit status."""
    if not findings:
        print("privacy guard: nothing that looks like client data or a credential.")
        return 0
    for finding in findings:
        where = ""
        if finding.path is not None:
            where = f" file={_escape(finding.path, True)}"
            where += f",line={finding.line}" if finding.line else ""
        print(f"::error{where}::{_escape(finding.render())}")
    print(
        f"privacy guard: {len(findings)} finding(s). Replace client data with synthetic data "
        "(CONTRIBUTING.md). A value or path that is synthetic or public goes in "
        f"{ALLOWLIST}, which a code owner approves."
    )
    if any(finding.kind.endswith(_NOT_NAMED) for finding in findings):
        print(
            "Who commits: a branch of the repository takes the allowlist's identities alone. "
            "For a pull request from a fork, run the guard with --from-fork."
        )
    if any(finding.kind.endswith(_NOT_NOREPLY) for finding in findings):
        print(
            "Who commits: from a fork, a commit carries the GitHub noreply address of your "
            'account (git config user.email "<ID>+<login>@users.noreply.github.com"), as '
            "author and as committer: rewrite the commits that carry another one "
            "(CONTRIBUTING.md, « From a fork »)."
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
