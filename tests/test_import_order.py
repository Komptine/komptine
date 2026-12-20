"""The suite passes whatever order its files run in.

``komptine.api`` and ``komptine.dashboard`` bind ``get_connection`` when they are first
imported. A fixture that patches ``komptine.db.get_connection`` and is the first to
import them leaves its fake bound in those modules for the rest of the session:
monkeypatch's undo restores the fake, and every later test reads a dead per-test
database. ``tests/conftest.py`` imports both modules first, so no fixture can be
their first importer.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_account_page_tests_do_not_break_a_later_local_mode_test():
    """The selection that failed when tests/test_auth.py ran before tests/test_local_mode.py."""
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/test_auth.py::TestAccountPage",
            "tests/test_local_mode.py::test_signing_out_the_other_sessions_revokes_the_unused_links",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout[-3000:]
