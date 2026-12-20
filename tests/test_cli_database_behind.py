"""A command run on a database behind the code says to run `komptine db init`.

Only `komptine db init`, `serve` and `setup` apply migrations. A command that meets a column
a pending migration adds names the migration and the command to run, not a traceback.
"""

from __future__ import annotations

import shutil
import sqlite3

import click
import pytest
from click.testing import CliRunner

from komptine.cli import main
from komptine.db import get_connection, shipped_path
from tests.dbtemplate import apply_schema

MIGRATION = "501_playbook_steps_books.sql"
HINT = "Apply it with `komptine db init`"


@pytest.fixture
def database(tmp_path, monkeypatch):
    """A local company's database, and a version of komptine with one more migration."""
    folder = tmp_path / "shipped"
    folder.mkdir()
    for shipped in shipped_path("migrations").glob("*.sql"):
        shutil.copy(shipped, folder / shipped.name)
    (folder / MIGRATION).write_text(
        "ALTER TABLE playbook_steps ADD COLUMN books_fingerprint TEXT;\n"
    )
    monkeypatch.setattr(
        "komptine.cli.shipped_path",
        lambda *parts: folder if parts == ("migrations",) else shipped_path(*parts),
    )
    path = tmp_path / "komptine.db"
    conn = sqlite3.connect(path)
    apply_schema(conn)
    conn.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('name', 'Exemple SRL')")
    conn.commit()
    conn.close()
    monkeypatch.setenv("KOMPTINE_DB_PATH", str(path))
    return path


def _behind(path) -> None:
    """The database as a workspace created before the migration has it."""
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE playbook_steps DROP COLUMN books_fingerprint")
    conn.commit()
    conn.close()


def _probe(monkeypatch, body) -> None:
    """A `komptine probe` command that runs *body*, for this test only."""
    monkeypatch.setitem(main.commands, "probe", click.Command("probe", callback=body))


def test_doctor_on_a_database_behind_names_db_init(database):
    _behind(database)
    runner = CliRunner()
    behind = runner.invoke(main, ["doctor", "--year", "2025"])
    assert behind.exit_code == 1
    assert (
        f"Error: The database is behind this version of Komptine: 1 migration is not applied "
        f"({MIGRATION}), and the command needs what it adds (no such column: "
        f"books_fingerprint). {HINT} (`komptine serve` applies migrations when it starts)."
    ) in behind.output

    init = runner.invoke(main, ["db", "init", "--entity-name", "Exemple SRL"], input="\n")
    assert init.exit_code == 0, init.output
    assert f"Applied migration: {MIGRATION}" in init.output
    doctor = runner.invoke(main, ["doctor", "--year", "2025"])
    assert doctor.exit_code == 0, doctor.output


def test_several_migrations_are_counted(database):
    _behind(database)
    (database.parent / "shipped" / "502_more.sql").write_text("-- more\n")
    behind = CliRunner().invoke(main, ["doctor", "--year", "2025"])
    assert behind.exit_code == 1
    assert f"migrations are not applied ({MIGRATION} to " in behind.output
    assert "Apply them with `komptine db init`" in behind.output


def test_a_message_of_the_command_s_own_is_seen_through(database, monkeypatch):
    _behind(database)

    def body() -> None:
        conn = get_connection()
        try:
            conn.execute("SELECT books_fingerprint FROM playbook_steps").fetchall()
        except sqlite3.OperationalError as exc:
            raise click.ClickException(str(exc)) from exc
        finally:
            conn.close()

    _probe(monkeypatch, body)
    result = CliRunner().invoke(main, ["probe"])
    assert result.exit_code == 1
    assert HINT in result.output


def test_the_error_of_a_database_up_to_date_is_left_as_it_was(database, monkeypatch):
    (database.parent / "shipped" / MIGRATION).unlink()  # nothing is pending
    error = sqlite3.OperationalError("no such column: misspelt")

    def body() -> None:
        raise error

    _probe(monkeypatch, body)
    result = CliRunner().invoke(main, ["probe"])
    assert result.exception is error


def test_a_migration_that_fails_is_its_own_error(database, monkeypatch, tmp_path):
    """`db init` applying a migration that fails: running `db init` again is no answer."""
    folder = tmp_path / "migrations"
    folder.mkdir()
    (folder / "503_bad.sql").write_text("UPDATE no_such_table SET x = 1;\n")
    monkeypatch.setattr("komptine.cli.shipped_path", lambda *_parts: folder)
    result = CliRunner().invoke(main, ["db", "init", "--entity-name", "Exemple SRL"], input="\n")
    assert isinstance(result.exception, sqlite3.OperationalError)
    assert str(result.exception) == "no such table: no_such_table"
