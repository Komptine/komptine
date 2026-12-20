"""A comment the browser receives never describes a role.

Every role renders the same templates. An HTML comment, or a CSS or JavaScript comment inside
``<style>`` or ``<script>`` (or in a static ``.css``/``.js`` file), therefore reaches each
reader's page source. A note about access goes in a Jinja comment (``{# #}``), which the
server strips.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "src" / "komptine"

_ABOUT_A_ROLE = re.compile(r"fiscaliste|lecteur\b|read-only role|superuser", re.I)
_JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.S)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_CODE_BLOCK = re.compile(r"<(style|script)\b.*?</(?:style|script)>", re.S | re.I)
_CODE_COMMENT = re.compile(r"/\*.*?\*/|(?<![:\w])//[^\n]*", re.S)


def served_comments(path: Path) -> list[tuple[int, str]]:
    """(line, text) of each comment of *path* that a browser receives."""
    text = path.read_text(encoding="utf-8")
    # Jinja comments never leave the server; keep their line breaks for the line numbers.
    text = _JINJA_COMMENT.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)
    if path.suffix in (".css", ".js"):
        spans = [(0, len(text))]
    else:
        spans = [(m.start(), m.end()) for m in _CODE_BLOCK.finditer(text)]
    found = [(m.start(), m.group()) for m in _HTML_COMMENT.finditer(text)]
    for start, end in spans:
        found += [(start + m.start(), m.group()) for m in _CODE_COMMENT.finditer(text[start:end])]
    return [(text.count("\n", 0, pos) + 1, body) for pos, body in sorted(found)]


def _served_files() -> list[Path]:
    templates = sorted((ROOT / "templates").rglob("*.html"))
    static = sorted(p for p in (ROOT / "static").rglob("*") if p.suffix in (".css", ".js"))
    return templates + static


def test_no_served_comment_describes_a_role():
    files = _served_files()
    assert any(p.name == "bank.html" for p in files)
    found = [
        f"{path.relative_to(ROOT)}:{line}"
        for path in files
        for line, body in served_comments(path)
        if _ABOUT_A_ROLE.search(body)
    ]
    assert not found, f"comments a browser receives describe a role: {found}"


def test_the_scan_finds_served_comments_and_skips_jinja_ones(tmp_path):
    page = tmp_path / "page.html"
    page.write_text(
        "<!-- an html one -->\n"
        "<style>\n/* a css one */\n{# a jinja one, stripped #}\n</style>\n"
        "<script>\n// a js one\nvar url = 'https://example.test';\n</script>\n",
        encoding="utf-8",
    )
    assert [line for line, _ in served_comments(page)] == [1, 3, 7]
