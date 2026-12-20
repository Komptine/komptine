"""CLAUDE.md is loaded into every agent session's context, so it must stay under its limit."""

from __future__ import annotations

from pathlib import Path

CLAUDE_MD = Path(__file__).resolve().parents[1] / "CLAUDE.md"
LIMIT = 40_000


def test_claude_md_stays_under_its_size_limit():
    size = len(CLAUDE_MD.read_text(encoding="utf-8"))
    assert size < LIMIT, (
        f"CLAUDE.md holds {size} characters, over its {LIMIT} limit: move the detail of its "
        "longest entries to their reference file (its section « Maintaining this file »)."
    )
