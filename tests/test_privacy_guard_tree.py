"""The privacy guard over a whole tree, and the two shapes of data a statement brings along."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests.test_privacy_guard import guard


def _repository(folder, files: dict[str, str]):
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
            cwd=folder,
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "everything in one commit")
    return folder


def _communication(body: int) -> str:
    """A structured communication with valid check digits, built at run time."""
    digits = f"{body:010d}{body % 97 or 97:02d}"
    return f"{digits[:3]}/{digits[3:7]}/{digits[7:]}"


def test_a_valid_structured_communication_is_found_and_an_invalid_one_is_not():
    allow = guard.Allowlist.parse("")
    valid = _communication(4815162342)
    found = guard.scan_line("notes.md", 1, f"paid with +++{valid}+++", allow)
    assert [finding.kind for finding in found] == ["structured communication"]
    wrong = f"{valid[:-2]}{(int(valid[-2:]) + 1) % 97:02d}"
    assert guard.scan_line("notes.md", 1, f"paid with +++{wrong}+++", allow) == []
    admitted = guard.Allowlist.parse(f"value:{valid}")
    assert guard.scan_line("notes.md", 1, f"+++{valid}+++", admitted) == []


@pytest.mark.parametrize("name", ["dump.json", "export.sql", "rows.jsonl"])
def test_a_data_file_in_a_text_kind_is_refused_outside_the_allowlist(tmp_path, name):
    repo = _repository(tmp_path, {name: "nothing to see\n"})
    assert [f.path for f in guard.scan_tree(repo, "HEAD", guard.Allowlist.parse(""))] == [name]
    assert guard.scan_tree(repo, "HEAD", guard.Allowlist.parse(f"path:{name}")) == []


def test_the_whole_tree_is_read_even_when_one_commit_brought_it(tmp_path, capsys):
    """A first commit has no base to compare with: ``--all`` reads it."""
    repo = _repository(tmp_path, {"a/b.py": f"REF = '{_communication(4815162342)}'\n"})
    assert guard.main(["--all", "--repo", str(repo)]) == 1
    out = capsys.readouterr().out
    assert "structured communication" in out and "a/b.py" in out
    assert _communication(4815162342) not in out  # printed masked


def test_this_repository_s_tree_is_read_on_every_push_to_master():
    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github" / "workflows" / "privacy.yml").read_text(encoding="utf-8")
    assert "privacy_guard.py --all" in workflow
    assert "branches: [master]" in workflow
