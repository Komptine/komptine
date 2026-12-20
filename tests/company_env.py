"""A company's environment never reaches the test suite.

A sourced company ``.env`` holds a GitHub token, which would file real issues, an
Anthropic key, which would spend credit, R2 keys and ``KOMPTINE_FILES_DIR``, which would
write into the company's documents, and ``KOMPTINE_DB_PATH``, which would open its database.

``tests/conftest.py`` imports this module first: importing it drops every variable of
those families, before anything imports komptine (some modules read the environment at
import time). The conftest drops them again before each test, since an earlier test
may load an env file into ``os.environ`` for good. They are the families ``compta``
purges before it runs one company's command (``komptine.console._PREFIXES``);
``tests/test_suite_environment.py`` keeps the two lists equal.
"""

from __future__ import annotations

import os

COMPANY_ENV_PREFIXES = (
    "TURSO_",
    "R2_",
    "INTERCOMPANY_",
    "KOMPTINE_",
    "ANTHROPIC_",
    "GITHUB_",
)
#: The HTTP Basic sign-in fixture sets this before the per-test cleanup.
SUITE_ENV_KEPT = frozenset({"KOMPTINE_BASIC_AUTH"})


def company_env_keys(environ) -> list[str]:
    """The variables of a company's environment present in *environ*."""
    return [k for k in environ if k.startswith(COMPANY_ENV_PREFIXES) and k not in SUITE_ENV_KEPT]


for _key in company_env_keys(os.environ):
    del os.environ[_key]
