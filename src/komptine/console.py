"""Run a komptine command or Python script with one company's explicit environment.

The company's environment is ``<repository>/<company>.env`` (a Turso company) or
the ``.env`` of its local workspace created by ``komptine setup`` (``~/komptine/<company>/``,
or under ``KOMPTINE_WORKSPACES``). When both exist, nothing runs: compta never guesses
which database a command is meant for.

Usage: python -m komptine.console alpha accounts list
       python -m komptine.console alpha --python scripts/tmp/question.py
"""

from __future__ import annotations

import logging
import os
import re
import runpy
import sys
from pathlib import Path

from dotenv import dotenv_values
from dotenv.parser import parse_stream

from komptine.branding import check_display_name, display_name
from komptine.utils import utf8_output

_PREFIXES = ("TURSO_", "R2_", "INTERCOMPANY_", "KOMPTINE_", "ANTHROPIC_", "GITHUB_")


def company_env_file(company: str, root: Path) -> Path:
    """The company's environment: the repository's ``<company>.env``, or its workspace's.

    Both existing is refused: the two name different databases.
    """
    from komptine.workspace import repository_env, workspaces_root

    if not re.fullmatch(r"[a-z0-9_-]+", company):
        raise ValueError("Company must be a lowercase name, without a path")
    repo_env = repository_env(company, root)
    local_dir = workspaces_root() / company
    local_env = local_dir / ".env"
    if repo_env.is_file() and local_env.is_file():
        raise ValueError(
            f"Two environments for {company}: {repo_env} (in the repository) and {local_env} "
            "(a local workspace) name different databases. Rename or remove one of them."
        )
    if repo_env.is_file():
        return repo_env
    if local_env.is_file():
        return local_env
    raise ValueError(
        f"No environment for {company}: neither {repo_env} nor {local_env} exists "
        f"(create a local company with `komptine setup {company} …`)"
    )


def load_company(company: str, root: Path) -> Path:
    """Load the company's environment in place of any other company's; returns its file."""
    path = company_env_file(company, root)
    with path.open(encoding="utf-8-sig") as stream:
        seen = set()
        for item in parse_stream(stream):
            if item.error or (item.key is not None and item.value is None):
                raise ValueError(f"Invalid environment entry at line {item.original.line}")
            if item.key in seen:
                raise ValueError(f"Duplicate environment key: {item.key}")
            if item.key:
                seen.add(item.key)
    values = dotenv_values(path, encoding="utf-8-sig", interpolate=False)
    if values.get("KOMPTINE_DB_PATH"):
        if values.get("TURSO_DATABASE_URL"):
            raise ValueError(
                f"{path} names two databases (KOMPTINE_DB_PATH and TURSO_DATABASE_URL)"
            )
    elif not values.get("TURSO_DATABASE_URL") or not values.get("TURSO_AUTH_TOKEN"):
        raise ValueError(f"Database credentials missing in {path}")
    elif values["TURSO_DATABASE_URL"] == values.get("INTERCOMPANY_DB_URL"):
        raise ValueError("The company and its counterparty must have different databases")
    # A previous company's omitted keys must never carry over into this invocation.
    for key in list(os.environ):
        if key.startswith(_PREFIXES):
            del os.environ[key]
    os.environ.update(values)
    check_display_name()
    from komptine.db import close_cached_connection

    close_cached_connection()
    return path


def main() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    utf8_output()
    args = sys.argv[1:]
    if not args or args[0] in {"-h", "--help"}:
        print(__doc__)
        return
    company, *command = args
    root = Path(__file__).resolve().parents[2]
    try:
        env_file = load_company(company, root)
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
    shown = env_file.name if env_file.parent == root else env_file
    print(f"{display_name()} — {company} ({shown})", file=sys.stderr)
    from komptine.db import close_cached_connection

    try:
        if command and command[0] == "--python":
            if len(command) < 2:
                raise SystemExit("--python requires a script path")
            sys.argv = command[1:]
            runpy.run_path(sys.argv[0], run_name="__main__")
        else:
            from komptine.cli import main as cli

            cli(args=command or ["--help"], prog_name=f"compta {company}")
    finally:
        close_cached_connection()


if __name__ == "__main__":
    main()
