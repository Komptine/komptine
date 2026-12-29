"""The pull-request privacy guard (.github/scripts/privacy_guard.py) and the workflows around it.

Every identifier these tests feed the guard is computed at run time, so that this file itself
carries none for the guard (or gitleaks) to find.
"""

from __future__ import annotations

import base64
import codecs
import gzip
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

_ROOT = Path(__file__).parent.parent
_SCRIPT = _ROOT / ".github" / "scripts" / "privacy_guard.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # its dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


guard = _load("privacy_guard", _SCRIPT)
NOTHING = guard.Allowlist((), frozenset())
#: A secret-shaped value (twelve characters or more, digits among them), put together here.
SECRET = "Zq8" + "x7Lp2" * 3


def iban(country: str, bban: str) -> str:
    """A valid IBAN for ``bban``: the check digits computed per ISO 13616."""
    digits = "".join(str(int(ch, 36)) for ch in bban + country + "00")
    return f"{country}{98 - int(digits) % 97:02d}{bban}"


def enterprise(first_eight: str) -> str:
    """A valid Belgian enterprise number starting with ``first_eight``."""
    return f"{first_eight}{97 - int(first_eight) % 97:02d}"


def national(first_nine: str, *, born_2000: bool = False) -> str:
    """A Belgian national register number starting with ``first_nine``, its key computed."""
    return f"{first_nine}{97 - int(('2' if born_2000 else '') + first_nine) % 97:02d}"


def grouped(value: str, separator: str = " ") -> str:
    return separator.join(value[i : i + 4] for i in range(0, len(value), 4))


def kinds(findings) -> list[str]:
    return [f.kind for f in findings]


# ---------------------------------------------------------------------------
# Identifiers in a line
# ---------------------------------------------------------------------------


def test_check_digits():
    assert guard.iban_is_valid(iban("BE", "735004821066"))
    assert not guard.iban_is_valid(iban("BE", "735004821066")[:-1] + "7")
    assert guard.enterprise_number_is_valid(enterprise("04613820"))
    assert not guard.enterprise_number_is_valid("0461382000")


@pytest.mark.parametrize(
    "spelling",
    [
        lambda n: f"BE{n}",
        lambda n: f"BE {n[:4]}.{n[4:7]}.{n[7:]}",
        lambda n: f"{n[:4]}.{n[4:7]}.{n[7:]}",
        lambda n: n,
        # without BE, with spaces of every width or dashes between the groups
        lambda n: f"{n[:4]} {n[4:7]} {n[7:]}",
        lambda n: f"{n[:4]} {n[4:7]} {n[7:]}",
        lambda n: f"{n[:4]}-{n[4:7]}-{n[7:]}",
        # in small letters, glued to a word, the old nine-digit spelling
        lambda n: f"be {n[:4]} {n[4:7]} {n[7:]}",
        lambda n: f"vat_BE{n}",
        lambda n: f"BE {n[1:4]} {n[4:7]} {n[7:]}",
        # with slashes
        lambda n: f"{n[:4]}/{n[4:7]}/{n[7:]}",
        lambda n: f"BE {n[:4]}/{n[4:7]}/{n[7:]}",
        # the nine digits without BE
        lambda n: n[1:],
        lambda n: f"{n[1:4]}.{n[4:7]}.{n[7:]}",
        lambda n: f"{n[1:4]}/{n[4:7]}/{n[7:]}",
    ],
)
def test_enterprise_numbers_in_every_spelling(spelling):
    number = enterprise("04613820")
    found = guard.scan_line("a.py", 3, f"vat = '{spelling(number)}'", NOTHING)
    assert kinds(found) == ["Belgian enterprise/VAT number"]
    assert found[0].line == 3


@pytest.mark.parametrize(
    "spelling",
    [lambda n: n, lambda n: f"BE{n}", lambda n: f"{n[:4]}.{n[4:7]}.{n[7:]}", lambda n: f"x_{n}"],
)
def test_enterprise_numbers_starting_with_1(spelling):
    number = enterprise("14613820")
    found = guard.scan_line("a.py", 1, f"vat = '{spelling(number)}'", NOTHING)
    assert [(f.kind, f.value) for f in found] == [("Belgian enterprise/VAT number", number)]


@pytest.mark.parametrize(
    "spelling",
    [
        lambda v: v,
        lambda v: f"IBAN {grouped(v)} EUR",
        lambda v: grouped(v, " "),
        lambda v: grouped(v, " "),
        lambda v: grouped(v, "-"),
        lambda v: grouped(v, "   "),
        lambda v: grouped(v).lower(),
        lambda v: v.lower(),
        lambda v: f"account_{v}",
        lambda v: f"ref 2024{v}",
        lambda v: f"{v}_2024",
        lambda v: f"{v[:6]}​{v[6:]}",  # a zero-width space splits nothing
        # dotted, and as pdftotext -layout writes it: a tab or several spaces between groups
        lambda v: grouped(v, "."),
        lambda v: grouped(v, "\t"),
        lambda v: f"IBAN\t{grouped(v[:8])}  {grouped(v[8:])}\tEUR",
    ],
)
@pytest.mark.parametrize(
    "value", [iban("BE", "735004821066"), iban("FR", "20041010050500013M02606")]
)
def test_ibans_in_every_spelling(spelling, value):
    found = guard.scan_line("a.md", 1, spelling(value), NOTHING)
    assert [(f.kind, f.value) for f in found] == [("IBAN", value)]


def test_an_iban_after_an_admitted_one_is_read_too():
    public, client = iban("BE", "539007547034"), iban("BE", "735004821066")
    allow = guard.Allowlist((), frozenset({public}))
    for text in (
        f"{public} {client}",
        f"{public}{client}",
        f"{grouped(public)}, {grouped(client)}",
    ):
        assert [f.value for f in guard.scan_line("a.md", 1, text, allow)] == [client], text


def test_numbers_that_merely_look_alike_pass():
    wrong_key = enterprise("04613820")[:-2] + "00"
    lines = [
        f"vat = 'BE{wrong_key}'",
        "+++090/9337/55494+++",  # no valid check digits
        "amount = 1234567890.12",
        "timestamp = 1761400000",
        "file_id = '0cc175b9c0f1b6a831c399e269772661'",
        # a hash is not an IBAN, whatever its first characters spell
        f"file_id = '{iban('BE', '735004821066').lower()}0cc175b9c0f1b6a8'",
        "phone = '0475 12 34 56'",
        "see de12 for the details",
        "name = de12_value",
    ]
    for line in lines:
        assert guard.scan_line("a.py", 1, line, NOTHING) == [], line


@pytest.mark.parametrize(
    "spelling",
    [
        lambda n: n,
        lambda n: f"{n[:2]}.{n[2:4]}.{n[4:6]}-{n[6:9]}.{n[9:]}",
        lambda n: f"{n[:6]}-{n[6:9]}-{n[9:]}",
        lambda n: f"{n[:6]} {n[6:9]} {n[9:]}",
        lambda n: f"{n[:6]}-{n[6:]}",
        lambda n: f"{n[:6]}/{n[6:9]}/{n[9:]}",
        lambda n: f"niss_{n}",
    ],
)
@pytest.mark.parametrize(
    "number",
    [national("850730033"), national("050101045", born_2000=True), national("854130002")],
)
def test_national_register_numbers_in_every_spelling(spelling, number):
    found = guard.scan_line("a.py", 2, f"x = '{spelling(number)}'", NOTHING)
    assert [(f.kind, f.value) for f in found] == [("Belgian national register number", number)]


def test_what_is_not_a_national_register_number():
    number = national("850730033")
    wrong_key = number[:9] + f"{(int(number[9:]) + 1) % 100:02d}"
    for text in (
        wrong_key,
        national("851330033"),  # no month 13
        "ab" + number + "c" * 30,  # inside a hash
        "1" + number,
        number + "7",
        "+32 470 12 34 56",
    ):
        assert guard.scan_line("a.py", 1, text, NOTHING) == [], text
    assert guard.scan_line("a.py", 1, number, guard.Allowlist((), frozenset({number}))) == []


def test_allowlisted_values_pass():
    number = enterprise("04613820")
    allow = guard.Allowlist((), frozenset({number}))
    assert guard.scan_line("a.py", 1, f"BE{number[:4]}.{number[4:7]}.{number[7:]}", allow) == []
    listed = guard.Allowlist.parse(f"value:BE {number[:4]} {number[4:7]} {number[7:]}\n")
    assert guard.scan_line("a.py", 1, number, listed) == []


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("key = '" + "sk-ant-" + "a1" * 20 + "'", "Anthropic API key"),
        ("token: " + "ghp_" + "b2" * 18, "GitHub token"),
        ("id = " + "AKIA" + "C3D4" * 4, "AWS/R2 access key"),
        ("-----BEGIN " + "RSA PRIVATE KEY-----", "private key"),
        ("eyJ" + "x" * 12 + ".eyJ" + "y" * 12 + "." + "z" * 12, "JWT (e.g. a Turso token)"),
        ("TURSO_AUTH_" + "TOKEN=" + "q" * 20, "filled-in secret variable"),
    ],
)
def test_credentials(text, kind):
    # A token in a variable (token: ghp_…) is a filled-in secret variable as well.
    assert kind in kinds(guard.scan_line(".env.example", 1, text, NOTHING))


def test_empty_secret_variables_pass():
    assert guard.scan_line(".env.example", 1, "TURSO_AUTH_TOKEN=", NOTHING) == []


def test_findings_are_masked():
    value = iban("BE", "735004821066")
    (finding,) = guard.scan_line("a.md", 1, value, NOTHING)
    assert value not in finding.render()
    assert finding.render().endswith(f"{value[:4]}…{value[-2:]}")


def test_the_copy_checks_that_need_no_denylist():
    """Addresses, hosts, home directories, documents carried by text and keys, as the public
    copy finds them: once the repository is public, the guard is the only gate."""
    key = "0f1e2d3c4b5a6978" * 4  # an R2 secret's shape: 64 hex characters
    account = "9a8b7c6d5e4f3021" * 2
    pdf = base64.b64encode(b"%PDF-1.4\n" + bytes(range(256))).decode()
    flagged = {
        "write to " + "someone" + "@" + "corp.be": "e-mail address",
        "DB = 'libsql://" + "books-acme" + ".turso" + ".io'": "production database address",
        "R2_ENDPOINT_URL=https://" + account + ".eu.r2" + ".cloudflarestorage.com": (
            "production bucket address"
        ),
        "see /home/" + "someone/books": "absolute home directory",
        r"see C:\Users" + r"\someone\books": "absolute home directory",
        '<img src="data:' + "application/pdf;base64," + pdf[:40] + '">': (
            "embedded document (data: URI)"
        ),
        "PDF = '" + pdf[:120] + "'": "embedded document (base64)",
        '{"R2_SECRET_ACCESS_KEY": "' + key + '"}': "filled-in secret variable",
        'keys = ("' + key[:32] + '",)  # the secret': "access key or secret",
    }
    for text, kind in flagged.items():
        assert kind in kinds(guard.scan_line("a.py", 1, text, NOTHING)), text
    # a key whose name stands on the line above it
    found = guard.scan_lines("a.py", ["# the bucket's key id:", key[:32]], {1}, NOTHING)
    assert [(f.line, f.kind) for f in found] == [(2, "access key or secret")]
    for text in (
        "write to ops@acme.example or dev@example.org",
        "Co-Authored-By: Claude <noreply@anthropic.com>, 123+someone@users.noreply.github.com",
        "libsql://localhost:8080 and libsql://books.test",
        f'DOC_ID = "{key[:32]}"  # a document id, its file hash',
    ):
        assert guard.scan_line("a.py", 1, text, NOTHING) == [], text
    listed = guard.Allowlist.parse("value:" + "someone" + "@" + "corp.be\n")
    assert guard.scan_line("a.py", 1, "write to " + "someone" + "@" + "corp.be", listed) == []


def test_a_base64_block_is_found_where_a_line_of_it_is_added():
    pdf = base64.b64encode(b"%PDF-1.4\n" + bytes(range(256)) * 4).decode()
    lines = ["PDF = ("] + [f'    "{pdf[i : i + 76]}"' for i in range(0, 76 * 5, 76)] + [")"]
    found = guard.scan_lines("blob.py", lines, {4}, NOTHING)
    assert [(f.line, f.kind) for f in found] == [(5, "embedded document (base64)")]
    assert guard.scan_lines("blob.py", lines, {0, 6}, NOTHING) == []  # its lines, unchanged
    assert guard.scan_lines("blob.py", lines[:3] + [")"], {1, 2}, NOTHING) == []  # two lines


def _both_flag() -> list[str]:
    """Spellings that both checkers refuse."""
    value, number, niss = iban("BE", "735004821066"), enterprise("04613820"), national("850730033")
    host, key = "ledger-db", "0f1e2d3c4b5a6978" * 4
    pdf = base64.b64encode(b"%PDF-1.4\n" + bytes(range(256))).decode()
    return [
        # an IBAN dotted, or as pdftotext -layout writes it
        grouped(value, "."),
        grouped(value, "\t"),
        grouped(value, "  "),
        # an enterprise number with slashes, its nine digits without BE, one starting with 1
        f"{number[:4]}/{number[4:7]}/{number[7:]}",
        f"BE {number[:4]}/{number[4:7]}/{number[7:]}",
        number[1:],
        f"{number[1:4]}.{number[4:7]}.{number[7:]}",
        enterprise("14613820"),
        # a national register number with slashes
        f"{niss[:6]}/{niss[6:9]}/{niss[9:]}",
        # a secret named plainly, in a JSON entry, in a URL, a webhook
        "KOMPTINE_SECRET_KEY=" + SECRET,
        "password = '" + SECRET + "'",
        "TOKEN: " + SECRET,
        'env["DB_PASSWORD"] = "' + SECRET + '"',
        '{"R2_SECRET_ACCESS_KEY": "' + key + '"}',
        f"https://books:{SECRET}@{host}/ledger",
        "https://hooks.slack" + ".com/services/T" + "0" * 8 + "/B" + "1" * 8 + "/" + "x" * 24,
        # hosts, home directories, addresses, documents
        "libsql:" + "//books-acme" + ".turso" + ".io",
        "https://" + "9a8b7c6d5e4f3021" * 2 + ".r2" + ".cloudflarestorage.com",
        "/home/" + "someone/books",
        r"C:\Users" + r"\someone",
        "someone" + "@" + "corp.be",
        '<img src="data:' + 'image/png;base64,iVBORw0KGgo">',
        pdf[:120],
    ]


def _both_pass() -> list[str]:
    """Lines that both checkers let through."""
    host = "ledger-db"
    return [
        "write to ops@acme.example or dev@example.org",
        "Co-Authored-By: Claude <noreply@anthropic.com>",
        "libsql://db.example and libsql://localhost:8080",
        'aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],',
        "TURSO_AUTH_TOKEN=",
        'raise ProtocolError("invalid token", fail_times=2)',
        f"https://books:${{DB_PASSWORD}}@{host}",
        f"https://books:password@{host}",
        "+++090/9337/55493+++",
        "phone = '0475 12 34 56'",
        "timestamp = 1761400000",
        "see 2024/01/15 and 15/01/2024",
    ]


# ---------------------------------------------------------------------------
# The allowlist and the code owners
# ---------------------------------------------------------------------------


def test_a_path_pattern_stays_within_one_directory():
    allow = guard.Allowlist(("tests/fixtures/synthetic/*.csv",), frozenset())
    assert allow.admits_path("tests/fixtures/synthetic/bank.csv")
    assert not allow.admits_path("tests/fixtures/synthetic/deeper/bank.csv")
    assert not allow.admits_path("tests/fixtures/synthetic/bank.pdf")


def test_the_repository_allowlist_reads():
    allow = guard.Allowlist.read(_ROOT / ".github" / "privacy-allowlist.txt")
    assert allow.admits_path("data/pcmn_accounts.csv")
    assert allow.admits_path("migrations/501_next.sql")
    assert allow.admits_value("BE 0123.456.749")
    for path in (
        "data/bank-statement.csv",
        "src/komptine/static/statement.pdf",
        "src/komptine/static/scans/statement.pdf",
        "tests/fixtures/synthetic/bank.csv",
        "migrations/data/rows.sql",
    ):
        assert not allow.admits_path(path), path


def test_code_owner_patterns():
    text = (
        "* @all\n/docs/ @docs\n*.py @py\n/.github/privacy-allowlist.txt @priv @org/team  # note\n"
    )
    assert guard.code_owners(text, "README.md") == {"all"}
    assert guard.code_owners(text, "docs/a/b.md") == {"docs"}
    assert guard.code_owners(text, "docs/x.py") == {"py"}  # the last matching line wins
    assert guard.code_owners(text, ".github/privacy-allowlist.txt") == {"priv"}
    assert guard.code_owners("", "README.md") == frozenset()


def test_the_maintainers_own_the_checks_and_the_allowlist():
    """One set of owners, named in CODEOWNERS, approves the checks and the allowlist."""
    text = (_ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
    maintainers = {
        owner.lower() for owner in guard.code_owners(text, ".github/privacy-allowlist.txt")
    }
    assert maintainers, "only an owner may approve what the privacy guard lets through"
    for path in (
        ".github/scripts/privacy_guard.py",
        ".github/workflows/privacy.yml",
        ".github/CODEOWNERS",
    ):
        assert {owner.lower() for owner in guard.code_owners(text, path)} == maintainers, path
    assert guard.code_owners(text, "src/komptine/api.py") == frozenset()


# ---------------------------------------------------------------------------
# What a branch adds
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    """Run git in ``repo``; what it prints."""
    done = subprocess.run(
        [
            "git",
            *("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false"),
            *("-c", "commit.gpgsign=false", *args),
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return done.stdout.decode().strip()


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "master")
    (tmp_path / "README.md").write_bytes(b"base\n")
    (tmp_path / "old.csv").write_bytes(b"a,b\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "checkout", "-q", "-b", "work")
    return tmp_path


def _commit(repo: Path, files: dict[str, bytes | None], message: str = "work") -> None:
    """Write (or, for None, delete) the files and commit them."""
    for name, data in files.items():
        path = repo / name
        if data is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _on_master(repo: Path, files: dict[str, bytes | None]) -> None:
    """Commit on master, then start the branch again from there."""
    _git(repo, "checkout", "-q", "master")
    _commit(repo, files, "on master")
    _git(repo, "checkout", "-q", "-B", "work")


def _found(repo: Path, allow=NOTHING) -> set[tuple]:
    return {(f.path, f.line, f.kind) for f in guard.scan(repo, "master", "HEAD", allow)}


def test_blocked_files_and_identifiers_in_a_branch(repo):
    number = enterprise("04613820")
    _commit(
        repo,
        {
            "bank statements/janvier relevé.pdf": b"%PDF-1.4",
            "statements/january.pdf": b"%PDF-1.4",
            "company.env": b"TURSO_DATABASE_URL=\n",
            "users.json": b"{}",
            "old.csv": b"a,b\n1,2\n",
            "data/pcmn_accounts.csv": b"code,label\n",
            "notes.md": f"line one\nclient {number[:4]}.{number[4:7]}.{number[7:]}\n".encode(),
            "my notes/2025 é.md": f"{iban('BE', '735004821066')}\n".encode(),
        },
    )
    allow = guard.Allowlist(("data/pcmn_accounts.csv",), frozenset())
    assert _found(repo, allow) == {
        ("bank statements/janvier relevé.pdf", None, ".pdf file added (A)"),
        ("my notes/2025 é.md", 1, "IBAN"),
        ("statements/january.pdf", None, ".pdf file added (A)"),
        ("company.env", None, "environment file added (A)"),
        ("users.json", None, "users file added (A)"),
        ("old.csv", None, ".csv file added (M)"),
        ("notes.md", 2, "Belgian enterprise/VAT number"),
    }


def test_a_clean_branch_passes(repo, capsys):
    _commit(repo, {"src/module.py": b"VALUE = 1\n", ".env.example": b"TURSO_AUTH_TOKEN=\n"})
    assert guard.main(["--repo", str(repo), "--base", "master"]) == 0
    assert "nothing that looks like client data" in capsys.readouterr().out


def test_main_reports_and_fails(repo, capsys):
    value = iban("BE", "735004821066")
    _commit(repo, {"doc.md": f"pay to {value}\n".encode()})
    assert guard.main(["--repo", str(repo), "--base", "master"]) == 1
    out = capsys.readouterr().out
    assert "::error file=doc.md,line=1::" in out
    assert value not in out


def test_the_base_allowlist_admits_what_it_names(repo):
    number = enterprise("04613820")
    _on_master(repo, {".github/privacy-allowlist.txt": f"value:{number}\n".encode()})
    _commit(repo, {"a.py": f"x = '{number}'\n".encode()})
    assert guard.main(["--repo", str(repo), "--base", "master"]) == 0


def test_a_branch_cannot_admit_its_own_values_or_paths(repo, capsys):
    number = enterprise("04613820")
    _commit(
        repo,
        {
            ".github/privacy-allowlist.txt": f"value:{number}\npath:*\n".encode(),
            "a.py": f"x = '{number}'\n".encode(),
            "statement.pdf": b"%PDF-1.4",
        },
    )
    assert guard.main(["--repo", str(repo), "--base", "master"]) == 1
    out = capsys.readouterr().out
    assert "::error file=.github/privacy-allowlist.txt::" in out  # the change itself
    assert "names no owner of it" in out
    assert "::error file=.github/privacy-allowlist.txt,line=1::" in out  # the value it adds
    assert "::error file=a.py,line=1::" in out
    assert "::error file=statement.pdf::" in out


def test_a_code_owner_approves_a_change_to_the_allowlist(repo, capsys):
    number = enterprise("04613820")
    _on_master(repo, {".github/CODEOWNERS": b"/.github/ @Owner-One @owner-two\n"})
    _commit(
        repo,
        {
            ".github/privacy-allowlist.txt": f"value:{number}\n".encode(),
            "a.py": f"x = '{number}'\n".encode(),
        },
    )
    args = ["--repo", str(repo), "--base", "master"]
    assert guard.main([*args, "--approved-by", "someone-else"]) == 1
    assert "a code owner (@Owner-One, @owner-two) approves" in capsys.readouterr().out
    assert guard.main([*args, "--approved-by", "someone-else", "owner-one"]) == 0
    assert "@Owner-One approved its latest commit" in capsys.readouterr().out


def test_a_file_added_then_deleted_in_the_branch_is_found(repo):
    _commit(repo, {"notes.md": f"pay {iban('BE', '735004821066')}\n".encode()})
    _commit(repo, {"notes.md": None})
    assert _found(repo) == {("notes.md", 1, "IBAN")}


def test_a_tracked_file_moved_elsewhere_is_read_whole(repo):
    _on_master(repo, {"private/ledger.md": f"title\n{iban('BE', '735004821066')}\n".encode()})
    (repo / "docs").mkdir()
    _git(repo, "mv", "private/ledger.md", "docs/ledger.md")
    _git(repo, "commit", "-q", "-m", "move")
    assert _found(repo) == {("docs/ledger.md", 2, "IBAN")}


def test_commit_messages_are_read(repo, capsys):
    number = enterprise("04613820")
    _commit(repo, {"a.py": b"x = 1\n"}, f"Import the books\n\nFor BE{number}, see the ticket.")
    assert guard.main(["--repo", str(repo), "--base", "master"]) == 1
    out = capsys.readouterr().out
    assert "message line 3: Belgian enterprise/VAT number" in out
    assert number not in out


def test_a_merge_adds_only_what_none_of_its_parents_has(repo):
    own = iban("FR", "20041010050500013M02606")
    _commit(repo, {"work.md": b"one\n"})
    _git(repo, "checkout", "-q", "master")
    _commit(repo, {"upstream.md": f"{iban('BE', '735004821066')}\n".encode()}, "on master")
    _git(repo, "checkout", "-q", "work")
    _git(repo, "merge", "-q", "--no-ff", "--no-commit", "master")
    (repo / "work.md").write_bytes(f"one\n{own}\n".encode())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "merge master")
    assert _found(repo) == {("work.md", 2, "IBAN")}


def test_gitattributes_cannot_hide_a_file(repo):
    _commit(
        repo,
        {
            ".gitattributes": b"* -diff\n",
            "notes.md": f"pay {iban('BE', '735004821066')}\n".encode(),
        },
    )
    assert _found(repo) == {("notes.md", 1, "IBAN")}


@pytest.mark.parametrize(
    ("bom", "codec"),
    [
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
        (codecs.BOM_UTF32_LE, "utf-32-le"),
    ],
)
def test_utf16_text_is_read(repo, bom, codec):
    text = f"title\npay {iban('BE', '735004821066')}\n"
    _commit(repo, {"notes.txt": bom + text.encode(codec)})
    assert _found(repo) == {("notes.txt", 2, "IBAN")}


def test_binary_files_fail_unless_admitted(repo):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as odt:
        odt.writestr("content.xml", "<office:document/>")
    _commit(
        repo,
        {
            "notes.gz": gzip.compress(b"a ledger"),
            "report.odt": archive.getvalue(),
            "ledger": bytes(range(256)),
            # a byte-order mark does not make text of control characters
            "disguised.txt": codecs.BOM_UTF16_LE + "\x01\x02 ledger".encode("utf-16-le"),
            "assets/logo.bin": b"\x00\x01binary",
            # text in another encoding than UTF-8 is read like any other
            "legacy.txt": f"café {iban('BE', '735004821066')}\n".encode("latin-1"),
        },
    )
    allow = guard.Allowlist(("assets/*.bin",), frozenset())
    assert _found(repo, allow) == {
        # an archive and an office document are refused by their kind
        ("notes.gz", None, ".gz file added (A)"),
        ("report.odt", None, ".odt file added (A)"),
        ("ledger", None, "binary file added (A)"),
        ("disguised.txt", None, "binary file added (A)"),
        ("legacy.txt", 1, "IBAN"),
    }


def test_the_kinds_the_guard_refuses_are_refused(repo):
    """The blocked kinds: an SVG, an iXBRL rendering, a notebook, any users file,
    any environment file but the example, a key, a statement, a log."""
    expected = {
        "scan.svg": ".svg file",
        "accounts.xhtml": ".xhtml file",
        "analysis.ipynb": ".ipynb file",
        "users-prod.json": "users file",
        ".env.local": "environment file",
        "server.pem": ".pem file",
        "export.tsv": ".tsv file",
        "statement.mt940": ".mt940 file",
        "server.log": ".log file",
    }
    _commit(repo, {f"src/{name}": b"plain text\n" for name in [*expected, ".env.example"]})
    assert _found(repo) == {(f"src/{n}", None, f"{kind} added (A)") for n, kind in expected.items()}


def test_documents_carried_by_text_in_a_branch(repo):
    pdf = base64.b64encode(b"%PDF-1.4\n" + bytes(range(256)) * 4).decode()
    wrapped = "\n".join(f'    "{pdf[i : i + 76]}"' for i in range(0, 76 * 4, 76))
    inline_xbrl = (
        '<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"><body>\n'
        '<ix:nonFraction name="pfs:Equity" contextRef="c1">123.45</ix:nonFraction>\n'
    )
    _commit(
        repo,
        {
            "src/blob.py": f"PDF = (\n{wrapped}\n)\n".encode(),
            "src/accounts.html": inline_xbrl.encode(),
            "src/page.html": b"<p>No document here.</p>\n",
        },
    )
    assert _found(repo) == {
        ("src/blob.py", 2, "embedded document (base64)"),
        ("src/accounts.html", 1, "inline XBRL document"),
    }


def test_added_lines_that_look_like_diff_headers_are_read(repo):
    value = iban("BE", "735004821066")
    _commit(repo, {"notes.md": f"++ /dev/null\n+++ b/other\n@@ -1 +1 @@\npay {value}\n".encode()})
    assert _found(repo) == {("notes.md", 4, "IBAN")}


def test_lines_are_split_on_newlines_only(repo):
    first, second = iban("BE", "735004821066"), iban("FR", "20041010050500013M02606")
    _commit(repo, {"notes.md": f"one\x0ctwo\nnote\r{first}\nend {second}\nlast\n".encode()})
    found = {(f.path, f.line, f.value) for f in guard.scan(repo, "master", "HEAD", NOTHING)}
    assert found == {("notes.md", 2, first), ("notes.md", 3, second)}


# ---------------------------------------------------------------------------
# The workflows
# ---------------------------------------------------------------------------


def _jobs(workflow: str) -> dict:
    yaml = pytest.importorskip("yaml")
    path = _ROOT / ".github" / "workflows" / workflow
    return yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]


def test_ci_gives_the_guard_the_approvals_of_the_latest_commit():
    job = _jobs("privacy.yml")["guard"]
    assert job["permissions"]["pull-requests"] == "read"
    *_, approvals, run = job["steps"]
    assert "commit_id == env.HEAD_SHA" in approvals["run"]
    # One login per line, read into an array: no word is split or globbed on its way in.
    assert 'mapfile -t approvers < "$RUNNER_TEMP/approved-by"' in run["run"]
    assert '--approved-by "${approvers[@]}"' in run["run"]
    assert "$(cat" not in run["run"]


def test_ci_runs_the_guard_as_the_base_branch_has_it_now():
    run = _jobs("privacy.yml")["guard"]["steps"][-1]["run"]
    assert 'base=$(git rev-parse "origin/$BASE_REF")' in run
    assert 'git show "$base:.github/scripts/privacy_guard.py" > "$RUNNER_TEMP/' in run
    assert 'python "$RUNNER_TEMP/privacy_guard.py"' in run
    assert "python .github/scripts/" not in run  # never the pull request's own copy
    assert "merge-base" not in run  # nor the one of the commit it started from


def test_ci_reads_the_pull_requests_own_commits_not_githubs_test_merge():
    """GitHub tests a pull request on a merge commit it makes itself, under its own no-reply
    address, which no `identity:` line names: the jobs that walk the commits check out the head
    instead."""
    for name in ("guard", "credentials"):
        checkout = _jobs("privacy.yml")[name]["steps"][0]
        assert checkout["uses"].startswith("actions/checkout@")
        assert checkout["with"]["ref"] == "${{ github.event.pull_request.head.sha }}"
        assert checkout["with"]["fetch-depth"] == 0


def _bash() -> str | None:
    """A POSIX bash: the one on PATH, or Git's on Windows (never WSL's launcher)."""
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    git = shutil.which("git")
    if git is None:
        return None
    for folder in ("bin", "usr/bin"):
        candidate = Path(git).parents[1] / folder / "bash.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _run_guard_step(repo: Path, runner: Path, **variables: str) -> subprocess.CompletedProcess:
    """The guard step of the workflow, run as it is against ``origin/master`` = ``master``."""
    bash = _bash()
    if bash is None:
        pytest.skip("no POSIX bash to run the workflow's step")
    step = _jobs("privacy.yml")["guard"]["steps"][-1]
    _git(repo, "update-ref", "refs/remotes/origin/master", "master")
    (runner / "approved-by").write_bytes(b"")
    env = {
        **os.environ,
        "BASE_REF": "master",
        "RUNNER_TEMP": runner.as_posix(),
        "PYTHONIOENCODING": "utf-8",
        **variables,
    }
    python = Path(sys.executable).as_posix()
    script = f'python() {{ "{python}" "$@"; }}\n{step["run"]}'
    return subprocess.run(
        [bash, "-e", "-c", script], cwd=repo, env=env, capture_output=True, encoding="utf-8"
    )


def test_a_branch_that_disables_its_guard_still_meets_the_base_one(repo, tmp_path_factory):
    """The workflow's step, run as it is: the branch turns the guard into a script that finds
    nothing and adds an IBAN; the base's guard runs, and fails."""
    _on_master(repo, {".github/scripts/privacy_guard.py": _SCRIPT.read_bytes()})
    _commit(
        repo,
        {
            ".github/scripts/privacy_guard.py": b"print('nothing that looks like client data')\n",
            "notes.md": f"pay {iban('BE', '735004821066')}\n".encode(),
        },
    )
    result = _run_guard_step(repo, tmp_path_factory.mktemp("runner"))
    assert result.returncode == 1, result.stdout + result.stderr
    assert "::error file=notes.md,line=1::" in result.stdout
    # The step that ran the branch's own copy would have passed it.
    own = subprocess.run(
        [sys.executable, ".github/scripts/privacy_guard.py"], cwd=repo, capture_output=True
    )
    assert own.returncode == 0


def test_the_review_checkout_leaves_no_token_behind():
    review = _jobs("claude-review.yml")["review"]
    checkout = next(s for s in review["steps"] if s.get("uses", "").startswith("actions/checkout"))
    assert checkout["with"]["persist-credentials"] is False


def test_gitleaks_reads_the_base_configuration_and_no_allow_comment():
    run = _jobs("privacy.yml")["credentials"]["steps"][-1]["run"]
    assert "--ignore-gitleaks-allow" in run
    assert "for file in .gitleaks.toml .gitleaksignore" in run
    assert 'base=$(git rev-parse "origin/$BASE_REF")' in run  # as the base branch has it now
    assert 'git show "$base:$file"' in run
    assert "merge-base" not in run


def test_a_pull_request_from_a_fork_is_said_not_to_be_reviewed_automatically():
    jobs = _jobs("claude-review.yml")
    assert "head.repo.full_name == github.repository" in jobs["review"]["if"]
    fork = jobs["fork"]
    assert "head.repo.full_name != github.repository" in fork["if"]
    assert fork["permissions"] == {}
    (step,) = fork["steps"]
    assert "not reviewed automatically" in step["run"]
    assert "CONTRIBUTING.md" in step["run"]


def test_the_review_publishes_only_through_the_action_and_takes_its_rubric_from_the_base():
    review = _jobs("claude-review.yml")["review"]
    assert review["env"]["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
    action = next(s for s in review["steps"] if s.get("uses", "").startswith("anthropics/"))
    inputs = action["with"]
    allowed, disallowed = inputs["claude_args"].split("--disallowedTools")
    assert "gh pr comment" not in allowed
    assert "Bash(git commit:*)" in disallowed
    assert inputs["track_progress"] is True
    assert json.loads(inputs["settings"]) == {
        "permissions": {"blockReadsOutsideWorkingDirectories": True}
    }
    rubric = next(s for s in review["steps"] if s.get("id") == "rubric")
    assert rubric["env"]["BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    assert 'git show "$BASE_SHA:REVIEW.md"' in rubric["run"]
    assert "${{ steps.rubric.outputs.text }}" in inputs["prompt"]


# ---------------------------------------------------------------------------
# Who commits
# ---------------------------------------------------------------------------

#: A machine account's noreply address, as GitHub gives it.
BOT = "41000+exemple-bot@users.noreply.github.com"


def test_identities_are_read_from_the_allowlist():
    allow = guard.Allowlist.parse(f"identity:{BOT.upper()}\npath:docs/*.csv\n")
    assert allow.identities == frozenset({BOT})
    assert guard.Allowlist.parse("path:docs/*.csv\n").identities == frozenset()
    with pytest.raises(ValueError):
        guard.Allowlist.parse("identity:\n")


def test_who_commits_is_not_checked_until_the_allowlist_names_identities(repo):
    _commit(repo, {"a.py": b"x = 1\n"})  # by t@example.com, as author and committer
    assert _found(repo) == set()


def test_a_commit_by_anyone_the_allowlist_does_not_name_is_found(repo):
    allow = guard.Allowlist((), frozenset(), frozenset({BOT}))
    _commit(repo, {"a.py": b"x = 1\n"})
    assert sorted(_found(repo, allow)) == [
        (None, None, "author is none of the allowlist's identities"),
        (None, None, "committer is none of the allowlist's identities"),
    ]
    _git(repo, "-c", f"user.email={BOT}", "commit", "-q", "--amend", "--no-edit")
    assert _found(repo, allow) == {(None, None, "author is none of the allowlist's identities")}
    _git(repo, "-c", f"user.email={BOT}", "commit", "-q", "--amend", "--no-edit", "--reset-author")
    assert _found(repo, allow) == set()


def test_main_names_the_commit_and_masks_the_address(repo, capsys):
    _on_master(repo, {".github/privacy-allowlist.txt": f"identity:{BOT}\n".encode()})
    _commit(repo, {"a.py": b"x = 1\n"})
    assert guard.main(["--repo", str(repo), "--base", "master"]) == 1
    out = capsys.readouterr().out
    assert "::error::commit " in out
    assert "author is none of the allowlist's identities" in out
    assert "t@example.com" not in out


# ---------------------------------------------------------------------------
# A pull request from a fork
# ---------------------------------------------------------------------------

#: An outside contributor's noreply address, as GitHub gives it.
OUTSIDER = "52000+exemple-dev@users.noreply.github.com"
#: GitHub's own address, the committer of what is done on its website. Put together here:
#: this file holds no address outside the reserved domains.
GITHUB = "noreply@" + "github.com"
NAMED = guard.Allowlist((), frozenset(), frozenset({BOT}))
NOT_NOREPLY = "has no GitHub noreply address"
NOT_A_FORKS = "changed by a pull request from a fork: the checks are the maintainers'"


def _by(repo: Path, author: str, committer: str) -> None:
    """Rewrite the last commit as authored and committed under these addresses."""
    _git(
        repo,
        *("-c", f"user.email={committer}", "commit", "-q", "--amend", "--no-edit"),
        f"--author=dev <{author}>",
    )


def _found_from_fork(repo: Path, allow=NAMED) -> set[tuple]:
    return {
        (f.path, f.line, f.kind) for f in guard.scan(repo, "master", "HEAD", allow, from_fork=True)
    }


@pytest.mark.parametrize(
    "address",
    [OUTSIDER, "exemple-dev@users.noreply.github.com", OUTSIDER.upper(), BOT],
    ids=["id+login", "login", "capitals", "an identity of the allowlist"],
)
def test_from_a_fork_a_github_noreply_address_may_author_and_commit(repo, address):
    _commit(repo, {"a.py": b"x = 1\n"})
    _by(repo, address, address)
    assert _found_from_fork(repo) == set()


def test_on_a_branch_of_the_repository_only_the_allowlists_identities_commit(repo):
    """A noreply address the allowlist does not name is still refused there: an account a
    maintainer did not mean to commit with would otherwise sign the commit for good."""
    _commit(repo, {"a.py": b"x = 1\n"})
    _by(repo, OUTSIDER, OUTSIDER)
    assert sorted(_found(repo, NAMED)) == [
        (None, None, "author is none of the allowlist's identities"),
        (None, None, "committer is none of the allowlist's identities"),
    ]


def test_from_a_fork_github_itself_may_commit_but_not_author(repo):
    _commit(repo, {"a.py": b"x = 1\n"})
    _by(repo, OUTSIDER, GITHUB)  # a suggestion applied, a branch updated on the website
    assert _found_from_fork(repo) == set()
    _by(repo, GITHUB, OUTSIDER)
    assert _found_from_fork(repo) == {(None, None, f"author {NOT_NOREPLY}")}


@pytest.mark.parametrize(
    "address",
    [
        "jean@client.example",
        "dev@users.noreply.github.com.example",
        "users.noreply.github.com@client.example",
        "dev@noreply.github.com.example",
    ],
)
def test_from_a_fork_any_other_address_is_refused(repo, address):
    _commit(repo, {"a.py": b"x = 1\n"})
    _by(repo, address, OUTSIDER)
    assert _found_from_fork(repo) == {(None, None, f"author {NOT_NOREPLY}")}
    _by(repo, OUTSIDER, address)
    assert _found_from_fork(repo) == {(None, None, f"committer {NOT_NOREPLY}")}


def test_from_a_fork_too_nobody_is_checked_until_the_allowlist_names_identities(repo):
    _commit(repo, {"a.py": b"x = 1\n"})  # by t@example.com
    assert _found_from_fork(repo, NOTHING) == set()


def test_a_pull_request_from_a_fork_changes_nothing_under_dot_github(repo):
    _on_master(
        repo,
        {".github/workflows/ci.yml": b"on: push\n", ".github/CODEOWNERS": b"* @exemple-bot\n"},
    )
    _commit(
        repo,
        {
            ".github/workflows/ci.yml": b"on: pull_request\n",  # changed
            ".github/CODEOWNERS": None,  # deleted
            ".github/scripts/new.py": b"x = 1\n",  # added
            "docs/.github/notes.md": b"elsewhere\n",
            ".githubx/notes.md": b"elsewhere\n",
            "src/a.py": b"x = 1\n",
        },
    )
    _by(repo, OUTSIDER, OUTSIDER)
    assert _found_from_fork(repo) == {
        (".github/workflows/ci.yml", None, NOT_A_FORKS),
        (".github/CODEOWNERS", None, NOT_A_FORKS),
        (".github/scripts/new.py", None, NOT_A_FORKS),
    }
    # A maintainer changes the checks on a branch of the repository.
    assert _found(repo) == set()


def test_a_fork_updated_with_its_base_is_not_blamed_for_what_the_base_changed(repo):
    _commit(repo, {"work.md": b"one\n"})
    _by(repo, OUTSIDER, OUTSIDER)
    _git(repo, "checkout", "-q", "master")
    _commit(repo, {".github/workflows/ci.yml": b"on: push\n"}, "on master")
    _git(repo, "-c", f"user.email={BOT}", "commit", "-q", "--amend", "--no-edit", "--reset-author")
    _git(repo, "checkout", "-q", "work")
    _git(repo, "merge", "-q", "--no-ff", "--no-commit", "master")
    _git(repo, "-c", f"user.email={GITHUB}", "commit", "-q", "-m", "merge master")
    _by(repo, OUTSIDER, GITHUB)
    assert _found_from_fork(repo) == set()


def test_main_reads_a_fork_as_one_when_told(repo, capsys):
    _on_master(repo, {".github/privacy-allowlist.txt": f"identity:{BOT}\n".encode()})
    _commit(repo, {"a.py": b"x = 1\n"})
    _by(repo, OUTSIDER, OUTSIDER)
    assert guard.main(["--repo", str(repo), "--base", "master"]) == 1
    out = capsys.readouterr().out
    assert "author is none of the allowlist's identities" in out
    assert "--from-fork" in out  # what to run from a fork
    assert guard.main(["--repo", str(repo), "--base", "master", "--from-fork"]) == 0
    capsys.readouterr()

    _by(repo, "jean@client.example", OUTSIDER)
    assert guard.main(["--repo", str(repo), "--base", "master", "--from-fork"]) == 1
    out = capsys.readouterr().out
    assert f"author {NOT_NOREPLY}" in out
    assert "git config user.email" in out  # how to put it right
    assert "jean@client.example" not in out


def test_ci_reads_a_pull_request_from_a_fork_as_one():
    step = _jobs("privacy.yml")["guard"]["steps"][-1]
    assert step["env"]["FROM_FORK"] == (
        "${{ github.event.pull_request.head.repo.full_name != github.repository }}"
    )
    assert 'if [ "$FROM_FORK" = "true" ]; then' in step["run"]
    assert "fork=(--from-fork)" in step["run"]
    assert '"${fork[@]}" --approved-by "${approvers[@]}"' in step["run"]


def test_the_workflow_step_passes_a_fork_and_refuses_the_same_branch_here(repo, tmp_path_factory):
    _on_master(
        repo,
        {
            ".github/scripts/privacy_guard.py": _SCRIPT.read_bytes(),
            ".github/privacy-allowlist.txt": f"identity:{BOT}\n".encode(),
        },
    )
    _commit(repo, {"a.py": b"x = 1\n"})
    _by(repo, OUTSIDER, OUTSIDER)
    runner = tmp_path_factory.mktemp("runner")
    fork = _run_guard_step(repo, runner, FROM_FORK="true")
    assert fork.returncode == 0, fork.stdout + fork.stderr
    here = _run_guard_step(repo, runner, FROM_FORK="false")
    assert here.returncode == 1, here.stdout + here.stderr
    assert "none of the allowlist's identities" in here.stdout


# What a fork may not change, however it gets there ---------------------------------------------

NOT_A_FORKS_SETTINGS = (
    "changed by a pull request from a fork: the settings an agent runs with are the maintainers'"
)


def _merge_what_is_staged(repo: Path, other: str) -> None:
    """Commit the index as a merge of the branch with ``other``, by an outside contributor."""
    tree = _git(repo, "write-tree")
    author = ("-c", f"user.email={OUTSIDER}")
    commit = _git(repo, *author, "commit-tree", tree, "-p", "HEAD", "-p", other, "-m", "merge")
    _git(repo, "reset", "-q", "--hard", commit)


def test_a_fork_cannot_merge_its_base_and_keep_the_dot_github_it_had(repo):
    """``git merge -s ours``: the merge differs from the fork's own parent in nothing, so no
    commit of the branch changes `.github/`, and yet the branch undoes what the base did there."""
    _on_master(repo, {".github/workflows/ci.yml": b"on: push\n"})
    _commit(repo, {"work.md": b"one\n"})
    _by(repo, OUTSIDER, OUTSIDER)
    _git(repo, "checkout", "-q", "master")
    files = {".github/workflows/ci.yml": b"on: pull_request\n", ".github/security.yml": b"x\n"}
    _commit(repo, files, "on master")
    _git(repo, "checkout", "-q", "work")
    _merge_what_is_staged(repo, "master")
    assert _git(repo, "merge-base", "master", "HEAD") == _git(repo, "rev-parse", "master")
    assert _found_from_fork(repo) == {
        (".github/workflows/ci.yml", None, NOT_A_FORKS),
        (".github/security.yml", None, NOT_A_FORKS),
    }


def test_a_fork_cannot_bring_back_the_dot_github_of_an_older_base(repo):
    """A merge with a commit the base has left behind, holding that commit's `.github/`: it
    differs from that parent in nothing there."""
    _on_master(repo, {".github/workflows/ci.yml": b"on: push\n"})
    older = _git(repo, "rev-parse", "master")
    _on_master(repo, {".github/workflows/ci.yml": b"on: pull_request\n"})
    _commit(repo, {"work.md": b"one\n"})
    _by(repo, OUTSIDER, OUTSIDER)
    _git(repo, "checkout", "-q", older, "--", ".github/workflows/ci.yml")
    _merge_what_is_staged(repo, older)
    assert _found_from_fork(repo) == {(".github/workflows/ci.yml", None, NOT_A_FORKS)}


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        ".GitHub/workflows/ci.yml",
        ".github",  # a file, a link or a submodule in its place
        ".GITHUB",
        ".github./ci.yml",
        ".github /ci.yml",
        ".git\u200chub/ci.yml",
        ".g\u0131thub/ci.yml",
        ".github::$INDEX_ALLOCATION/ci.yml",
        ".github\\workflows\\ci.yml",
        "GITHUB~1/ci.yml",
    ],
)
def test_every_spelling_that_lands_in_dot_github_is_the_maintainers(path):
    assert guard._maintainers_own(path) == NOT_A_FORKS


@pytest.mark.parametrize(
    "path",
    [
        ".mcp.json",
        ".MCP.json",
        "tools/.mcp.json",
        ".claude.json",
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".Claude/Settings.json",
        "src/.claude/settings.json",
    ],
)
def test_the_settings_an_agent_runs_with_are_the_maintainers(path):
    assert guard._maintainers_own(path) == NOT_A_FORKS_SETTINGS


@pytest.mark.parametrize(
    "path",
    [
        "docs/.github/notes.md",
        ".githubx/notes.md",
        "github/ci.yml",
        "github~1.py",
        "src/a.py",
        "CLAUDE.md",
        ".claude/skills/books/SKILL.md",
        ".claude/agents/reader.md",
        "docs/mcp.json",
        "settings.json",
    ],
)
def test_what_a_fork_may_change(path):
    assert guard._maintainers_own(path) is None


def test_a_fork_cannot_reach_dot_github_under_another_spelling(repo):
    _commit(repo, {".GitHub/workflows/new.yml": b"on: push\n", "src/a.py": b"x = 1\n"})
    _by(repo, OUTSIDER, OUTSIDER)
    assert _found_from_fork(repo) == {(".GitHub/workflows/new.yml", None, NOT_A_FORKS)}


def test_a_fork_cannot_put_a_submodule_where_dot_github_is(repo):
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},.github")
    _git(repo, "commit", "-q", "-m", "a submodule")
    _by(repo, OUTSIDER, OUTSIDER)
    assert _found_from_fork(repo) == {(".github", None, NOT_A_FORKS)}


def test_from_a_fork_the_settings_an_agent_runs_with_are_not_changed(repo):
    """Even where the allowlist admits the files: without it they are refused as `.json` files."""
    _on_master(repo, {".claude/settings.json": b"{}\n"})
    _commit(
        repo,
        {
            ".claude/settings.json": b'{"hooks": {}}\n',
            ".mcp.json": b"{}\n",
            ".claude/skills/books/SKILL.md": b"# Books\n",
        },
    )
    _by(repo, OUTSIDER, OUTSIDER)
    paths = (".claude/settings.json", ".mcp.json")
    assert _found_from_fork(repo, guard.Allowlist(paths, frozenset(), frozenset({BOT}))) == {
        (".claude/settings.json", None, NOT_A_FORKS_SETTINGS),
        (".mcp.json", None, NOT_A_FORKS_SETTINGS),
    }
    # A maintainer changes them on a branch of the repository.
    assert _found(repo, guard.Allowlist(paths, frozenset())) == set()


# Who commits, read strictly ---------------------------------------------------------------------


def test_the_names_a_commit_carries_are_read(repo, capsys):
    """An author's or a committer's name enters the history with the commit, like its address."""
    account, number = iban("BE", "735004821066"), enterprise("04613820")
    address = "jean@" + "client-company.org"  # put together here, like GITHUB above
    _commit(repo, {"a.py": b"x = 1\n"})
    _git(
        repo,
        *("-c", f"user.email={OUTSIDER}", "-c", f"user.name=Dev {number}"),
        *("commit", "-q", "--amend", "--no-edit", f"--author={address} {account} <{OUTSIDER}>"),
    )
    expected = {
        (None, None, "author's name: e-mail address"),
        (None, None, "author's name: IBAN"),
        (None, None, "committer's name: Belgian enterprise/VAT number"),
    }
    assert _found_from_fork(repo) == expected
    assert _found(repo) == expected  # on a branch of the repository too
    assert guard.main(["--repo", str(repo), "--base", "master", "--from-fork"]) == 1
    out = capsys.readouterr().out
    assert "author's name: IBAN" in out
    assert account not in out and address not in out and number not in out


@pytest.mark.parametrize(
    "address",
    [
        "jean.exemple@users.noreply.github.com",
        "jean_exemple@users.noreply.github.com",
        "-dev@users.noreply.github.com",
        "dev-@users.noreply.github.com",
        "exemple--dev@users.noreply.github.com",
        "52000+@users.noreply.github.com",
        "dev+exemple-dev@users.noreply.github.com",
    ],
)
def test_from_a_fork_a_noreply_address_is_one_a_github_account_can_have(repo, address):
    _commit(repo, {"a.py": b"x = 1\n"})
    _by(repo, address, OUTSIDER)
    assert _found_from_fork(repo) == {(None, None, f"author {NOT_NOREPLY}")}


def _headers(author: str, committer: str) -> bytes:
    return f"tree {'0' * 40}\nauthor {author}\ncommitter {committer}".encode()


def test_a_commit_whose_author_or_committer_cannot_be_read_is_found():
    """Git takes the first `<…>` of a line for the address: a line with two, or with none, is
    not guessed at."""
    who = f"dev <{OUTSIDER}> 1700000000 +0000"
    assert guard._identities(_headers(who, who), NAMED, True) == []
    for broken in (
        f"dev <jean@client.example> <{OUTSIDER}> 1700000000 +0000",
        f"dev {OUTSIDER} 1700000000 +0000",
        f"dev <{OUTSIDER}>",
    ):
        found = guard._identities(_headers(broken, who), NAMED, True)
        assert kinds(found) == ["author line cannot be read"]
        found = guard._identities(_headers(who, broken), NAMED, True)
        assert kinds(found) == ["committer line cannot be read"]
    twice = _headers(who, who) + f"\nauthor dev <{BOT}> 1700000000 +0000".encode()
    assert kinds(guard._identities(twice, NAMED, True)) == ["author line cannot be read"]
    assert kinds(guard._identities(b"tree " + b"0" * 40, NOTHING)) == [
        "author line cannot be read",
        "committer line cannot be read",
    ]


def test_a_github_account_id_in_a_noreply_address_is_no_enterprise_number():
    """One account id in 97 has the key of an enterprise number: a `Co-authored-by:` trailer
    that GitHub writes would fail the pull request."""
    nine, ten = enterprise("04613820")[1:], enterprise("10461382")
    for digits in (nine, ten):
        trailer = f"Co-authored-by: Dev <{digits}+exemple-dev@users.noreply.github.com>"
        assert kinds(guard.scan_line(None, 1, trailer, NOTHING)) == []
        # The same digits anywhere else are still read.
        for text in (f"total = {digits}+1", f"{digits}+dev@client.example"):
            assert kinds(guard.scan_line(None, 1, text, NOTHING)) == [
                "Belgian enterprise/VAT number"
            ]


# The allowlist and the guard, as the base branch has them now --------------------------------


def _then_on_master(repo: Path, files: dict[str, bytes | None]) -> None:
    """Commit on master and come back: the branch now starts from an older master."""
    _git(repo, "checkout", "-q", "master")
    _commit(repo, files, "on master")
    _git(repo, "checkout", "-q", "work")


def test_from_a_fork_no_approval_puts_the_forks_allowlist_in_force(repo, capsys):
    """A maintainer approves a fork's pull request before merging it: that approval admits
    nothing the fork wrote into the allowlist."""
    number = enterprise("04613820")
    _on_master(
        repo,
        {
            ".github/privacy-allowlist.txt": f"identity:{BOT}\n".encode(),
            ".github/CODEOWNERS": b"/.github/ @exemple-bot\n",
        },
    )
    _commit(
        repo,
        {
            ".github/privacy-allowlist.txt": f"identity:{BOT}\nvalue:{number}\n".encode(),
            "a.py": f"x = '{number}'\n".encode(),
        },
    )
    _by(repo, OUTSIDER, OUTSIDER)
    args = ["--repo", str(repo), "--base", "master", "--from-fork"]
    assert guard.main([*args, "--approved-by", "exemple-bot"]) == 1
    out = capsys.readouterr().out
    assert "::error file=a.py,line=1::" in out  # its own entry admits nothing
    assert "::error file=.github/privacy-allowlist.txt::" in out and NOT_A_FORKS in out
    assert "approved its latest commit" not in out and "changed by this branch" not in out


def test_a_branch_meets_the_allowlist_as_its_base_has_it_now(repo, capsys):
    """An entry the base branch has withdrawn since admits nothing more, wherever the branch
    started; one it has added since admits what it names."""
    old, new = enterprise("04613820"), enterprise("04613821")
    _on_master(repo, {".github/privacy-allowlist.txt": f"value:{old}\n".encode()})
    _commit(repo, {"old.py": f"x = '{old}'\n".encode()})
    args = ["--repo", str(repo), "--base", "master"]
    assert guard.main(args) == 0
    _then_on_master(repo, {".github/privacy-allowlist.txt": f"value:{new}\n".encode()})
    _commit(repo, {"new.py": f"x = '{new}'\n".encode()})
    capsys.readouterr()
    assert guard.main(args) == 1
    out = capsys.readouterr().out
    assert "::error file=old.py,line=1::" in out
    assert "new.py" not in out and "changed by this branch" not in out


def test_a_code_owner_is_one_the_base_names_now(repo, capsys):
    number = enterprise("04613820")
    _on_master(repo, {".github/CODEOWNERS": b"/.github/ @owner-one\n"})
    _commit(repo, {".github/privacy-allowlist.txt": f"value:{number}\n".encode()})
    _then_on_master(repo, {".github/CODEOWNERS": b"/.github/ @owner-two\n"})
    args = ["--repo", str(repo), "--base", "master", "--approved-by"]
    assert guard.main([*args, "owner-one"]) == 1
    assert "a code owner (@owner-two) approves" in capsys.readouterr().out
    assert guard.main([*args, "owner-two"]) == 0
    capsys.readouterr()


def test_an_approved_change_to_the_allowlist_starts_from_the_base_as_it_is_now(repo, capsys):
    """The branch's copy still holds an entry the base has withdrawn since: approved as it is,
    it would admit what that entry names."""
    old, new = enterprise("04613820"), enterprise("04613821")
    _on_master(
        repo,
        {
            ".github/CODEOWNERS": b"/.github/ @owner-one\n",
            ".github/privacy-allowlist.txt": f"value:{old}\n".encode(),
        },
    )
    _commit(
        repo,
        {
            ".github/privacy-allowlist.txt": f"value:{old}\nvalue:{new}\n".encode(),
            "old.py": f"x = '{old}'\n".encode(),
        },
    )
    _then_on_master(repo, {".github/privacy-allowlist.txt": b"# nothing\n"})
    args = ["--repo", str(repo), "--base", "master", "--approved-by", "owner-one"]
    assert guard.main(args) == 1
    out = capsys.readouterr().out
    assert "on the base branch since it started: rebase" in out
    assert "::error file=old.py,line=1::" in out
    assert "approved its latest commit" not in out
    # A branch that holds the base's own copy brings no change to approve.
    _commit(repo, {".github/privacy-allowlist.txt": b"# nothing\n", "old.py": None})
    assert guard.main(["--repo", str(repo), "--base", "master"]) == 1
    out = capsys.readouterr().out
    assert "changed by this branch" not in out and "::error file=old.py,line=1::" in out


def test_a_branch_from_an_older_base_meets_the_guard_the_base_has_now(repo, tmp_path_factory):
    """The workflow's step, run as it is: the base's guard found nothing when the fork started,
    and has been put right since. A fix to the guard holds for every open pull request."""
    lenient = b'import sys  # takes "--from-fork"\nsys.exit(0)\n'
    _on_master(repo, {".github/scripts/privacy_guard.py": lenient})
    _commit(repo, {"notes.md": f"pay {iban('BE', '735004821066')}\n".encode()})
    _by(repo, OUTSIDER, OUTSIDER)
    _then_on_master(repo, {".github/scripts/privacy_guard.py": _SCRIPT.read_bytes()})
    result = _run_guard_step(repo, tmp_path_factory.mktemp("runner"), FROM_FORK="true")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "::error file=notes.md,line=1::" in result.stdout


# The review and the key -------------------------------------------------------------------------

#: The commit of the review action whose `src/github/operations/restore-config.ts` was read: on
#: a pull request it deletes `.claude/`, `.mcp.json`, `.claude.json`, `.gitmodules`,
#: `.ripgreprc`, `CLAUDE.md`, `CLAUDE.local.md` and `.husky/` from the checkout and takes them
#: from the base branch, before Claude Code reads any of them.
REVIEW_ACTION = "anthropics/claude-code-action@38c80c1a32cdbc0c6f34042464a0669d89363dde"


def test_the_review_action_is_the_one_whose_restore_was_read():
    """What keeps the API key from a pull request's own agent settings (a hook, a server, another
    address for the API) is the action itself. Moving the pin means reading that file again in
    the new version, then changing this test."""
    review = _jobs("claude-review.yml")["review"]
    action = next(s for s in review["steps"] if s.get("uses", "").startswith("anthropics/"))
    assert action["uses"] == REVIEW_ACTION
