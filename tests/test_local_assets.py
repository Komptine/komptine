"""The pages load nothing from another site: fonts, styles and scripts come from this server.

A page that fetched its fonts from a CDN would tell that CDN who reads the books and when,
in local mode too.
"""

import re
from pathlib import Path

import komptine

PACKAGE = Path(komptine.__file__).parent
TEMPLATES = PACKAGE / "templates"
STATIC = PACKAGE / "static"
FONTS = STATIC / "fonts"

#: A resource the browser fetches by itself, from another origin (with or without scheme).
_REMOTE_IN_HTML = re.compile(
    r"<(?:link|script|img|iframe|source|video|audio)\b[^>]*\b(?:href|src)\s*=\s*[\"']?"
    r"(?:https?:)?//",
    re.IGNORECASE,
)
_REMOTE_IN_CSS = re.compile(r"(?:url\(\s*[\"']?(?:https?:)?//|@import)", re.IGNORECASE)


def test_no_template_loads_a_resource_from_another_site():
    offenders = [
        f"{path.name}:{text[: m.start()].count(chr(10)) + 1}"
        for path in sorted(TEMPLATES.rglob("*.html"))
        for text in [path.read_text(encoding="utf-8")]
        for m in _REMOTE_IN_HTML.finditer(text)
    ]
    assert offenders == []


def test_no_stylesheet_imports_from_another_site():
    offenders = [
        path.name
        for path in sorted(STATIC.rglob("*.css"))
        if _REMOTE_IN_CSS.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_each_font_the_design_names_is_bundled_with_its_licence():
    tokens = (STATIC / "ledger.css").read_text(encoding="utf-8")
    families = set(re.findall(r"--font-(?:sans|serif|mono):\s*'([^']+)'", tokens))
    assert families == {"Inter", "Source Serif 4", "JetBrains Mono"}

    fonts_css = (FONTS / "fonts.css").read_text(encoding="utf-8")
    declared = set(re.findall(r"font-family:\s*'([^']+)'", fonts_css))
    assert declared == families
    for name in re.findall(r"url\('([^']+)'\)", fonts_css):
        assert (FONTS / name).read_bytes()[:4] == b"wOF2", name
    licences = {p.name for p in FONTS.glob("*-OFL.txt")}
    assert licences == {"Inter-OFL.txt", "JetBrainsMono-OFL.txt", "SourceSerif4-OFL.txt"}
