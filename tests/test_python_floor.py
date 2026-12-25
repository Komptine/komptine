"""The Python version komptine asks for is said the same way everywhere.

``pyproject.toml`` decides it. The pages that tell someone what to install and the linter's
target follow. The lock file follows too, and keeps every floor ``pyproject.toml`` sets:
several of them exist to keep a release with a known vulnerability out.
"""

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parent.parent
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

#: The pages that name the Python version to install.
PAGES = ("README.md", "DEPLOYMENT.md", "CLAUDE.md", "docs/playbook/01-setup.md")


def _floor() -> str:
    """``3.11`` from ``requires-python = ">=3.11"``."""
    match = re.fullmatch(r">=(3\.\d+)", PROJECT["project"]["requires-python"])
    assert match, "requires-python is one floor, written >=3.x"
    return match.group(1)


def test_every_page_names_the_python_floor_of_pyproject():
    floor = _floor()
    for page in PAGES:
        text = (ROOT / page).read_text(encoding="utf-8")
        named = set(re.findall(r"Python (?:>=)?(3\.\d+)", text))
        assert named == {floor}, f"{page} names Python {sorted(named)}, pyproject.toml {floor}"


def test_the_linter_targets_the_python_floor():
    assert PROJECT["tool"]["ruff"]["target-version"] == "py" + _floor().replace(".", "")


def test_the_lock_file_keeps_every_floor_of_pyproject():
    """A floor raised without a new lock file would leave the old release installed."""
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert lock["requires-python"] == PROJECT["project"]["requires-python"]
    locked: dict[str, list[Version]] = {}
    for package in lock["package"]:
        locked.setdefault(package["name"], []).append(Version(package["version"]))
    for line in PROJECT["project"]["dependencies"]:
        requirement = Requirement(line)
        versions = locked[canonicalize_name(requirement.name)]
        outside = [str(version) for version in versions if version not in requirement.specifier]
        assert not outside, f"uv.lock holds {requirement.name} {outside}, outside {line!r}"
