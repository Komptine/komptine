"""Guard: migrations must never hard-code a per-database autoincrement id.

A migration runs against *every* komptine instance (one database per company, and
every future company's). Autoincrement primary keys (``entity_id``, ``tx_id``,
``position_id`` …) name a *different* row in each database, so a seed that
``INSERT … VALUES``-es a literal integer into an ``*_id`` column will silently
attach itself to an unrelated record everywhere except the DB it was written
against.

For example, a seed of Form 275F tax-haven beneficiaries by a literal
``entity_id`` is right in the database it was written against, but a literal
``entity_id`` names a different row in every other database: it would declare an
unrelated party as a beneficiary there. ``INSERT … SELECT … WHERE name IN (…)``
reaches the row by a natural key instead.

Safe patterns this guard deliberately allows:
  * ``INSERT … SELECT …`` (derives ids from live rows — no literals)
  * ``VALUES`` into natural-key columns only (account ``code``, ``company_info``
    ``key``/``value``, VAT numbers, …)

Flagged pattern: a bare integer literal in a column whose name ends in ``_id``
inside a ``VALUES`` tuple.
"""

from __future__ import annotations

import re
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"

# Matches:  INSERT [OR IGNORE|OR REPLACE] INTO <table> ( <columns> ) VALUES ( <first tuple> )
_INSERT_VALUES = re.compile(
    r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+\w+\s*\(([^)]*)\)\s*VALUES\s*\(",
    re.IGNORECASE | re.DOTALL,
)


def _strip_sql_comments(sql: str) -> str:
    """Drop ``-- …`` line comments so a commented-out example never trips the guard."""
    return "\n".join(re.sub(r"--.*$", "", line) for line in sql.splitlines())


def _split_top_level(text: str) -> list[str]:
    """Split a comma list, ignoring commas inside single-quoted string literals."""
    parts: list[str] = []
    buf: list[str] = []
    in_str = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            # doubled '' is an escaped quote inside a string
            if in_str and i + 1 < len(text) and text[i + 1] == "'":
                buf.append("''")
                i += 2
                continue
            in_str = not in_str
            buf.append(ch)
        elif ch == "," and not in_str:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    if buf:
        parts.append("".join(buf).strip())
    return parts


def _first_value_tuple(sql: str, values_open_idx: int) -> str:
    """Return the contents of the first ``( … )`` tuple starting at ``values_open_idx``."""
    depth = 0
    in_str = False
    start = values_open_idx
    for i in range(values_open_idx, len(sql)):
        ch = sql[i]
        if ch == "'":
            in_str = not in_str
        elif not in_str:
            if ch == "(":
                depth += 1
                if depth == 1:
                    start = i + 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return sql[start:i]
    return ""


def _violations_in(sql_text: str) -> list[str]:
    sql = _strip_sql_comments(sql_text)
    found: list[str] = []
    for m in _INSERT_VALUES.finditer(sql):
        columns = [c.strip().strip('"').strip("`") for c in _split_top_level(m.group(1))]
        # The regex ends on the '(' that opens VALUES; parse that tuple.
        tuple_body = _first_value_tuple(sql, m.end() - 1)
        values = _split_top_level(tuple_body)
        if len(values) != len(columns):
            # Ragged parse (rare) — don't guess; the column-name check below still runs
            # position-wise up to the shorter length.
            pass
        for col, val in zip(columns, values, strict=False):
            if col.lower().endswith("_id") and re.fullmatch(r"\d+", val):
                found.append(f"column '{col}' set to literal id {val}")
    return found


def test_no_migration_hardcodes_an_autoincrement_id() -> None:
    migrations = sorted(MIGRATIONS_DIR.glob("*.sql"))
    # Fail loudly rather than pass vacuously if the path is wrong / dir is empty.
    assert migrations, f"no migrations found under {MIGRATIONS_DIR} — guard would be a no-op"

    offenders: dict[str, list[str]] = {}
    for path in migrations:
        violations = _violations_in(path.read_text(encoding="utf-8"))
        if violations:
            offenders[path.name] = violations

    assert not offenders, (
        "Migration(s) hard-code a per-database autoincrement id in a VALUES seed. "
        "Ids differ across komptine instances — reference a natural key "
        "(entity name, account code, VAT number) or INSERT…SELECT from existing rows "
        "instead. Offenders:\n"
        + "\n".join(f"  {name}: {', '.join(v)}" for name, v in offenders.items())
    )


# A row named by a literal id in a condition: ``entity_id = 7``, ``document_id = '<hash>'``,
# ``document_id IN ('<hash>', …)``. Such an UPDATE or DELETE fixes one database's rows and
# matches nothing, or an unrelated row, in every other one.
_LITERAL_ID_CONDITION = re.compile(
    r"\b(\w*_id)\s*(?:=|IN\s*\()\s*('[^']*'|\d+)",
    re.IGNORECASE,
)


def _literal_id_conditions_in(sql_text: str) -> list[str]:
    sql = _strip_sql_comments(sql_text)
    return [f"{m.group(1)} = {m.group(2)}" for m in _LITERAL_ID_CONDITION.finditer(sql)]


def test_no_migration_names_one_databases_rows() -> None:
    migrations = sorted(MIGRATIONS_DIR.glob("*.sql"))
    assert migrations, f"no migrations found under {MIGRATIONS_DIR} — guard would be a no-op"

    offenders = {
        path.name: found
        for path in migrations
        if (found := _literal_id_conditions_in(path.read_text(encoding="utf-8")))
    }
    assert not offenders, (
        "Migration(s) name rows of one database by a literal id. Ids and document hashes "
        "belong to one company's database: select the rows by what they are (a grid code, "
        "an account code, a document type) or leave the fix to that database. Offenders:\n"
        + "\n".join(f"  {name}: {', '.join(v)}" for name, v in offenders.items())
    )


def test_guard_catches_a_fix_of_one_databases_rows() -> None:
    bug = (
        "UPDATE document_vat_lines SET vat_grid_code = '87' "
        "WHERE document_id = '0123456789abcdef' AND vat_grid_code = '82';\n"
        "UPDATE documents SET is_void = 1 WHERE entity_id = 12;\n"
        "DELETE FROM allocations WHERE bank_transaction_id IN (3, 4);"
    )
    assert _literal_id_conditions_in(bug) == [
        "document_id = '0123456789abcdef'",
        "entity_id = 12",
        "bank_transaction_id = 3",
    ]
    by_kind = (
        "-- the comment may say entity_id = 7\n"
        "UPDATE document_vat_lines SET vat_grid_code = '87' WHERE vat_grid_code = '82' "
        "AND document_id IN (SELECT id FROM documents WHERE document_type = 'purchase_invoice');"
    )
    assert _literal_id_conditions_in(by_kind) == []


def test_guard_catches_a_literal_entity_id_seed() -> None:
    """The guard flags a seed by literal ``entity_id`` and lets the by-name form through."""
    bug = (
        "INSERT OR IGNORE INTO form_275f_beneficiaries (entity_id, jurisdiction_code) "
        "VALUES (17, 'VU'), (18, 'VU');"
    )
    assert _violations_in(bug), "guard failed to catch a hard-coded entity_id seed"

    fixed = (
        "INSERT OR IGNORE INTO form_275f_beneficiaries (entity_id, jurisdiction_code) "
        "SELECT e.id, 'VU' FROM entities e WHERE e.name IN ('Delta Services Ltd');"
    )
    assert not _violations_in(fixed), "guard false-positived on the by-name fix"
