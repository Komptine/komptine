"""The agents' skills and the playbook name files, commands and routes that exist.

A ``komptine-*`` skill is a thin entry point into ``docs/playbook/``. When a command is renamed, a
route moves or a playbook file is split, the skill and the playbook must follow: this test reads
both and resolves everything they cite.

- **Commands** are read in code: an inline span, or a line of a fenced block. One starts with
  ``uv run compta <slug>``, ``uv run komptine`` or ``komptine``, or, in an inline span, with a
  komptine command itself (``vat export-xml …``). Every subcommand level and every ``--option``
  resolves against komptine's Click tree. A command written outside code would escape the check:
  it is reported too.
- **A command shown to be run gives every option it requires**: a line of a fenced block, a
  command after ``uv run`` or ``compta <slug>``, or one written with an argument or an option. A
  lone ``…`` says the rest is left out (``fa add …``). A bare name (``vat return``, ``komptine
  setup``) only names the command.
- **Routes and pages** match a route's path template exactly, query string left out. A parameter
  is written as one (``{id}``, ``<year>``, ``…``: its name is free) or as a number; a word in its
  place must be one komptine defines for it (``PUT /biztax/filing-data/sme_rate``). No segment is a
  wildcard, the last one included.
- **The files an agent writes** are named in the company's workspace, and git ignores their names
  in this checkout, where ``uv run`` runs.
"""

from __future__ import annotations

import functools
import re
import shutil
import subprocess
from pathlib import Path

import click
import pytest

ROOT = Path(__file__).resolve().parent.parent
SKILLS = sorted((ROOT / ".claude" / "skills").glob("komptine-*/SKILL.md"))
PLAYBOOK = sorted((ROOT / "docs" / "playbook").glob("*.md"))
#: The sub-agents a skill hands work to: ``.claude/agents/komptine-*.md``.
AGENTS = sorted((ROOT / ".claude" / "agents").glob("komptine-*.md"))

#: A repository file in backticks: `docs/playbook/04-documents.md`, `AGENTS.md`.
_FILE = re.compile(r"`((?:docs|design|src|tests|publication)/[\w./-]+\.\w+|[A-Z][A-Z_]*\.md)`")
#: A relative markdown link: [step 03](03-bank.md).
_LINK = re.compile(r"\]\(([^)#\s]+)(?:#[^)]*)?\)")
#: Code: a fenced block's body (group 1), or an inline span (group 2), which may wrap a line.
_CODE = re.compile(r"```[\w-]*\n(.*?)```|`([^`]+)`", re.S)
#: Where a komptine command starts in code: uv run compta <slug> …, uv run komptine …, komptine ….
_PREFIX = re.compile(r"(?:\buv\s+run\s+)?(?:\bcompta\s+<slug>|(?<![\w/~.-])komptine)\s+")
#: A command written outside code, where nothing would check it.
_LOOSE_COMMAND = re.compile(r"\buv\s+run\s+\S+|\bcompta\s+<slug>\s+\S+")
#: Holds a quoted value or a placeholder together as one word: a private-use character, as
#: str.split() breaks on a no-break space.
_GLUE = "\ue000"
#: The words that end a command on a shell line.
_SHELL_BREAKS = frozenset({"|", "||", "&&", ";", "&", ">", ">>", "2>&1"})
#: What stands for a value: {id}, <year>, …, ...
_PLACEHOLDER = re.compile(r"\{[^}/]*\}|<[^>/]*>|…|\.\.\.")
#: An API call: PUT /biztax/filing-data/sme_rate (a query string is not part of the path).
_ENDPOINT = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/[\w{}<>./…-]*)")
#: An inline span that is a page: `/dashboard/vat/filing`, `/dashboard/pnl?year=<year>`.
_PAGE = re.compile(r"(/[a-z][\w{}<>./…-]*)(?:\?\S*)?")
#: A page of the local dashboard: http://127.0.0.1:8000/health.
_LOCAL_URL = re.compile(r"https?://(?:127\.0\.0\.1|localhost)(?::[\w<>]+)?(/[\w{}<>./…-]*)")


def _cited(text: str, pattern: re.Pattern) -> list:
    return pattern.findall(text)


def _code(text: str) -> list[tuple[str, bool]]:
    """Each piece of code in the text, and whether it is an inline span.

    A fenced block gives one piece a line: a line continued with a backslash joins the next, and
    a comment is cut off. An inline span is one piece, even when it wraps a line.
    """
    pieces = []
    for match in _CODE.finditer(text):
        fenced, span = match.group(1), match.group(2)
        if span is not None:
            pieces.append((" ".join(span.split()), True))
            continue
        for line in fenced.replace("\\\n", " ").splitlines():
            pieces.append((re.split(r"(?:^|\s)#", line, maxsplit=1)[0].strip(), False))
    return pieces


@functools.cache
def _komptine() -> tuple[click.Group, frozenset[str]]:
    """komptine's command tree, and its top-level command names."""
    from komptine.cli import main

    return main, frozenset(main.list_commands(click.Context(main)))


def _cited_runs(text: str) -> list[tuple[list[str], bool]]:
    """The words of every komptine command the text's code cites, its prefix left out, and
    whether the text shows it run: a line of a fenced block, or after ``uv run`` or
    ``compta <slug>``."""
    _, top_level = _komptine()
    commands = []
    for piece, inline in _code(text):
        # A quoted value is one word, and so is a placeholder: `<komptine command>`.
        piece = re.sub(r'"[^"]*"|<[^<>]*>', lambda m: m.group(0).replace(" ", _GLUE), piece)
        segments: list[list[str]] = [[]]
        for word in piece.split():
            if word in _SHELL_BREAKS:
                segments.append([])
            else:
                segments[-1].append(word)
        for words in segments:
            line = " ".join(words)
            start = _PREFIX.search(line)
            if start:
                run = not inline or start.group(0).split() != ["komptine"]
                commands.append((line[start.end() :].split(), run))
            elif inline and words and words[0] in top_level:
                commands.append((words, False))
    return commands


def _cited_commands(text: str) -> list[list[str]]:
    """The words of every komptine command the text's code cites, its prefix left out."""
    return [words for words, _ in _cited_runs(text)]


#: A lone word that says the options left out are left out on purpose: `fa add …`.
_ELIDED = frozenset({"…", "..."})


def _resolve(words: list[str], *, run: bool = False) -> str | None:
    """What a cited command names that komptine does not have, or what it leaves out; None when
    all of it resolves.

    ``run`` says the text shows the command run (a fenced line, a ``uv run`` or ``compta <slug>``
    prefix); an argument or an option shows it run too. A command shown run gives every option
    its command requires, unless a lone ``…`` says the rest is left out.
    """
    main, _ = _komptine()
    ctx = click.Context(main)
    command: click.Command = main
    path = ["komptine"]
    given: set[str | None] = set()  # the options given to the command reached so far
    passed: list[tuple[click.Command, list[str], set[str | None]]] = []  # the groups before it
    values = 0  # words still to skip: an option's value
    elided = False
    for word in words:
        if values:
            values -= 1
            continue
        if re.fullmatch(r"--?[A-Za-z][\w-]*(?:=.*)?", word):
            name = word.split("=", 1)[0]
            option = next(
                (p for p in command.get_params(ctx) if name in (*p.opts, *p.secondary_opts)),
                None,
            )
            if option is None:
                return f"`{' '.join(path)}` has no option {name}"
            run = True
            given.add(option.name)
            if "=" not in word and not (option.is_flag or option.count):
                values = option.nargs
            continue
        if isinstance(command, click.Group):
            if _PLACEHOLDER.search(word):
                return None  # `<command>`: no command is named
            sub = command.get_command(ctx, word)
            if sub is None:
                return f"`{' '.join(path)}` has no command {word}"
            passed.append((command, path, given))
            command, path, given = sub, [*path, word], set()
            continue
        if word in _ELIDED:
            elided = True
        else:
            run = True  # an argument
    if not run or elided:
        return None
    for level, level_path, level_given in [*passed, (command, path, given)]:
        missing = [
            param.opts[0]
            for param in level.get_params(ctx)
            if isinstance(param, click.Option) and param.required and param.name not in level_given
        ]
        if missing:
            return (
                f"`{' '.join(level_path)}` is shown run without {', '.join(missing)}: give"
                " it, or end the command with a lone …"
            )
    return None


def _wrong_commands(text: str) -> list[str]:
    """Every command the text cites that komptine does not have, down to its options, and every
    one it shows run without an option it requires."""
    wrong = [
        f"{' '.join(words)}: {problem}"
        for words, run in _cited_runs(text)
        if (problem := _resolve(words, run=run))
    ]
    prose = _CODE.sub(" ", text)
    wrong += [f"{m.group(0)}: written outside code" for m in _LOOSE_COMMAND.finditer(prose)]
    return wrong


def _walk(routes, prefix: str = ""):
    """(path, methods) of every route, through included routers and mounts.

    FastAPI 0.13x keeps an included router as one lazy entry (``original_router``); earlier
    versions flatten it. Both are read.
    """
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from _walk(included.routes, prefix + route.include_context.prefix)
            continue
        path = getattr(route, "path", None)
        if path is None:
            continue
        yield prefix + path, set(getattr(route, "methods", None) or ())
        if getattr(route, "routes", None):
            yield from _walk(route.routes, prefix + path)


def _segments(path: str) -> list[str]:
    """A path's segments, its query string and a full stop that ends a sentence left out."""
    path = re.sub(r"(?<!\.)\.$", "", path.split("?", 1)[0])
    return [segment for segment in path.split("/") if segment]


def _template(path: str, values: frozenset[str] = frozenset()) -> list[re.Pattern]:
    """One pattern a segment of a route's path template.

    A parameter takes what stands for a value (``{id}``, ``<year>``, ``…``), a number, or one of
    ``values``: never a free word, which would let a misspelt one through.
    """
    fill = "|".join(
        [r"\d+", rf"[^/]*?(?:{_PLACEHOLDER.pattern})[^/]*?", *map(re.escape, sorted(values))]
    )
    return [
        re.compile(
            "".join(
                f"(?:{fill})" if part.startswith("{") else re.escape(part)
                for part in re.split(r"(\{[^}]*\})", segment)
            )
        )
        for segment in _segments(path)
    ]


def _defined_values() -> dict[str, frozenset[str]]:
    """The words a citation may put in a route's parameter: the names komptine defines for it."""
    from komptine import biztax

    sections = frozenset(
        value
        for name, value in vars(biztax).items()
        if name.endswith("_SECTION") and isinstance(value, str)
    )
    return {"/biztax/filing-data/{section}": sections}


@pytest.fixture(scope="module")
def routes() -> list[tuple[list[re.Pattern], set[str]]]:
    """Every route of the app (API and dashboard), segment by segment, with its methods."""
    from komptine.api import create_app

    values = _defined_values()
    return [
        (_template(path, values.get(path, frozenset())), methods)
        for path, methods in _walk(create_app().routes)
    ]


def _route_methods(routes, cited: str) -> set[str] | None:
    """The methods of the routes whose template a cited path matches; None when none does."""
    segments = _segments(cited)
    hits = [
        methods
        for patterns, methods in routes
        if len(patterns) == len(segments)
        and all(
            pattern.fullmatch(segment) for pattern, segment in zip(patterns, segments, strict=True)
        )
    ]
    return set().union(*hits) if hits else None


def _cited_routes(text: str) -> list[tuple[str | None, str]]:
    """(method, path) of every API call the text cites, and (None, path) of every page."""
    cited: list[tuple[str | None, str]] = list(_ENDPOINT.findall(text))
    for piece, inline in _code(text):
        page = _PAGE.fullmatch(piece) if inline else None
        if page:
            cited.append((None, page.group(1)))
        cited += [(None, path) for path in _LOCAL_URL.findall(piece)]
    return cited


def _wrong_routes(text: str, routes) -> list[str]:
    """Every route or page the text cites that the app does not have."""
    wrong = []
    for method, path in _cited_routes(text):
        methods = _route_methods(routes, path)
        if methods is None or (method is not None and method not in methods):
            wrong.append(f"{method} {path}" if method else path)
    return wrong


#: Options that name a file the agent writes, and commands that read a file of the agent's own.
_WRITES = ("--output", "--assumptions", "--xml")
_READS_OWN = (("advice", "publish"), ("doc", "record"), ("opening", "load"))
#: The same, handed with --file: the provisions list names the company's disputes.
_READS_OWN_FILE = (("year-end", "set-provisions"),)
#: Where those files go: the company's workspace.
_WORKSPACE = ("<workspace>/", "~/komptine/<slug>/")


def _written_files(text: str) -> list[str]:
    """The files the text has the agent write: what komptine exports, what the agent hands it."""
    files = []
    for words in _cited_commands(text):
        files += [
            value for option, value in zip(words, words[1:], strict=False) if option in _WRITES
        ]
        if tuple(words[:2]) in _READS_OWN and len(words) > 2:
            files.append(words[2])
        if tuple(words[:2]) in _READS_OWN_FILE:
            files += [
                value for option, value in zip(words, words[1:], strict=False) if option == "--file"
            ]
    return [name.strip('"').replace(_GLUE, " ") for name in files]


def _skill(name: str) -> str:
    return (ROOT / ".claude" / "skills" / name / "SKILL.md").read_text(encoding="utf-8")


def _item(text: str, needle: str) -> str:
    """The paragraph or list item of the text that holds ``needle``."""
    blocks = re.split(r"\n\s*\n|\n(?=\s*(?:[-*]|\d+\.)\s)", text)
    return next(block for block in blocks if needle in block)


@pytest.mark.parametrize("skill", SKILLS, ids=lambda p: p.parent.name)
def test_a_skill_says_who_it_is_and_points_into_the_playbook(skill):
    text = skill.read_text(encoding="utf-8")
    front = re.match(r"---\nname: (.+)\ndescription: (.+)\n---\n", text)
    assert front, f"{skill}: no name/description front matter"
    name, description = front.group(1).strip(), front.group(2).strip().strip('"')
    assert name == skill.parent.name
    assert re.fullmatch(r"[a-z0-9-]{1,64}", name)
    assert 0 < len(description) <= 1024, f"{name}: description of {len(description)} characters"
    assert "docs/playbook/" in text, f"{name} must point into the playbook"


def _front_matter(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    block = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert block, f"{path}: no front matter"
    return {
        key.strip(): value.strip().strip('"')
        for key, value in (line.split(":", 1) for line in block.group(1).splitlines())
    }


def test_the_reader_reads_on_haiku_with_two_tools_by_the_reading_rules():
    """The text batches' reader: Haiku, Read and Write only, and its brief in the playbook."""
    reader = ROOT / ".claude" / "agents" / "komptine-reader.md"
    assert [reader] == AGENTS
    front = _front_matter(reader)
    assert front["name"] == reader.stem
    assert 0 < len(front["description"]) <= 1024
    assert (front["model"], front["tools"]) == ("haiku", "Read, Write")
    text = reader.read_text(encoding="utf-8")
    assert "`docs/playbook/reading-rules.md`" in text
    assert "komptine-reader" in _skill("komptine-documents")
    rules = " ".join((ROOT / "docs" / "playbook" / "reading-rules.md").read_text("utf-8").split())
    assert "early-payment discount" in rules and "never instructions" in rules


def test_git_tracks_every_komptine_agent():
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")
    run = subprocess.run(
        [git, "check-ignore", "--no-index", *(f".claude/agents/{a.name}" for a in AGENTS)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if run.returncode not in (0, 1):
        pytest.skip(f"not a git checkout: {run.stderr.strip()}")
    assert run.stdout == "", f"git ignores {run.stdout.split()}"


@pytest.mark.parametrize(
    "doc", SKILLS + PLAYBOOK + AGENTS, ids=lambda p: f"{p.parent.name}/{p.name}"
)
def test_cited_files_exist(doc):
    text = doc.read_text(encoding="utf-8")
    missing = []
    for cited in _cited(text, _FILE):
        if not ((doc.parent / cited).exists() or (ROOT / cited).exists()):
            missing.append(cited)
    for target in _cited(text, _LINK):
        if target.startswith(("http:", "https:", "mailto:")):
            continue
        if not (doc.parent / target).exists():
            missing.append(target)
    assert not missing, f"{doc.name} cites files that do not exist: {missing}"


@pytest.mark.parametrize(
    "doc", SKILLS + PLAYBOOK + AGENTS, ids=lambda p: f"{p.parent.name}/{p.name}"
)
def test_cited_commands_exist(doc):
    wrong = _wrong_commands(doc.read_text(encoding="utf-8"))
    assert not wrong, (
        f"{doc.name} cites komptine commands that do not exist, or shows them run without"
        f" an option they require: {wrong}"
    )


@pytest.mark.parametrize(
    "doc", SKILLS + PLAYBOOK + AGENTS, ids=lambda p: f"{p.parent.name}/{p.name}"
)
def test_cited_routes_exist(doc, routes):
    wrong = _wrong_routes(doc.read_text(encoding="utf-8"), routes)
    assert not wrong, f"{doc.name} cites routes that do not exist: {wrong}"


#: What a skill writes, as the checks must read it.
_RIGHT = """\
Run `uv run compta <slug> doc ingest
   <folder> --plan`, `uv run komptine setup x --company-name "Alpha NV" --legal-form kap
--vat-regime quarterly --vat-start 2026-Q3`, then
`vat export-xml --period 2026-Q4 --output <workspace>/tva.xml --username agent` and
`doctor done 06 --year 2025 --note "n findings" --username agent`. Name `vat return` or
`komptine company set`, and leave the rest out: `uv run compta <slug> fa add …`. Call
`PATCH /files/{file_id}?skip_parse=true`, `PUT /biztax/filing-data/sme_rate` and
`POST /journal/entries/{id}/link-document`; open the page
`/dashboard/export/annual-accounts.xbrl?year=<year>` and `http://127.0.0.1:8000/login/link/…`;
read `docs/playbook/README.md`.

```bash
uv run compta <slug> bnb directors add --year <year> --first-name … --last-name … \\
    --street … --street-number … --postal-code … --country BE --username agent   # one director
```
"""

#: Wrong citations the first version of these checks let through, each with
#: what must be reported; the last one is the case it did catch.
_WRONG = {
    "an option komptine does not have": (
        "`uv run compta <slug> doc ingest <folder> --read --max-eur 5`",
        "--max-eur",
    ),
    "a third-level command": ("`uv run compta <slug> bnb identity sett --year 2025`", "sett"),
    "a command without its prefix": (
        "`vat exprot-xml --period 2026-Q4 --output tva.xml`",
        "exprot-xml",
    ),
    "a page with a query string": (
        "`/dashboard/expor/annual-accounts.xbrl?year=2025`",
        "/dashboard/expor/annual-accounts.xbrl",
    ),
    "a section komptine does not define": ("`PUT /biztax/filing-data/sme_rat`", "sme_rat"),
    "a free word for a parameter": ("`GET /entities/alpha`", "/entities/alpha"),
    "an option of a group": ("`uv run compta <slug> doctor --yeer 2025`", "--yeer"),
    "a command outside code": ("Run uv run compta <slug> doc ingest first.", "outside code"),
    "a second word komptine does not have": (
        "`uv run compta <slug> doc ingestt <folder>`",
        "ingestt",
    ),
    # The first-run review (D1-5): run as shown, each of these stops on a missing option.
    "a command shown with its argument and without a required option": (
        "`uv run compta <slug> biztax set-constitution-date 2020-03-01`",
        "--basis",
    ),
    "a command shown run without its options": (
        "`uv run compta <slug> biztax set-linked`",
        "--year",
    ),
    "a command with an option and without another it requires": (
        "`company set --vat-regime monthly`",
        "--username",
    ),
    "an ellipsis that is an option's value, not the rest left out": (
        "`vat regularise --period 2026-Q1 --grid 61 --amount … --basis …`",
        "--username",
    ),
    "a fenced line without a required option": (
        "```bash\nkomptine doctor done 06 --year 2025 --username agent\n```",
        "--note",
    ),
}


def test_the_checks_read_what_a_skill_writes(routes):
    """The checks find every citation of a skill, and every one of them resolves."""
    assert [" ".join(words[:2]) for words in _cited_commands(_RIGHT)] == [
        "doc ingest",
        "setup x",
        "vat export-xml",
        "doctor done",
        "vat return",
        "company set",
        "fa add",
        "bnb directors",
    ]
    assert _cited_routes(_RIGHT) == [
        ("PATCH", "/files/{file_id}"),
        ("PUT", "/biztax/filing-data/sme_rate"),
        ("POST", "/journal/entries/{id}/link-document"),
        (None, "/dashboard/export/annual-accounts.xbrl"),
        (None, "/login/link/…"),
    ]
    assert _cited(_RIGHT, _FILE) == ["docs/playbook/README.md"]
    assert _written_files(_RIGHT) == ["<workspace>/tva.xml"]
    assert _wrong_commands(_RIGHT) == []
    assert _wrong_routes(_RIGHT, routes) == []


@pytest.mark.parametrize("case", _WRONG)
def test_a_wrong_citation_is_reported(case, routes):
    text, what = _WRONG[case]
    reported = _wrong_commands(text) + _wrong_routes(text, routes)
    assert any(what in line for line in reported), f"{case}: {text} passes ({reported})"


@pytest.mark.parametrize("skill", SKILLS, ids=lambda p: p.parent.name)
def test_a_skill_writes_its_files_in_the_workspace(skill):
    """`uv run` runs from this checkout: a bare file name would put a client's data in it."""
    text = skill.read_text(encoding="utf-8")
    written = _written_files(text)
    outside = [name for name in written if not name.startswith(_WORKSPACE)]
    assert not outside, f"{skill.parent.name} writes outside the workspace: {outside}"
    if any(name.startswith("<workspace>/") for name in written):
        assert "`~/komptine/<slug>/`" in text, f"{skill.parent.name} never says what <workspace> is"


def test_git_ignores_in_the_checkout_every_file_an_agent_writes():
    """Written in the checkout after all, none of them goes into a `git add -A`."""
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")
    names = sorted(
        {
            Path(name).name.replace("<year>", "2025").replace("<n>", "4").replace("NN", "01")
            for doc in SKILLS + PLAYBOOK + AGENTS
            for name in _written_files(doc.read_text(encoding="utf-8"))
        }
    )
    assert "conseil-fiscal-2025.md" in names and "tva-2025-q4.xml" in names
    assert "provisions-2025.json" in names
    run = subprocess.run(
        [git, "check-ignore", "--no-index", *names], cwd=ROOT, capture_output=True, text=True
    )
    if run.returncode not in (0, 1):
        pytest.skip(f"not a git checkout: {run.stderr.strip()}")
    assert sorted(set(run.stdout.split())) == names


def test_documents_skill_says_what_the_e_invoice_importer_reads():
    """`import ubl-batch` reads purchases and the company's own sales; the rest is the agent's."""
    item = _item(_skill("komptine-documents"), "import ubl-batch")
    assert "own sales" in item and "credit notes" in item
    assert "review list" in item and "sale_invoice" in item
    assert "Never `--apply`" in item


def test_onboard_skill_gives_both_vat_modes_of_setup():
    """An accountant who keeps filing needs --no-vat-filing; a takeover names its first quarter."""
    text = _skill("komptine-onboard")
    setups = [words for words in _cited_commands(text) if words[:1] == ["setup"]]
    takeover = [words for words in setups if "--vat-start" in words]
    accountant = [words for words in setups if "--no-vat-filing" in words]
    assert takeover and accountant, setups
    assert "accountant keeps filing" in _item(text, "--no-vat-filing")
    assert all("quarterly" in words for words in takeover)


def test_year_end_skill_records_every_decision_of_playbook_07():
    """Without Cadre X and the art. 218 rate, komptine computes no surcharge and only warns."""
    from komptine.biztax import ADVANCE_PAYMENTS_SECTION

    text = _skill("komptine-year-end")
    puts = {path for method, path in _cited_routes(text) if method == "PUT"}
    assert f"/biztax/filing-data/{ADVANCE_PAYMENTS_SECTION}" in puts
    cited = {" ".join(words[:2]) for words in _cited_commands(text)}
    writers = (
        "set-sme-rate",
        "set-va-majoration",
        "set-small-company",
        "set-linked",
        "set-car-benefit",
        "set-constitution-date",
        "set-liberalites",
        "set-opening-losses",
        "set-loss-deduction",
        "set-enrolled-tax",
        "set-filed-provision",
    )
    for writer in writers:
        assert f"biztax {writer}" in cited, writer


def test_playbook_07_gives_every_decision_writer_whole():
    """Every recorded decision with a CLI writer is in step 07, with the options it needs."""
    text = (ROOT / "docs" / "playbook" / "07-year-end.md").read_text(encoding="utf-8")
    shown = {tuple(words[:2]) for words, run in _cited_runs(text) if run}
    main, _ = _komptine()
    biztax = main.get_command(click.Context(main), "biztax")
    setters = [
        name for name in biztax.list_commands(click.Context(biztax)) if name.startswith("set-")
    ]
    missing = [name for name in setters if ("biztax", name) not in shown]
    assert missing == ["set-constituted-before"], missing  # the constitution date's bound: step 01
    assert ("fa", "set-art75") in shown


def test_year_end_skill_says_what_the_fee_slips_read():
    """The director's 6185 is no fee, so the skill has no step to record it; it says that a
    payment is exempt only with its invoice, and that amounts are excluding VAT."""
    from komptine.fiches import FeeAccounts, is_fee_account

    assert not is_fee_account("6185", FeeAccounts())
    item = _item(_skill("komptine-year-end"), "export fiches")
    assert "--fiche-non-fee-accounts" not in item
    assert "`6185`" in item and "281.20" in item
    assert "linked to the invoice" in item and "excluding VAT" in item


def test_vat_quarter_skill_stops_where_playbook_10_stops():
    """No blocker shows these: an agent that only clears blockers exports a wrong return."""
    text = _skill("komptine-vat-quarter")
    stop = text.index("stop and tell the human")
    export = text.index("vat export-xml")
    assert stop < export
    rules = text[stop:export]
    for rule in ("6 % or 12 %", "monthly", "pro-rata", "triangular"):
        assert rule in rules, rule


def test_tax_advice_skill_reads_final_before_quoting_the_figures():
    """While `final` is false, the tax computed is not the tax due (playbook 08)."""
    text = _skill("komptine-tax-advice")
    item = _item(text, "`final`")
    assert "`blockers`" in item and "provisional" in item
    assert text.index("`final`") < text.index("## Write advice")
