"""Export and import entities with aliases, VAT numbers, IBANs, and counterparty rules."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from komptine.db import Connection
from komptine.entities import _normalize_iban

logger = logging.getLogger("komptine.entity_transfer")

EXPORT_VERSION = "1.0"


@dataclass
class EntityTransferResult:
    """Summary of an entity import operation."""

    entities_created: int = 0
    entities_matched: int = 0
    entities_remapped: int = 0
    aliases_added: int = 0
    aliases_skipped: int = 0
    vat_numbers_added: int = 0
    vat_numbers_skipped: int = 0
    ibans_added: int = 0
    ibans_skipped: int = 0
    rules_added: int = 0
    rules_skipped: int = 0
    warnings: list[str] = field(default_factory=list)
    id_map: dict[int, int] = field(default_factory=dict)


def export_entities(conn: Connection, *, entity_ids: list[int] | None = None) -> dict:
    """Export entities with all related data as a JSON-serializable dict."""
    if entity_ids:
        placeholders = ",".join("?" for _ in entity_ids)
        where = f"WHERE id IN ({placeholders})"
        entity_rows = conn.execute(
            f"SELECT id, name, entity_type, notes FROM entities {where} ORDER BY id",
            entity_ids,
        ).fetchall()
    else:
        entity_rows = conn.execute(
            "SELECT id, name, entity_type, notes FROM entities ORDER BY id"
        ).fetchall()

    eids = [r["id"] for r in entity_rows]
    if not eids:
        return _make_envelope(conn, [])

    placeholders = ",".join("?" for _ in eids)

    alias_rows = conn.execute(
        f"SELECT entity_id, alias, source FROM entity_aliases "
        f"WHERE entity_id IN ({placeholders}) ORDER BY entity_id, alias",
        eids,
    ).fetchall()
    aliases_by_eid: dict[int, list[dict]] = {}
    for r in alias_rows:
        aliases_by_eid.setdefault(r["entity_id"], []).append(
            {"alias": r["alias"], "source": r["source"]}
        )

    vat_rows = conn.execute(
        f"SELECT entity_id, vat_number, country_code FROM entity_vat_numbers "
        f"WHERE entity_id IN ({placeholders}) ORDER BY entity_id, vat_number",
        eids,
    ).fetchall()
    vats_by_eid: dict[int, list[dict]] = {}
    for r in vat_rows:
        vats_by_eid.setdefault(r["entity_id"], []).append(
            {"vat_number": r["vat_number"], "country_code": r["country_code"]}
        )

    iban_rows = conn.execute(
        f"SELECT entity_id, iban FROM entity_ibans "
        f"WHERE entity_id IN ({placeholders}) ORDER BY entity_id, iban",
        eids,
    ).fetchall()
    ibans_by_eid: dict[int, list[str]] = {}
    for r in iban_rows:
        ibans_by_eid.setdefault(r["entity_id"], []).append(r["iban"])

    rule_rows = conn.execute(
        f"SELECT entity_id, default_account_code, description, "
        f"account_code_incoming, account_code_outgoing "
        f"FROM counterparty_rules "
        f"WHERE entity_id IN ({placeholders}) ORDER BY entity_id",
        eids,
    ).fetchall()
    rules_by_eid: dict[int, list[dict]] = {}
    for r in rule_rows:
        rules_by_eid.setdefault(r["entity_id"], []).append(
            {
                "default_account_code": r["default_account_code"],
                "description": r["description"],
                "account_code_incoming": r["account_code_incoming"],
                "account_code_outgoing": r["account_code_outgoing"],
            }
        )

    entities = []
    for r in entity_rows:
        eid = r["id"]
        entities.append(
            {
                "id": eid,
                "name": r["name"],
                "entity_type": r["entity_type"],
                "notes": r["notes"],
                "aliases": aliases_by_eid.get(eid, []),
                "vat_numbers": vats_by_eid.get(eid, []),
                "ibans": ibans_by_eid.get(eid, []),
                "rules": rules_by_eid.get(eid, []),
            }
        )

    return _make_envelope(conn, entities)


def _make_envelope(conn: Connection, entities: list[dict]) -> dict:
    """Wrap entity list in the export envelope with metadata."""
    row = conn.execute("SELECT value FROM company_info WHERE key = 'name'").fetchone()
    company = row["value"] if row else None
    return {
        "komptine_entity_export": EXPORT_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "source_company": company,
        "entities": entities,
    }


@dataclass
class _TargetIndex:
    """Pre-loaded lookup tables from the target DB for fast resolution."""

    vat_to_entity: dict[str, int]
    iban_to_entity: dict[str, int]
    alias_to_entity: dict[str, int]  # lowercased alias -> entity_id
    entity_by_id: dict[int, str]  # id -> lowercased name
    used_ids: set[int]
    existing_aliases: set[str]  # lowercased
    existing_vats: set[str]
    existing_ibans: set[str]
    entities_with_rules: set[int]
    account_codes: set[str]


def _load_target_index(
    conn: Connection,
    progress: Callable[[int, int, str], None] | None = None,
) -> _TargetIndex:
    """Load all lookup data from the target DB in a few bulk queries."""

    def _step(n: int, label: str) -> None:
        if progress:
            progress(n, 6, label)

    _step(1, "vat_numbers")
    vat_to_entity = {}
    for r in conn.execute("SELECT vat_number, entity_id FROM entity_vat_numbers").fetchall():
        vat_to_entity[r["vat_number"]] = r["entity_id"]

    _step(2, "ibans")
    iban_to_entity = {}
    for r in conn.execute("SELECT iban, entity_id FROM entity_ibans").fetchall():
        iban_to_entity[r["iban"]] = r["entity_id"]

    _step(3, "aliases")
    alias_to_entity = {}
    existing_aliases: set[str] = set()
    for r in conn.execute("SELECT alias, entity_id FROM entity_aliases").fetchall():
        lower = r["alias"].lower()
        alias_to_entity[lower] = r["entity_id"]
        existing_aliases.add(lower)

    _step(4, "entities")
    entity_by_id = {}
    for r in conn.execute("SELECT id, name FROM entities").fetchall():
        entity_by_id[r["id"]] = r["name"].lower()

    _step(5, "rules")
    entities_with_rules: set[int] = set()
    for r in conn.execute("SELECT DISTINCT entity_id FROM counterparty_rules").fetchall():
        entities_with_rules.add(r["entity_id"])

    _step(6, "accounts")
    account_codes: set[str] = set()
    for r in conn.execute("SELECT code FROM accounts").fetchall():
        account_codes.add(r["code"])

    return _TargetIndex(
        vat_to_entity=vat_to_entity,
        iban_to_entity=iban_to_entity,
        alias_to_entity=alias_to_entity,
        entity_by_id=entity_by_id,
        used_ids=set(entity_by_id.keys()),
        existing_aliases=existing_aliases,
        existing_vats=set(vat_to_entity.keys()),
        existing_ibans=set(iban_to_entity.keys()),
        entities_with_rules=entities_with_rules,
        account_codes=account_codes,
    )


def import_entities(
    conn: Connection,
    data: dict,
    *,
    dry_run: bool = False,
    progress: Callable[[int, int, str], None] | None = None,
) -> EntityTransferResult:
    """Import entities from an export dict.

    Pre-loads all target lookup data to minimise DB round trips,
    then resolves and inserts in a single pass.

    dry_run: resolve and report what would happen without writing.
    progress(current, total, label) is called during index load and
    after each entity.
    """
    version = data.get("komptine_entity_export")
    if version != EXPORT_VERSION:
        msg = f"Unsupported export version: {version!r} (expected {EXPORT_VERSION!r})"
        raise ValueError(msg)

    idx = _load_target_index(conn, progress=progress)
    result = EntityTransferResult()

    entities_list = data.get("entities", [])
    total = len(entities_list)

    for i, exported in enumerate(entities_list, 1):
        src_id = exported["id"]
        name = exported["name"]
        entity_type = exported.get("entity_type", "supplier")
        notes = exported.get("notes")

        matched_id, reason = _resolve_entity(idx, exported)

        if matched_id is not None:
            target_id = matched_id
            result.entities_matched += 1
            result.id_map[src_id] = target_id
        else:
            if dry_run:
                target_id = src_id if src_id not in idx.used_ids else -1
                if target_id != src_id:
                    result.entities_remapped += 1
                    result.warnings.append(
                        f"Entity '{name}' (source id={src_id}) would be remapped"
                    )
                else:
                    result.entities_created += 1
            else:
                target_id = _insert_entity_with_preferred_id(
                    conn, idx, src_id, name, entity_type, notes
                )
                if target_id != src_id:
                    result.entities_remapped += 1
                    result.warnings.append(
                        f"Entity '{name}' (source id={src_id}) remapped to id={target_id}"
                    )
                else:
                    result.entities_created += 1
            result.id_map[src_id] = target_id

        _import_children(conn, idx, target_id, exported, result, dry_run=dry_run)

        if progress:
            progress(i, total, name)

    if not dry_run:
        if progress:
            progress(total, total, "committing...")
        conn.commit()
    return result


def _resolve_entity(idx: _TargetIndex, exported: dict) -> tuple[int | None, str]:
    """Check if the exported entity already exists using pre-loaded index."""
    for vn in exported.get("vat_numbers", []):
        eid = idx.vat_to_entity.get(vn["vat_number"])
        if eid is not None:
            return eid, "vat_number"

    for iban in exported.get("ibans", []):
        normalized = _normalize_iban(iban)
        eid = idx.iban_to_entity.get(normalized)
        if eid is not None:
            return eid, "iban"

    for alias_rec in exported.get("aliases", []):
        eid = idx.alias_to_entity.get(alias_rec["alias"].lower())
        if eid is not None:
            return eid, "alias"

    src_id = exported["id"]
    name = exported["name"]
    existing_name = idx.entity_by_id.get(src_id)
    if existing_name is not None and existing_name == name.lower():
        return src_id, "id_and_name"

    return None, "new"


def _insert_entity_with_preferred_id(
    conn: Connection,
    idx: _TargetIndex,
    preferred_id: int,
    name: str,
    entity_type: str,
    notes: str | None,
) -> int:
    """Insert an entity, using preferred_id if available."""
    if preferred_id not in idx.used_ids:
        conn.execute(
            "INSERT INTO entities (id, name, entity_type, notes) VALUES (?, ?, ?, ?)",
            (preferred_id, name, entity_type, notes),
        )
        idx.used_ids.add(preferred_id)
        idx.entity_by_id[preferred_id] = name.lower()
        return preferred_id

    cur = conn.execute(
        "INSERT INTO entities (name, entity_type, notes) VALUES (?, ?, ?)",
        (name, entity_type, notes),
    )
    new_id = cur.lastrowid
    idx.used_ids.add(new_id)
    idx.entity_by_id[new_id] = name.lower()
    return new_id


def _import_children(
    conn: Connection,
    idx: _TargetIndex,
    entity_id: int,
    exported: dict,
    result: EntityTransferResult,
    *,
    dry_run: bool = False,
) -> None:
    """Import aliases, VAT numbers, IBANs, and rules for one entity."""
    for rec in exported.get("aliases", []):
        alias = rec["alias"]
        lower = alias.lower()
        if lower in idx.existing_aliases:
            result.aliases_skipped += 1
            continue
        if not dry_run:
            conn.execute(
                "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (?, ?, ?)",
                (entity_id, alias, rec.get("source", "manual")),
            )
        idx.existing_aliases.add(lower)
        idx.alias_to_entity[lower] = entity_id
        result.aliases_added += 1

    for rec in exported.get("vat_numbers", []):
        vat = rec["vat_number"]
        if vat in idx.existing_vats:
            result.vat_numbers_skipped += 1
            continue
        if not dry_run:
            conn.execute(
                "INSERT INTO entity_vat_numbers "
                "(entity_id, vat_number, country_code) VALUES (?, ?, ?)",
                (entity_id, vat, rec.get("country_code")),
            )
        idx.existing_vats.add(vat)
        idx.vat_to_entity[vat] = entity_id
        result.vat_numbers_added += 1

    for raw_iban in exported.get("ibans", []):
        normalized = _normalize_iban(raw_iban)
        if normalized in idx.existing_ibans:
            result.ibans_skipped += 1
            continue
        if not dry_run:
            conn.execute(
                "INSERT INTO entity_ibans (entity_id, iban) VALUES (?, ?)",
                (entity_id, normalized),
            )
        idx.existing_ibans.add(normalized)
        idx.iban_to_entity[normalized] = entity_id
        result.ibans_added += 1

    rules = exported.get("rules", [])
    if entity_id in idx.entities_with_rules:
        result.rules_skipped += len(rules)
        return

    for rec in rules:
        account = rec["default_account_code"]
        if account not in idx.account_codes:
            result.warnings.append(
                f"Skipped rule for entity {entity_id}: account {account} not found"
            )
            result.rules_skipped += 1
            continue

        skip = False
        for extra_col in ("account_code_incoming", "account_code_outgoing"):
            extra = rec.get(extra_col)
            if extra and extra not in idx.account_codes:
                result.warnings.append(
                    f"Skipped rule for entity {entity_id}: account {extra} not found"
                )
                result.rules_skipped += 1
                skip = True
                break
        if skip:
            continue

        if not dry_run:
            conn.execute(
                "INSERT INTO counterparty_rules "
                "(entity_id, default_account_code, description, "
                "account_code_incoming, account_code_outgoing) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    entity_id,
                    account,
                    rec.get("description"),
                    rec.get("account_code_incoming"),
                    rec.get("account_code_outgoing"),
                ),
            )
        idx.entities_with_rules.add(entity_id)
        result.rules_added += 1
