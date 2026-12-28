"""Entity management: canonical customers/suppliers with name aliases."""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field, replace

from komptine.db import Connection, IntegrityError
from komptine.exceptions import ValidationError
from komptine.exercise import load_closing
from komptine.locked_years import holds
from komptine.utils import looks_like_account_number

logger = logging.getLogger("komptine.entities")

_LEGAL_SUFFIXES = re.compile(
    r"\s*\b(nv|sa|bv|bvba|sprl|srl|cvba|scrl|cv|sc|gmbh|ltd|llc|inc|vof|snc|lv|fv|"
    r"n\.v\.|s\.a\.|b\.v\.|b\.v\.b\.a\.|s\.p\.r\.l\.|s\.r\.l\.|sa/nv|nv/sa)\s*$",
    re.IGNORECASE,
)

#: The place names :func:`_normalize` strips from the end of every company's counterparty
#: names: Belgium's large towns, the municipalities of 100,000 inhabitants or more on
#: 1 January 2026, by their official names (both for Brussels), as the SPF Intérieur's
#: Registre national counts them in « Chiffres de la population par province et par
#: commune, à la date du 1er janvier 2026 »:
#: https://www.ibz.rrn.fgov.be/sites/default/files/documents/fr/population/statistiques/population-bevolking-20260101.pdf
#: A company adds the places its own statements print with the setting ``place_names``.
DEFAULT_PLACE_NAMES: tuple[str, ...] = (
    "Antwerpen",
    "Gent",
    "Charleroi",
    "Liège",
    "Bruxelles",
    "Brussel",
    "Anderlecht",
    "Schaerbeek",
    "Schaarbeek",
    "Brugge",
    "Namur",
    "Leuven",
)


def name_noise(places: tuple[str, ...]) -> re.Pattern[str]:
    """What :func:`_normalize` strips from the end of a name: a country, a language code
    or one of *places*.

    Each place is literal, in any case, and in its unaccented spelling too: a statement
    prints ``LIEGE`` as often as ``Liège``.
    """
    spellings: set[str] = set()
    for place in places:
        spellings.add(place.lower())
        bare = "".join(
            ch for ch in unicodedata.normalize("NFKD", place) if not unicodedata.combining(ch)
        )
        spellings.add(bare.lower())
    alternatives = "|".join(re.escape(s) for s in sorted(spellings))
    return re.compile(rf"\s+(belgi[eë]|belgium|{alternatives}|nl|fr)\s*$", re.IGNORECASE)


def parse_place_names(text: str) -> tuple[str, ...]:
    """The place names of the setting ``place_names``: comma-separated, kept in lower case."""
    names = sorted({" ".join(part.lower().split()) for part in text.split(",") if part.strip()})
    if not names:
        raise ValidationError("place_names: give at least one place name")
    short = [name for name in names if len(name) < 2]
    if short:
        raise ValidationError(f"place_names {short[0]!r}: at least 2 characters")
    return tuple(names)


def company_name_noise(conn: Connection) -> re.Pattern[str]:
    """:func:`name_noise` of komptine's places and the company's own (``place_names``)."""
    row = conn.execute("SELECT value FROM company_info WHERE key = 'place_names'").fetchone()
    own = parse_place_names(row["value"]) if row is not None else ()
    return name_noise((*DEFAULT_PLACE_NAMES, *own))


_STORE_SUFFIX = re.compile(r"-store\b", re.IGNORECASE)
_LEADING_DIGITS = re.compile(r"^\d+\s+")
_STANDALONE_DIGITS = re.compile(r"\s+\d+(?:\s|$)")
_PAYMENT_PREFIX = re.compile(r"^(CCV\*|SumUp\s+\*|SP \* |UBR\*\s*)", re.IGNORECASE)
_E_COMMERCE_SUFFIX = re.compile(r"\s+E-CO(?:MMERCE)?$", re.IGNORECASE)


@dataclass(frozen=True)
class Entity:
    id: int
    name: str
    entity_type: str
    notes: str | None
    category: str | None = None
    is_intermediary: bool = False


@dataclass(frozen=True)
class EntityVatNumber:
    id: int
    entity_id: int
    vat_number: str
    country_code: str | None


@dataclass(frozen=True)
class EntityAlias:
    id: int
    entity_id: int
    alias: str
    source: str


@dataclass(frozen=True)
class EntityIban:
    id: int
    entity_id: int
    iban: str


def _normalize_iban(raw: str) -> str:
    """Strip spaces, dashes, dots from an IBAN for comparison."""
    return re.sub(r"[\s.\-]", "", raw).upper()


_CARD_IBAN_RE = re.compile(r"^EUR\d", re.IGNORECASE)


def card_payment_ibans(conn: Connection) -> frozenset[str]:
    """The company's card-payment processors' IBANs (``company_info.card_payment_ibans``).

    A processor pays out for many merchants from one account, so its IBAN names no
    single entity and is never learnt as one's. Each company records its own with
    ``komptine company set --card-payment-ibans``; with none recorded, none is set apart.
    """
    row = conn.execute("SELECT value FROM company_info WHERE key = 'card_payment_ibans'").fetchone()
    if row is None:
        return frozenset()
    return frozenset(_normalize_iban(v) for v in row["value"].split(",") if v.strip())


def _is_card_iban(iban: str, card_ibans: frozenset[str]) -> bool:
    """True for a card-payment aggregator code (``EUR…``) or a processor's IBAN."""
    normalized = _normalize_iban(iban)
    return bool(_CARD_IBAN_RE.match(normalized)) or normalized in card_ibans


@dataclass
class AggregateResult:
    entities_created: int = 0
    aliases_created: int = 0
    bank_txns_linked: int = 0
    documents_linked: int = 0
    skipped: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


def create_entity(
    conn: Connection,
    name: str,
    entity_type: str = "supplier",
    vat_number: str | None = None,
    notes: str | None = None,
    category: str | None = None,
) -> Entity:
    """Create entity; normalizes vat_number into entity_vat_numbers."""
    if entity_type not in ("customer", "supplier", "both", "other"):
        raise ValidationError(f"Invalid entity_type: {entity_type}")
    cursor = conn.execute(
        "INSERT INTO entities (name, entity_type, notes, category) VALUES (?, ?, ?, ?)",
        (name, entity_type, notes, category),
    )
    entity_id = cursor.lastrowid
    if vat_number:
        from komptine.utils import VatNumber

        vn = VatNumber.parse(vat_number)
        if vn is not None:
            import contextlib

            with contextlib.suppress(ValidationError):
                add_vat_number(conn, entity_id, vat_number, country_code=vn.country)
    conn.commit()
    return Entity(id=entity_id, name=name, entity_type=entity_type, notes=notes, category=category)


@dataclass(frozen=True)
class NewParty:
    """What :func:`create_party` recorded: the entity and every value given with it."""

    entity: Entity
    vat_number: EntityVatNumber | None
    ibans: list[EntityIban]
    aliases: list[EntityAlias]


def _party_refusals(
    conn: Connection,
    name: str,
    entity_type: str,
    *,
    vat_number: str | None,
    ibans: list[str],
    aliases: list[str],
) -> list[str]:
    """Why :func:`create_party` cannot record these values, one reason each (none: it can)."""
    from komptine.utils import VatNumber

    refusals: list[str] = []
    if entity_type not in ("customer", "supplier", "both", "other"):
        refusals.append(f"invalid entity type {entity_type!r}")
    if not name.strip():
        refusals.append("a party needs a name")
    else:
        same_name = conn.execute(
            "SELECT id FROM entities WHERE LOWER(TRIM(name)) = LOWER(?) ORDER BY id LIMIT 1",
            (name.strip(),),
        ).fetchone()
        if same_name is not None:
            held = same_name["id"]
            refusals.append(
                f"an entity named {name.strip()!r} already exists (#{held}): add to it with"
                f" `entity add-iban {held} …` or `entity add-alias {held} …`, or give the new"
                " party another name"
            )
    if vat_number is not None:
        if VatNumber.parse(vat_number) is None:
            refusals.append("the VAT number is empty")
        elif is_own_company_vat(conn, vat_number):
            refusals.append(f"VAT number {vat_number} is the company's own")
        else:
            holder = find_entity_by_vat(conn, vat_number)
            if holder is not None:
                refusals.append(
                    f"VAT number {vat_number} already belongs to #{holder.id} {holder.name}:"
                    f" add the IBAN or alias to it (`entity add-iban {holder.id} …`,"
                    f" `entity add-alias {holder.id} …`)"
                )
    seen_ibans: set[str] = set()
    for raw in ibans:
        iban = _normalize_iban(raw)
        if not iban:
            refusals.append("an IBAN is empty")
        elif iban in seen_ibans:
            refusals.append(f"IBAN {iban} is given twice")
        else:
            seen_ibans.add(iban)
            holder = find_entity_by_iban(conn, iban)
            if holder is not None:
                refusals.append(f"IBAN {iban} already belongs to #{holder.id} {holder.name}")
    seen_aliases: set[str] = set()
    for alias in aliases:
        if not alias.strip():
            refusals.append("an alias is empty (it would match every bank line)")
        elif alias.lower() in seen_aliases:
            refusals.append(f"alias {alias!r} is given twice (aliases ignore case)")
        else:
            seen_aliases.add(alias.lower())
            holder = conn.execute(
                "SELECT e.id, e.name FROM entity_aliases ea JOIN entities e ON e.id = ea.entity_id"
                " WHERE ea.alias = ? COLLATE NOCASE LIMIT 1",
                (alias,),
            ).fetchone()
            if holder is not None:
                refusals.append(
                    f"alias {alias!r} already belongs to #{holder['id']} {holder['name']}"
                )
    return refusals


def create_party(
    conn: Connection,
    name: str,
    entity_type: str,
    *,
    vat_number: str | None,
    ibans: list[str],
    aliases: list[str],
    notes: str | None,
) -> NewParty:
    """Create a counterparty with its VAT number, IBANs and aliases: all of them, or nothing.

    ``komptine entity add``. Every value is checked before anything is written, and a value
    that cannot be recorded is refused with its reason, never dropped (:func:`create_entity`
    drops a VAT number it cannot add): a party created without the VAT number or the IBAN
    asked for is a second copy of the one that holds it, and the matcher then refuses every
    payment of one copy against an invoice of the other. A name an entity already has is
    refused too: a command run again would make the second copy. The rows are written
    together and committed once; a refusal (a :class:`ValidationError` naming every reason)
    writes nothing.
    """
    from komptine.utils import VatNumber

    refusals = _party_refusals(
        conn, name, entity_type, vat_number=vat_number, ibans=ibans, aliases=aliases
    )
    if refusals:
        raise ValidationError("nothing created: " + "; ".join(refusals))
    try:
        cursor = conn.execute(
            "INSERT INTO entities (name, entity_type, notes, category) VALUES (?, ?, ?, NULL)",
            (name.strip(), entity_type, notes),
        )
        entity = Entity(
            id=cursor.lastrowid, name=name.strip(), entity_type=entity_type, notes=notes
        )
        number = None
        if vat_number is not None:
            country = VatNumber.parse(vat_number).country
            number = insert_vat_number(conn, entity.id, vat_number, country_code=country)
        recorded_ibans = []
        for raw in ibans:
            iban = _normalize_iban(raw)
            row = conn.execute(
                "INSERT INTO entity_ibans (entity_id, iban) VALUES (?, ?)", (entity.id, iban)
            )
            recorded_ibans.append(EntityIban(id=row.lastrowid, entity_id=entity.id, iban=iban))
        recorded_aliases = []
        for alias in aliases:
            row = conn.execute(
                "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (?, ?, 'manual')",
                (entity.id, alias),
            )
            recorded_aliases.append(
                EntityAlias(id=row.lastrowid, entity_id=entity.id, alias=alias, source="manual")
            )
    except IntegrityError as exc:  # another command wrote the same value since the checks
        raise ValidationError(
            f"another command recorded one of these values meanwhile ({exc}): nothing is"
            " committed; look at `entity list` before running it again"
        ) from exc
    conn.commit()
    return NewParty(entity, number, recorded_ibans, recorded_aliases)


def own_entity_id(conn: Connection) -> int | None:
    """The company's own entity, or None when none is recorded or the pointer dangles."""
    row = conn.execute("SELECT value FROM company_info WHERE key = 'own_entity_id'").fetchone()
    if row is None:
        return None
    entity_id = int(row["value"])
    existing = conn.execute("SELECT id FROM entities WHERE id = ?", (entity_id,)).fetchone()
    return entity_id if existing else None


def _insert_own_entity(conn: Connection, company_name: str) -> int:
    cursor = conn.execute(
        "INSERT INTO entities (name, entity_type, notes, category) VALUES (?, 'other', NULL, NULL)",
        (company_name,),
    )
    entity_id = cursor.lastrowid
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('own_entity_id', ?)",
        (str(entity_id),),
    )
    return entity_id


def ensure_own_entity(conn: Connection, company_name: str) -> int:
    """Create the company's own entity if it doesn't exist yet, and commit.

    Returns the own entity_id (existing or newly created).
    """
    existing = own_entity_id(conn)
    if existing is not None:
        return existing
    entity_id = _insert_own_entity(conn, company_name)
    conn.commit()
    logger.info("Created own entity '%s' (id=%d)", company_name, entity_id)
    return entity_id


def create_own_entity(conn: Connection, company_name: str, *, username: str) -> int:
    """Create the company's own entity and point ``company_info`` at it; audited.

    For a writer that validates everything first and commits once
    (:func:`komptine.company.set_company`): nothing is committed here.
    """
    from komptine.audit import log_audit

    who = username.strip()
    if not who:
        raise ValidationError("creating the company's own entity needs a username (audited)")
    pointer = conn.execute("SELECT value FROM company_info WHERE key = 'own_entity_id'").fetchone()
    entity_id = _insert_own_entity(conn, company_name)
    log_audit(
        conn,
        who,
        "create",
        "entity",
        entity_id,
        {"name": {"old": None, "new": company_name}, "entity_type": {"old": None, "new": "other"}},
    )
    log_audit(
        conn,
        who,
        "update" if pointer is not None else "create",
        "company_info",
        "own_entity_id",
        {"value": {"old": pointer["value"] if pointer else None, "new": str(entity_id)}},
    )
    return entity_id


def get_entity(conn: Connection, entity_id: int) -> Entity | None:
    row = conn.execute(
        "SELECT id, name, entity_type, notes, category, is_intermediary FROM entities WHERE id = ?",
        (entity_id,),
    ).fetchone()
    if row is None:
        return None
    return Entity(
        id=row["id"],
        name=row["name"],
        entity_type=row["entity_type"],
        notes=row["notes"],
        category=row["category"],
        is_intermediary=bool(row["is_intermediary"]),
    )


def list_entities(conn: Connection) -> list[Entity]:
    rows = conn.execute(
        "SELECT id, name, entity_type, notes, category, is_intermediary FROM entities ORDER BY name"
    ).fetchall()
    return [
        Entity(
            id=r["id"],
            name=r["name"],
            entity_type=r["entity_type"],
            notes=r["notes"],
            category=r["category"],
            is_intermediary=bool(r["is_intermediary"]),
        )
        for r in rows
    ]


def update_entity(
    conn: Connection,
    entity_id: int,
    **kwargs: str | None,
) -> Entity:
    """Update entity fields. Only keys present in *kwargs* are touched.

    A value of ``None`` sets the column to NULL.
    """
    allowed = {"name", "entity_type", "notes", "category", "is_intermediary"}
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if not updates:
        raise ValidationError("No valid fields to update")
    entity = get_entity(conn, entity_id)
    if entity is None:
        raise ValidationError(f"Entity not found: {entity_id}")
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(
        f"UPDATE entities SET {set_clause} WHERE id = ?",  # noqa: S608
        (*updates.values(), entity_id),
    )
    conn.commit()
    return get_entity(conn, entity_id)


def _payroll_party_among(conn: Connection, entity_ids) -> frozenset[int] | None:
    """Every locked year when the payroll party is among ``entity_ids``, else none.

    The figures read a bank line's party in one place: the payments of the payroll
    party keep their documents' VAT out of the direct expansion and of the return
    (``journal._payroll_entity_id``). Moving lines to or from that party changes
    every year they pay in.
    """
    from komptine.journal import _payroll_entity_id

    payroll = _payroll_entity_id(conn)
    if payroll is not None and payroll in {int(e) for e in entity_ids if e is not None}:
        return None
    return frozenset()


@holds(
    "Deleting this party",
    years=lambda conn, entity_id, *a, **k: _payroll_party_among(conn, [entity_id]),
)
def delete_entity(conn: Connection, entity_id: int) -> None:
    row = conn.execute("SELECT id FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if row is None:
        raise ValidationError(f"Entity not found: {entity_id}")
    conn.execute("UPDATE bank_transactions SET entity_id = NULL WHERE entity_id = ?", (entity_id,))
    conn.execute("UPDATE documents SET entity_id = NULL WHERE entity_id = ?", (entity_id,))
    conn.execute("DELETE FROM counterparty_rules WHERE entity_id = ?", (entity_id,))
    conn.execute("DELETE FROM entity_aliases WHERE entity_id = ?", (entity_id,))
    conn.execute("DELETE FROM entity_vat_numbers WHERE entity_id = ?", (entity_id,))
    conn.execute("DELETE FROM entity_ibans WHERE entity_id = ?", (entity_id,))
    conn.execute("DELETE FROM entities WHERE id = ?", (entity_id,))
    conn.commit()


@dataclass
class BulkDeleteResult:
    deleted: int = 0
    not_found: list[int] = field(default_factory=list)
    bank_txns_unlinked: int = 0
    documents_unlinked: int = 0
    rules_removed: int = 0
    aliases_removed: int = 0
    vat_numbers_removed: int = 0
    ibans_removed: int = 0


@holds(
    "Deleting these parties",
    years=lambda conn, entity_ids, *a, **k: _payroll_party_among(conn, entity_ids),
)
def bulk_delete_entities(conn: Connection, entity_ids: list[int]) -> BulkDeleteResult:
    """Delete multiple entities and all their dependent data in a single transaction."""
    if not entity_ids:
        return BulkDeleteResult()

    result = BulkDeleteResult()

    existing = {
        r["id"]
        for r in conn.execute(
            f"SELECT id FROM entities WHERE id IN ({','.join('?' * len(entity_ids))})",
            entity_ids,
        ).fetchall()
    }
    result.not_found = sorted(set(entity_ids) - existing)
    ids = sorted(existing)
    if not ids:
        return result

    placeholders = ",".join("?" * len(ids))
    result.bank_txns_unlinked = conn.execute(
        f"UPDATE bank_transactions SET entity_id = NULL WHERE entity_id IN ({placeholders})",
        ids,
    ).rowcount
    result.documents_unlinked = conn.execute(
        f"UPDATE documents SET entity_id = NULL WHERE entity_id IN ({placeholders})",
        ids,
    ).rowcount
    result.rules_removed = conn.execute(
        f"DELETE FROM counterparty_rules WHERE entity_id IN ({placeholders})",
        ids,
    ).rowcount
    result.aliases_removed = conn.execute(
        f"DELETE FROM entity_aliases WHERE entity_id IN ({placeholders})",
        ids,
    ).rowcount
    result.vat_numbers_removed = conn.execute(
        f"DELETE FROM entity_vat_numbers WHERE entity_id IN ({placeholders})",
        ids,
    ).rowcount
    result.ibans_removed = conn.execute(
        f"DELETE FROM entity_ibans WHERE entity_id IN ({placeholders})",
        ids,
    ).rowcount
    result.deleted = conn.execute(
        f"DELETE FROM entities WHERE id IN ({placeholders})",
        ids,
    ).rowcount
    conn.commit()
    logger.info("bulk_delete_entities: deleted %d entities", result.deleted)
    return result


# ---------------------------------------------------------------------------
# Aliases
# ---------------------------------------------------------------------------


def add_alias(
    conn: Connection,
    entity_id: int,
    alias: str,
    source: str = "manual",
) -> EntityAlias:
    if source not in ("bank", "document", "manual"):
        raise ValidationError(f"Invalid alias source: {source}")
    entity = get_entity(conn, entity_id)
    if entity is None:
        raise ValidationError(f"Entity not found: {entity_id}")
    # Pre-check the GLOBAL unique alias (COLLATE NOCASE) before inserting. Under
    # libsql/Turso a UNIQUE violation surfaces as a stream/protocol error that the
    # sqlite-typed IntegrityError catch below does NOT match, which corrupts the
    # connection and triggers a reconnect storm. Pre-checking avoids the failing
    # INSERT entirely (the try/except stays as a race backstop).
    if conn.execute(
        "SELECT 1 FROM entity_aliases WHERE alias = ? COLLATE NOCASE LIMIT 1", (alias,)
    ).fetchone():
        raise ValidationError(f"Alias already exists: {alias}")
    try:
        cursor = conn.execute(
            "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (?, ?, ?)",
            (entity_id, alias, source),
        )
        conn.commit()
    except IntegrityError as e:
        raise ValidationError(f"Alias already exists: {alias}") from e
    return EntityAlias(id=cursor.lastrowid, entity_id=entity_id, alias=alias, source=source)


def list_aliases(conn: Connection, entity_id: int) -> list[EntityAlias]:
    rows = conn.execute(
        "SELECT id, entity_id, alias, source FROM entity_aliases "
        "WHERE entity_id = ? ORDER BY alias",
        (entity_id,),
    ).fetchall()
    return [
        EntityAlias(id=r["id"], entity_id=r["entity_id"], alias=r["alias"], source=r["source"])
        for r in rows
    ]


def remove_alias(conn: Connection, alias_id: int) -> None:
    row = conn.execute("SELECT id FROM entity_aliases WHERE id = ?", (alias_id,)).fetchone()
    if row is None:
        raise ValidationError(f"Alias not found: {alias_id}")
    conn.execute("DELETE FROM entity_aliases WHERE id = ?", (alias_id,))
    conn.commit()


def _years_reading_a_counterparty(
    conn: Connection, doc_ids: list[str] | None = None, *, unlinked: bool = True
) -> frozenset[int]:
    """The years that read which counterparty a document has, for ``locked_years``.

    On the invoice basis an invoice not booked yet is deducted by its counterparty's
    rule (``vat_filing``), so a counterparty found later moves the quarter of the
    document's date. No other figure reads a document's counterparty. ``doc_ids``
    narrows it to those documents, ``unlinked`` to the ones that have none yet:
    what a writer that only fills a missing counterparty can reach.
    """
    from komptine.vat_filing import years_reading

    sql = "SELECT DISTINCT substr(document_date, 1, 7) AS month FROM documents WHERE is_void = 0"
    params: tuple = ()
    if unlinked:
        sql += " AND entity_id IS NULL"
    if doc_ids is not None:
        sql += " AND id IN (SELECT value FROM json_each(?))"
        params = (json.dumps(sorted(set(doc_ids))),)
    months = conn.execute(sql, params).fetchall()
    return years_reading(conn, [r["month"] for r in months if r["month"]])


def _years_reading_unlinked_documents(conn: Connection, *args, **kwargs) -> frozenset[int]:
    return _years_reading_a_counterparty(conn)


def _years_reading_this_document(conn: Connection, doc_id: str) -> frozenset[int]:
    return _years_reading_a_counterparty(conn, [doc_id], unlinked=False)


def _years_reading_these_documents(conn: Connection, doc_ids: list[str]) -> frozenset[int]:
    return _years_reading_a_counterparty(conn, doc_ids)


@holds("Giving these records their counterparty", years=_years_reading_unlinked_documents)
def map_name(
    conn: Connection,
    entity_id: int,
    name: str,
    source: str = "manual",
) -> dict:
    """Add *name* as an alias for *entity_id* and backfill entity_id on bank
    transactions / documents whose counterparty/supplier matches *name* exactly
    (case-insensitive) and currently have no entity assigned.

    Returns counts of updated bank transactions and documents.
    """
    alias = add_alias(conn, entity_id, name, source)

    bank_updated = conn.execute(
        "UPDATE bank_transactions SET entity_id = ? "
        "WHERE entity_id IS NULL "
        "AND counterparty_name IS NOT NULL "
        "AND LOWER(counterparty_name) = LOWER(?)",
        (entity_id, name),
    ).rowcount

    doc_updated = conn.execute(
        "UPDATE documents SET entity_id = ? "
        "WHERE entity_id IS NULL "
        "AND supplier_or_customer IS NOT NULL "
        "AND LOWER(supplier_or_customer) = LOWER(?)",
        (entity_id, name),
    ).rowcount

    conn.commit()

    return {
        "alias": _alias_to_dict(alias),
        "bank_transactions_updated": bank_updated,
        "documents_updated": doc_updated,
    }


def _alias_to_dict(alias: EntityAlias) -> dict:
    return {
        "id": alias.id,
        "entity_id": alias.entity_id,
        "alias": alias.alias,
        "source": alias.source,
    }


# ---------------------------------------------------------------------------
# VAT numbers
# ---------------------------------------------------------------------------


def add_vat_number(
    conn: Connection,
    entity_id: int,
    vat_number: str,
    country_code: str | None = None,
) -> EntityVatNumber:
    """Add a VAT number to an entity, and commit. Normalizes and rejects duplicates."""
    number = insert_vat_number(conn, entity_id, vat_number, country_code)
    conn.commit()
    return number


def insert_vat_number(
    conn: Connection,
    entity_id: int,
    vat_number: str,
    country_code: str | None = None,
) -> EntityVatNumber:
    """:func:`add_vat_number`'s checks and row, without committing.

    For a writer that validates everything first and commits once
    (:func:`komptine.company.set_company`); the caller audits and commits.
    """
    from komptine.utils import VatNumber

    entity = get_entity(conn, entity_id)
    if entity is None:
        raise ValidationError(f"Entity not found: {entity_id}")

    needle = VatNumber.parse(vat_number)
    if needle is None:
        raise ValidationError(f"Invalid VAT number: {vat_number}")

    canonical = needle.canonical
    resolved_country = country_code or needle.country

    if is_own_company_vat(conn, vat_number):
        own_row = conn.execute(
            "SELECT value FROM company_info WHERE KEY = 'own_entity_id'"
        ).fetchone()
        own_id = int(own_row["value"]) if own_row else None
        if entity_id != own_id:
            raise ValidationError(
                f"VAT number {vat_number} belongs to the own company "
                f"and cannot be assigned to another entity"
            )

    existing = find_entity_by_vat(conn, vat_number)
    if existing is not None:
        raise ValidationError(f"VAT number already exists: {vat_number}")

    try:
        cursor = conn.execute(
            "INSERT INTO entity_vat_numbers (entity_id, vat_number, country_code) VALUES (?, ?, ?)",
            (entity_id, canonical, resolved_country),
        )
    except IntegrityError as e:
        raise ValidationError(f"VAT number already exists: {vat_number}") from e
    return EntityVatNumber(
        id=cursor.lastrowid,
        entity_id=entity_id,
        vat_number=canonical,
        country_code=resolved_country,
    )


def list_vat_numbers(conn: Connection, entity_id: int) -> list[EntityVatNumber]:
    rows = conn.execute(
        "SELECT id, entity_id, vat_number, country_code FROM entity_vat_numbers "
        "WHERE entity_id = ? ORDER BY vat_number",
        (entity_id,),
    ).fetchall()
    return [
        EntityVatNumber(
            id=r["id"],
            entity_id=r["entity_id"],
            vat_number=r["vat_number"],
            country_code=r["country_code"],
        )
        for r in rows
    ]


def learn_vat_number_country(conn: Connection, raw: str | None) -> None:
    """Record the state that issued a VAT number, from the prefix a document gave it.

    Imports store the number without its prefix (``VatNumber.canonical``), so its state
    survives only in ``entity_vat_numbers.country_code``: the listings read it there, never
    from a document's address. A recorded country is never overwritten here
    (:func:`set_vat_number_country` corrects one). The caller commits.
    """
    from komptine.utils import VatNumber

    number = VatNumber.parse(raw)
    if number is None or number.country is None:
        return
    conn.execute(
        "UPDATE entity_vat_numbers SET country_code = ?"
        " WHERE vat_number = ? AND TRIM(COALESCE(country_code, '')) = ''",
        (number.country, number.canonical),
    )


def set_vat_number_country(
    conn: Connection, vat_number: str, country_code: str, *, username: str, reason: str
) -> EntityVatNumber:
    """Set the state that issued a recorded VAT number; audited. The caller commits.

    For a number a document gave without its prefix: the intra-Community listing blocks on
    it until its state is known.
    """
    from komptine.audit import log_audit
    from komptine.utils import VatNumber

    who = str(username).strip()
    why = str(reason).strip()
    if not who:
        raise ValidationError("setting a VAT number's country needs a username (audited)")
    if not why:
        raise ValidationError("setting a VAT number's country needs a reason")
    country = str(country_code).strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", country):
        raise ValidationError(f"{country_code!r} is not a two-letter country prefix")
    number = VatNumber.parse(vat_number)
    if number is None:
        raise ValidationError(f"Invalid VAT number: {vat_number}")
    if number.country is not None and number.country != country:
        raise ValidationError(f"{vat_number} carries the prefix {number.country}, not {country}")
    row = conn.execute(
        "SELECT id, entity_id, vat_number, country_code FROM entity_vat_numbers"
        " WHERE vat_number = ?",
        (number.canonical,),
    ).fetchone()
    if row is None:
        raise ValidationError(f"VAT number {vat_number} is not recorded on any party")
    conn.execute(
        "UPDATE entity_vat_numbers SET country_code = ? WHERE id = ?", (country, row["id"])
    )
    log_audit(
        conn,
        who,
        "update",
        "entity_vat_number",
        str(row["id"]),
        {"country_code": {"old": row["country_code"], "new": country}, "reason": why},
    )
    return EntityVatNumber(
        id=row["id"],
        entity_id=row["entity_id"],
        vat_number=row["vat_number"],
        country_code=country,
    )


def remove_vat_number(conn: Connection, vat_number_id: int) -> None:
    """Remove a VAT number entry, and commit."""
    delete_vat_number(conn, vat_number_id)
    conn.commit()


def delete_vat_number(conn: Connection, vat_number_id: int) -> None:
    """:func:`remove_vat_number` without committing: the caller audits and commits."""
    row = conn.execute(
        "SELECT id FROM entity_vat_numbers WHERE id = ?", (vat_number_id,)
    ).fetchone()
    if row is None:
        raise ValidationError(f"VAT number entry not found: {vat_number_id}")
    conn.execute("DELETE FROM entity_vat_numbers WHERE id = ?", (vat_number_id,))


# ---------------------------------------------------------------------------
# IBANs
# ---------------------------------------------------------------------------


def add_iban(
    conn: Connection,
    entity_id: int,
    iban: str,
) -> EntityIban:
    """Register an IBAN for an entity (used for auto-entity assignment on bank transactions)."""
    entity = get_entity(conn, entity_id)
    if entity is None:
        raise ValidationError(f"Entity not found: {entity_id}")
    normalized = _normalize_iban(iban)
    if not normalized:
        raise ValidationError("IBAN must not be empty")
    try:
        cursor = conn.execute(
            "INSERT INTO entity_ibans (entity_id, iban) VALUES (?, ?)",
            (entity_id, normalized),
        )
        conn.commit()
    except IntegrityError as e:
        raise ValidationError(f"IBAN already registered: {normalized}") from e
    return EntityIban(id=cursor.lastrowid, entity_id=entity_id, iban=normalized)


def list_ibans(conn: Connection, entity_id: int) -> list[EntityIban]:
    """List all IBANs for an entity."""
    rows = conn.execute(
        "SELECT id, entity_id, iban FROM entity_ibans WHERE entity_id = ? ORDER BY iban",
        (entity_id,),
    ).fetchall()
    return [EntityIban(id=r["id"], entity_id=r["entity_id"], iban=r["iban"]) for r in rows]


def remove_iban(conn: Connection, iban_id: int) -> None:
    """Remove an IBAN registration."""
    row = conn.execute("SELECT id FROM entity_ibans WHERE id = ?", (iban_id,)).fetchone()
    if row is None:
        raise ValidationError(f"IBAN entry not found: {iban_id}")
    conn.execute("DELETE FROM entity_ibans WHERE id = ?", (iban_id,))
    conn.commit()


def find_entity_by_iban(conn: Connection, iban: str) -> Entity | None:
    """Find an entity by a registered IBAN (normalized comparison)."""
    normalized = _normalize_iban(iban)
    row = conn.execute(
        "SELECT e.id, e.name, e.entity_type, e.notes "
        "FROM entity_ibans ei JOIN entities e ON e.id = ei.entity_id "
        "WHERE ei.iban = ?",
        (normalized,),
    ).fetchone()
    if row is None:
        return None
    return Entity(
        id=row["id"],
        name=row["name"],
        entity_type=row["entity_type"],
        notes=row["notes"],
    )


def learn_iban(
    conn: Connection,
    entity_id: int,
    iban: str,
    *,
    card_ibans: frozenset[str] | None = None,
    _commit: bool = True,
) -> EntityIban | None:
    """Auto-learn an IBAN for an entity if it's new and unambiguous.

    Returns the new EntityIban if inserted, None if skipped (card IBAN,
    already registered, belongs to a different entity, or not shaped like
    an account identifier). The shape check matters because bank imports
    sometimes carry junk in ``counterparty_account`` (attachment filenames,
    ``FRAIS``, free text) — learning those creates phantom entity "IBANs"
    that trigger false IBAN-conflicts on the coverage checks. Exotic but
    real identifiers the check rejects can still be registered explicitly
    via ``add_iban``.

    *card_ibans* are the company's processors' IBANs (:func:`card_payment_ibans`),
    read here when the caller has not read them already.
    """
    if not iban:
        return None
    if card_ibans is None:
        card_ibans = card_payment_ibans(conn)
    if _is_card_iban(iban, card_ibans):
        return None
    normalized = _normalize_iban(iban)
    if not normalized or not looks_like_account_number(normalized):
        return None
    existing = conn.execute(
        "SELECT id, entity_id FROM entity_ibans WHERE iban = ?",
        (normalized,),
    ).fetchone()
    if existing:
        return None
    try:
        cursor = conn.execute(
            "INSERT INTO entity_ibans (entity_id, iban) VALUES (?, ?)",
            (entity_id, normalized),
        )
        if _commit:
            conn.commit()
        return EntityIban(id=cursor.lastrowid, entity_id=entity_id, iban=normalized)
    except IntegrityError:
        return None


def check_iban_entity_conflicts(
    conn: Connection,
    *,
    year: int | None = None,
) -> list[dict]:
    """Find bank transactions where the IBAN-resolved entity differs from the assigned entity."""
    sql = (
        "SELECT bt.id AS tx_id, bt.counterparty_account, "
        "bt.entity_id AS assigned_entity_id, e_assigned.name AS assigned_entity_name, "
        "ei.entity_id AS iban_entity_id, e_iban.name AS iban_entity_name "
        "FROM bank_transactions bt "
        "JOIN entity_ibans ei ON ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
        "  bt.counterparty_account, ' ', ''), '-', ''), '.', '')) "
        "JOIN entities e_assigned ON e_assigned.id = bt.entity_id "
        "JOIN entities e_iban ON e_iban.id = ei.entity_id "
        "WHERE bt.entity_id IS NOT NULL "
        "AND bt.counterparty_account IS NOT NULL "
        "AND ei.entity_id != bt.entity_id "
    )
    params: list = []
    if year is not None:
        sql += f"AND {load_closing(conn).sql_year('bt.tx_date')} = ? "
        params.append(year)
    sql += "ORDER BY bt.tx_date"
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def check_structured_comm_conflicts(conn: Connection) -> list[dict]:
    """Find structured comms mapped to different entities on bank vs document side."""
    bank_pairs = conn.execute(
        "SELECT DISTINCT structured_comm, entity_id, e.name AS entity_name "
        "FROM bank_transactions bt "
        "JOIN entities e ON e.id = bt.entity_id "
        "WHERE bt.structured_comm IS NOT NULL AND bt.structured_comm != '' "
        "AND bt.entity_id IS NOT NULL"
    ).fetchall()

    doc_pairs = conn.execute(
        "SELECT DISTINCT structured_comm, entity_id, e.name AS entity_name "
        "FROM documents d "
        "JOIN entities e ON e.id = d.entity_id "
        "WHERE d.structured_comm IS NOT NULL AND d.structured_comm != '' "
        "AND d.entity_id IS NOT NULL AND d.is_void = 0"
    ).fetchall()

    bank_by_comm: dict[str, set[tuple[int, str]]] = {}
    for r in bank_pairs:
        bank_by_comm.setdefault(r["structured_comm"], set()).add((r["entity_id"], r["entity_name"]))

    doc_by_comm: dict[str, set[tuple[int, str]]] = {}
    for r in doc_pairs:
        doc_by_comm.setdefault(r["structured_comm"], set()).add((r["entity_id"], r["entity_name"]))

    conflicts = []
    all_comms = set(bank_by_comm.keys()) & set(doc_by_comm.keys())
    for comm in sorted(all_comms):
        bank_entities = bank_by_comm[comm]
        doc_entities = doc_by_comm[comm]
        if bank_entities != doc_entities:
            conflicts.append(
                {
                    "structured_comm": comm,
                    "bank_entities": [
                        {"id": eid, "name": name} for eid, name in sorted(bank_entities)
                    ],
                    "doc_entities": [
                        {"id": eid, "name": name} for eid, name in sorted(doc_entities)
                    ],
                }
            )

    return conflicts


def is_own_company_vat(conn: Connection, vat_number: str) -> bool:
    """Check whether a VAT number (in any format) belongs to the own company.

    Reads the canonical VAT from company_info.vat_number and compares core digits.
    """
    from komptine.utils import VatNumber

    needle = VatNumber.parse(vat_number)
    if needle is None:
        return False
    row = conn.execute("SELECT value FROM company_info WHERE KEY = 'vat_number'").fetchone()
    if row is None:
        return False
    own = VatNumber.parse(row["value"])
    if own is None:
        return False
    return needle.core == own.core


def find_entity_by_vat(conn: Connection, vat: str) -> Entity | None:
    """Find an entity by any of its VAT numbers.

    Matches all forms: BE0123.456.789, BE0123456789, 0123456789, 123456789.
    Compares core forms (digits without country prefix and Belgian leading zero)
    so any format of the same number matches.
    """
    from komptine.utils import VatNumber

    needle = VatNumber.parse(vat)
    if needle is None:
        return None
    core = needle.core

    # Stored values are core digits (e.g. 123456789) — direct match.
    row = conn.execute(
        "SELECT e.id, e.name, e.entity_type, e.notes "
        "FROM entity_vat_numbers ev JOIN entities e ON e.id = ev.entity_id "
        "WHERE ev.vat_number = ? "
        "LIMIT 1",
        (core,),
    ).fetchone()

    if row is None:
        return None
    return Entity(
        id=row["id"],
        name=row["name"],
        entity_type=row["entity_type"],
        notes=row["notes"],
    )


def find_entity_by_alias(conn: Connection, text: str) -> Entity | None:
    """Find an entity whose alias matches the given text (case-insensitive)."""
    row = conn.execute(
        "SELECT e.id, e.name, e.entity_type, e.notes "
        "FROM entity_aliases ea JOIN entities e ON e.id = ea.entity_id "
        "WHERE ea.alias = ?",
        (text,),
    ).fetchone()
    if row is None:
        return None
    return Entity(
        id=row["id"],
        name=row["name"],
        entity_type=row["entity_type"],
        notes=row["notes"],
    )


def _ensure_alias(conn: Connection, entity_id: int, name: str) -> None:
    """Add name as a document-source alias for entity, ignoring duplicates."""
    import contextlib

    with contextlib.suppress(ValidationError):
        add_alias(conn, entity_id, name, source="document")


def _ensure_vat_number(conn: Connection, entity_id: int, vat_number: str) -> None:
    """Add VAT number to entity if valid, not own company, and not already assigned."""
    from komptine.utils import VatNumber

    if not vat_number:
        return
    needle = VatNumber.parse(vat_number)
    if needle is None:
        return
    if is_own_company_vat(conn, vat_number):
        return
    existing = conn.execute(
        "SELECT 1 FROM entity_vat_numbers WHERE vat_number = ?",
        (needle.canonical,),
    ).fetchone()
    if existing:
        return
    conn.execute(
        "INSERT INTO entity_vat_numbers (entity_id, vat_number, country_code) VALUES (?, ?, ?)",
        (entity_id, needle.canonical, needle.country),
    )


def _resolve_entity_llm_backend(explicit: str | None) -> str | None:
    """Pick the entity fuzzy-match backend, or None for no model at all.

    ``KOMPTINE_ENTITY_LLM`` (or the *explicit* arg) selects: ``off`` (the default) or
    ``none``, no model; ``anthropic``, billable Haiku, when a key is set. Off by default:
    the fuzzy match sends the entity directory (names, VAT numbers) to the model, so
    nothing is sent, and nothing billed, until the operator says so — an API key set for
    reading invoices is not that consent. See ``design/modules.md`` (``entities.py``).
    """
    import os

    val = (explicit or os.environ.get("KOMPTINE_ENTITY_LLM", "off")).strip().lower()
    if val in ("off", "none"):
        return None
    if val == "anthropic":
        return "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else None
    raise ValidationError(f"KOMPTINE_ENTITY_LLM {val!r}: off or anthropic")


def _entity_directory(conn: Connection) -> list:
    return conn.execute(
        "SELECT e.id, e.name, "
        "GROUP_CONCAT(DISTINCT ea.alias) AS aliases, "
        "GROUP_CONCAT(DISTINCT ev.vat_number) AS vat_numbers "
        "FROM entities e "
        "LEFT JOIN entity_aliases ea ON ea.entity_id = e.id "
        "LEFT JOIN entity_vat_numbers ev ON ev.entity_id = e.id "
        "GROUP BY e.id ORDER BY e.name"
    ).fetchall()


def _format_entity_lines(rows: list) -> str:
    lines = []
    for r in rows:
        parts = [f"ID={r['id']}", f"Name={r['name']}"]
        if r["aliases"]:
            parts.append(f"Aliases={r['aliases']}")
        if r["vat_numbers"]:
            parts.append(f"VAT={r['vat_numbers']}")
        lines.append(" | ".join(parts))
    return "\n".join(lines)


def _entity_match_prompt(entity_list: str, name: str, vat_number: str | None) -> str:
    supplier_desc = f'Name: "{name}"'
    if vat_number:
        supplier_desc += f'\nVAT number: "{vat_number}"'
    return (
        "You are matching a supplier/customer from a document to a list of known entities "
        "in an accounting system.\n\n"
        f"Supplier from document:\n{supplier_desc}\n\n"
        f"Known entities:\n{entity_list}\n\n"
        "Does this supplier match one of the known entities? Consider:\n"
        "- Name variations, abbreviations, legal suffixes (NV, SA, SRL, BV, BVBA, etc.)\n"
        "- Spelling differences, accents, case differences\n"
        "- A VAT number match is decisive even if names differ\n"
        "- Partial name matches (e.g. 'Theta' vs 'Theta Group NV')\n\n"
        "Respond with ONLY a JSON object:\n"
        '- If match found: {"match": true, "entity_id": <id>}\n'
        '- If no match: {"match": false}\n'
    )


def _interpret_entity_match(
    conn: Connection, text: str, name: str, valid_ids: set[int]
) -> Entity | None:
    """Parse the model's JSON verdict; only accept an id from the candidate set."""
    import json

    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    try:
        result = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    if not result.get("match"):
        return None
    try:
        entity_id = int(result["entity_id"])
    except (KeyError, TypeError, ValueError):
        return None
    if entity_id not in valid_ids:  # reject hallucinated ids
        logger.warning("entity LLM returned out-of-set id %s for %r", entity_id, name)
        return None
    entity = get_entity(conn, entity_id)
    logger.info("LLM matched supplier %r to entity %d (%s)", name, entity.id, entity.name)
    return entity


def find_entity_by_llm(
    conn: Connection,
    name: str,
    vat_number: str | None = None,
    *,
    backend: str | None = None,
    directory: list | None = None,
) -> Entity | None:
    """Fuzzy-match a supplier name against known entities using an LLM.

    Only called when exact VAT and alias matching both failed. The backend is
    resolved by :func:`_resolve_entity_llm_backend` — **none by default**:
    Anthropic only when ``KOMPTINE_ENTITY_LLM`` says so. Returns the matched
    Entity, or None if the model considers this a new supplier (or no model is set).

    Pass a prebuilt *directory* (the rows from :func:`_entity_directory`) to
    avoid re-querying the entity catalog on every call — the bulk supplier
    resolver builds it once and reuses it across hundreds of names.
    """
    import time as _time

    backend = _resolve_entity_llm_backend(backend)
    if backend is None:
        return None

    rows = directory if directory is not None else _entity_directory(conn)
    if not rows:
        return None

    # the full directory is sent
    prompt = _entity_match_prompt(_format_entity_lines(rows), name, vat_number)
    valid_ids = {r["id"] for r in rows}
    logger.info("find_entity_by_llm[anthropic]: %d entities", len(rows))
    try:
        import anthropic

        client = anthropic.Anthropic()
        t_llm = _time.monotonic()
        response = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=64,
            messages=[{"role": "user", "content": prompt}],
            timeout=30.0,
        )
        logger.info("find_entity_by_llm: Haiku call %.1fs", _time.monotonic() - t_llm)
        # A thinking-capable model can prepend a thinking block, so never assume
        # content[0] is the answer.
        text_block = next(
            (
                b
                for b in (response.content or [])
                if getattr(b, "type", None) == "text" and b.text.strip()
            ),
            None,
        )
        if text_block is None:
            return None
        return _interpret_entity_match(conn, text_block.text, name, valid_ids)
    except Exception:
        logger.warning(
            "LLM entity matching failed for %r, falling back to create",
            name,
            exc_info=True,
        )
        return None


_SALE_DOCUMENT_TYPES = frozenset({"sale_invoice", "credit_note_sale_reversal"})


def document_party_role(document_type: str) -> str:
    """The role a document's counterparty plays: a sale's is a customer, any other a supplier."""
    return "customer" if document_type in _SALE_DOCUMENT_TYPES else "supplier"


def note_party_role(conn: Connection, entity: Entity, role: str) -> Entity:
    """Record that *entity* acts as *role* (``supplier`` or ``customer``) on a document.

    A supplier met on a sale, or a customer on a purchase, becomes ``both``: the SAF-T
    export lists it among the customers and the suppliers. ``both`` and ``other`` (the
    director, the company itself) stay as they are. The caller commits.
    """
    if role not in ("supplier", "customer"):
        raise ValidationError(f"A document's party is a supplier or a customer, not {role!r}")
    if entity.entity_type in (role, "both", "other"):
        return entity
    conn.execute("UPDATE entities SET entity_type = 'both' WHERE id = ?", (entity.id,))
    return replace(entity, entity_type="both")


def resolve_or_create_entity(
    conn: Connection,
    name: str,
    vat_number: str | None = None,
    country_code: str | None = None,
    use_llm_fallback: bool = False,
    *,
    role: str,
) -> tuple[Entity, bool]:
    """Resolve an entity by VAT or alias, or create a new one.

    Skips VAT-based resolution if the VAT number matches the own company's,
    since documents often carry the customer's (the company's own) VAT rather than the supplier's.

    When use_llm_fallback is True and exact matching fails, asks an LLM to
    fuzzy-match against the full entity list before creating a new entity.

    Always ensures the supplier name is registered as an alias on the resolved entity.

    *role* is what the document makes of its party (:func:`document_party_role`): a
    new entity takes it as its type, a found one is noted (:func:`note_party_role`).

    Returns (entity, was_created).
    """
    if vat_number and not is_own_company_vat(conn, vat_number):
        entity = find_entity_by_vat(conn, vat_number)
        if entity:
            _ensure_alias(conn, entity.id, name)
            return note_party_role(conn, entity, role), False

    entity = find_entity_by_alias(conn, name)
    if entity:
        if vat_number:
            _ensure_vat_number(conn, entity.id, vat_number)
        return note_party_role(conn, entity, role), False

    if use_llm_fallback:
        import time as _time

        t0 = _time.monotonic()
        entity = find_entity_by_llm(conn, name, vat_number)
        logger.info(
            "resolve_or_create_entity: LLM fallback for %r took %.1fs (found=%s)",
            name,
            _time.monotonic() - t0,
            entity is not None,
        )
        if entity:
            _ensure_alias(conn, entity.id, name)
            if vat_number:
                _ensure_vat_number(conn, entity.id, vat_number)
            return note_party_role(conn, entity, role), False

    if role not in ("supplier", "customer"):
        raise ValidationError(f"A document's party is a supplier or a customer, not {role!r}")
    entity = create_entity(conn, name, entity_type=role, vat_number=vat_number)
    _ensure_alias(conn, entity.id, name)
    return entity, True


@holds("Giving this document its counterparty", years=_years_reading_this_document)
def auto_link_document_entity(conn: Connection, doc_id: str) -> int | None:
    """Resolve entity for a single document by supplier_vat then supplier_or_customer.

    Sets entity_id on the document row and returns the entity id, or None.
    """
    row = conn.execute(
        "SELECT supplier_or_customer, supplier_vat FROM documents WHERE id = ?",
        (doc_id,),
    ).fetchone()
    if row is None:
        return None
    supplier_name = row["supplier_or_customer"]
    supplier_vat = row["supplier_vat"]
    entity = None
    if supplier_vat:
        entity = find_entity_by_vat(conn, supplier_vat)
    if not entity and supplier_name:
        entity = find_entity_by_alias(conn, supplier_name)
    if entity:
        conn.execute(
            "UPDATE documents SET entity_id = ? WHERE id = ?",
            (entity.id, doc_id),
        )
        if supplier_vat:
            _ensure_vat_number(conn, entity.id, supplier_vat)
        conn.commit()
        return entity.id
    return None


@holds("Giving these documents their counterparty", years=_years_reading_these_documents)
def link_documents_to_entities(
    conn: Connection,
    doc_ids: list[str],
) -> int:
    """Link specific documents to entities via alias lookup on supplier_or_customer."""
    if not doc_ids:
        return 0
    placeholders = ",".join("?" * len(doc_ids))
    linked = conn.execute(
        "UPDATE documents SET entity_id = ("
        "  SELECT ea.entity_id FROM entity_aliases ea "
        "  WHERE ea.alias = documents.supplier_or_customer"
        f") WHERE id IN ({placeholders}) AND entity_id IS NULL AND is_void = 0 "
        "AND EXISTS ("
        "  SELECT 1 FROM entity_aliases ea "
        "  WHERE ea.alias = documents.supplier_or_customer"
        ")",
        doc_ids,
    ).rowcount
    # Propagate supplier VAT numbers to newly-linked entities
    vat_rows = conn.execute(
        "SELECT entity_id, supplier_vat FROM documents "
        f"WHERE id IN ({placeholders}) AND entity_id IS NOT NULL AND supplier_vat IS NOT NULL",
        doc_ids,
    ).fetchall()
    for r in vat_rows:
        _ensure_vat_number(conn, r["entity_id"], r["supplier_vat"])
    conn.commit()
    logger.debug("link_documents_to_entities: linked %d of %d", linked, len(doc_ids))
    return linked


def _link_by_communication(conn: Connection, *, import_batch: str | None) -> int:
    """Link the bank lines without a counterparty name by an alias their communication holds.

    A bank's own fee, its interest or a card settlement often prints no counterparty name,
    only a communication, so the exact name match never links it. Such a line goes to the
    one entity with an alias that its communication contains as a whole word, ignoring case
    — never the company's own entity: its transfers are recognised by IBAN, and a bank's
    communication may well print the company's name. When aliases of two entities occur,
    the line stays unlinked: auto-book lists it, nothing is guessed. A line with a
    counterparty name is never linked here (only by IBAN or an alias equal to its name).

    *import_batch* limits the run to one import; None takes every unlinked line. The
    caller commits. Returns the number of lines linked.
    """
    sql = (
        "SELECT id, free_comm FROM bank_transactions "
        "WHERE entity_id IS NULL "
        "AND (counterparty_name IS NULL OR TRIM(counterparty_name) = '') "
        "AND free_comm IS NOT NULL AND TRIM(free_comm) != ''"
    )
    params: list = []
    if import_batch is not None:
        sql += " AND import_batch = ?"
        params.append(import_batch)
    lines = conn.execute(sql, params).fetchall()
    if not lines:
        return 0
    own_id = own_entity_id(conn)
    aliases = [
        (r["entity_id"], r["alias"].strip().casefold())
        for r in conn.execute("SELECT entity_id, alias FROM entity_aliases").fetchall()
        if r["entity_id"] != own_id and r["alias"] and r["alias"].strip()
    ]
    linked = 0
    for line in lines:
        text = line["free_comm"].casefold()
        found = {
            entity_id
            for entity_id, alias in aliases
            if alias in text and re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", text)
        }
        if len(found) == 1:
            linked += conn.execute(
                "UPDATE bank_transactions SET entity_id = ? WHERE id = ? AND entity_id IS NULL",
                (found.pop(), line["id"]),
            ).rowcount
    return linked


def link_bank_transactions_to_entities(
    conn: Connection,
    import_batch: str,
) -> int:
    """Link bank transactions from a specific import batch to entities.

    By IBAN, then by an alias equal to the counterparty name, then — for a line without a
    counterparty name — by an alias its communication holds (:func:`_link_by_communication`).
    """
    # 1. IBAN matching (highest priority)
    iban_candidates = conn.execute(
        "SELECT bt.id, bt.counterparty_name, ei.entity_id "
        "FROM bank_transactions bt "
        "JOIN entity_ibans ei ON ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
        "  bt.counterparty_account, ' ', ''), '-', ''), '.', '')) "
        "WHERE bt.entity_id IS NULL AND bt.counterparty_account IS NOT NULL "
        "AND bt.import_batch = ?",
        (import_batch,),
    ).fetchall()
    linked_iban = conn.execute(
        "UPDATE bank_transactions SET entity_id = ("
        "  SELECT ei.entity_id FROM entity_ibans ei "
        "  WHERE ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
        "    bank_transactions.counterparty_account, ' ', ''), '-', ''), '.', ''))"
        ") WHERE entity_id IS NULL AND counterparty_account IS NOT NULL "
        "AND import_batch = ? "
        "AND EXISTS ("
        "  SELECT 1 FROM entity_ibans ei "
        "  WHERE ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
        "    bank_transactions.counterparty_account, ' ', ''), '-', ''), '.', ''))"
        ")",
        (import_batch,),
    ).rowcount
    for cand in iban_candidates:
        name = cand["counterparty_name"]
        if not name or not name.strip():
            continue
        conn.execute(
            "INSERT OR IGNORE INTO entity_aliases (entity_id, alias, source) VALUES (?, ?, 'bank')",
            (cand["entity_id"], name.strip()),
        )
    # 2. Alias matching (for remaining unlinked in this batch)
    linked_alias = conn.execute(
        "UPDATE bank_transactions SET entity_id = ("
        "  SELECT ea.entity_id FROM entity_aliases ea "
        "  WHERE ea.alias = bank_transactions.counterparty_name"
        ") WHERE entity_id IS NULL AND counterparty_name IS NOT NULL "
        "AND import_batch = ? "
        "AND EXISTS ("
        "  SELECT 1 FROM entity_aliases ea "
        "  WHERE ea.alias = bank_transactions.counterparty_name"
        ") "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM entity_ibans ei "
        "  WHERE ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
        "    bank_transactions.counterparty_account, ' ', ''), '-', ''), '.', '')) "
        "  AND ei.entity_id != ("
        "    SELECT ea2.entity_id FROM entity_aliases ea2 "
        "    WHERE ea2.alias = bank_transactions.counterparty_name"
        "  )"
        ")",
        (import_batch,),
    ).rowcount
    # 3. A line without a counterparty name, by its communication
    linked_comm = _link_by_communication(conn, import_batch=import_batch)
    _auto_learn_ibans(conn)
    conn.commit()
    total = linked_iban + linked_alias + linked_comm
    logger.debug(
        "link_bank_transactions_to_entities: batch=%s linked %d (iban=%d, alias=%d, comm=%d)",
        import_batch,
        total,
        linked_iban,
        linked_alias,
        linked_comm,
    )
    return total


def _backfill_vat_numbers(conn: Connection) -> None:
    """Add supplier VAT numbers from linked documents to their entities (if missing)."""
    rows = conn.execute(
        "SELECT DISTINCT d.entity_id, d.supplier_vat "
        "FROM documents d "
        "WHERE d.entity_id IS NOT NULL AND d.supplier_vat IS NOT NULL "
        "AND d.is_void = 0"
    ).fetchall()
    for row in rows:
        _ensure_vat_number(conn, row["entity_id"], row["supplier_vat"])


@holds("Giving these records their counterparty", years=_years_reading_unlinked_documents)
def backfill_entity_links(conn: Connection, *, dry_run: bool = False) -> int:
    """Link all documents and bank transactions that have a known alias but no entity_id.

    Order: IBAN first (most reliable), then alias name matching, then — for a bank line
    without a counterparty name — an alias its communication holds
    (:func:`_link_by_communication`).
    After alias-based linking, auto-learns new IBANs from the linked transactions.
    Returns total number of rows linked.

    When *dry_run* is True, all work is rolled back via a SAVEPOINT.
    """
    logger.debug("backfill_entity_links: starting (dry_run=%s)", dry_run)
    if dry_run:
        conn.execute("SAVEPOINT backfill_dry_run")
    # 1. Match bank txs by counterparty IBAN (highest priority)
    # First, find which txs will be linked so we can add their names as aliases
    iban_candidates = conn.execute(
        "SELECT bt.id, bt.counterparty_name, ei.entity_id "
        "FROM bank_transactions bt "
        "JOIN entity_ibans ei ON ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
        "  bt.counterparty_account, ' ', ''), '-', ''), '.', '')) "
        "WHERE bt.entity_id IS NULL AND bt.counterparty_account IS NOT NULL"
    ).fetchall()
    linked_bank_iban = conn.execute(
        "UPDATE bank_transactions SET entity_id = ("
        "  SELECT ei.entity_id FROM entity_ibans ei "
        "  WHERE ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
        "    bank_transactions.counterparty_account, ' ', ''), '-', ''), '.', ''))"
        ") WHERE entity_id IS NULL AND counterparty_account IS NOT NULL "
        "AND EXISTS ("
        "  SELECT 1 FROM entity_ibans ei "
        "  WHERE ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
        "    bank_transactions.counterparty_account, ' ', ''), '-', ''), '.', ''))"
        ")"
    ).rowcount
    # Add counterparty names from IBAN-matched txs as entity aliases
    for cand in iban_candidates:
        name = cand["counterparty_name"]
        if not name or not name.strip():
            continue
        conn.execute(
            "INSERT OR IGNORE INTO entity_aliases (entity_id, alias, source) VALUES (?, ?, 'bank')",
            (cand["entity_id"], name.strip()),
        )
    # 2. Match documents by supplier name alias
    linked_docs = conn.execute(
        "UPDATE documents SET entity_id = ("
        "  SELECT ea.entity_id FROM entity_aliases ea "
        "  WHERE ea.alias = documents.supplier_or_customer"
        ") WHERE entity_id IS NULL AND is_void = 0 "
        "AND EXISTS ("
        "  SELECT 1 FROM entity_aliases ea "
        "  WHERE ea.alias = documents.supplier_or_customer"
        ")"
    ).rowcount
    # 2b. Propagate supplier VAT numbers to newly-linked entities
    _backfill_vat_numbers(conn)
    # 3. Match bank txs by counterparty name alias (for remaining unlinked)
    # Guard: skip if the tx's IBAN is registered to a different entity than the alias match
    linked_bank = conn.execute(
        "UPDATE bank_transactions SET entity_id = ("
        "  SELECT ea.entity_id FROM entity_aliases ea "
        "  WHERE ea.alias = bank_transactions.counterparty_name"
        ") WHERE entity_id IS NULL AND counterparty_name IS NOT NULL "
        "AND EXISTS ("
        "  SELECT 1 FROM entity_aliases ea "
        "  WHERE ea.alias = bank_transactions.counterparty_name"
        ") "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM entity_ibans ei "
        "  WHERE ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
        "    bank_transactions.counterparty_account, ' ', ''), '-', ''), '.', '')) "
        "  AND ei.entity_id != ("
        "    SELECT ea2.entity_id FROM entity_aliases ea2 "
        "    WHERE ea2.alias = bank_transactions.counterparty_name"
        "  )"
        ")"
    ).rowcount
    # 3b. Bank txs without a counterparty name, by their communication
    linked_bank_comm = _link_by_communication(conn, import_batch=None)
    # 4. Auto-learn IBANs from newly alias-linked bank transactions
    _auto_learn_ibans(conn)
    if dry_run:
        conn.execute("ROLLBACK TO backfill_dry_run")
        conn.execute("RELEASE backfill_dry_run")
    else:
        conn.commit()
    total = linked_docs + linked_bank + linked_bank_iban + linked_bank_comm
    logger.info(
        "backfill_entity_links: linked %d (docs=%d, bank_alias=%d, bank_iban=%d, bank_comm=%d)",
        total,
        linked_docs,
        linked_bank,
        linked_bank_iban,
        linked_bank_comm,
    )
    return total


@dataclass
class RecheckResult:
    """Result of recheck_entity_links: documents and bank txs that would be reassigned."""

    reassigned_docs: int = 0
    reassigned_bank: int = 0
    new_linked_docs: int = 0
    new_linked_bank: int = 0
    details: list[dict] = field(default_factory=list)


def _recheck_reach(
    conn: Connection, *args, dry_run: bool = False, **kwargs
) -> frozenset[int] | None:
    """Every locked year once a payroll party is recorded: a recheck can name any line."""
    from komptine.journal import _payroll_entity_id

    if dry_run:
        return frozenset()  # rolled back by the recheck itself
    return None if _payroll_entity_id(conn) is not None else frozenset()


@holds("Rechecking the party links", years=_recheck_reach)
def recheck_entity_links(conn: Connection, *, dry_run: bool = False) -> RecheckResult:
    """Re-evaluate entity links for ALL documents and bank transactions.

    Unlike backfill_entity_links (which only fills NULLs), this also detects
    rows whose current entity_id differs from what alias resolution would
    now produce — e.g. after aliases are added or corrected.

    Returns a RecheckResult with counts and per-row details of changes.
    """
    logger.debug("recheck_entity_links: starting (dry_run=%s)", dry_run)

    result = RecheckResult()

    # 1. Documents: compare current entity_id to alias-resolved entity_id
    doc_rows = conn.execute(
        "SELECT d.id, d.supplier_or_customer, d.entity_id AS current_entity_id, "
        "  ea.entity_id AS resolved_entity_id, "
        "  e_cur.name AS current_entity_name, e_new.name AS resolved_entity_name "
        "FROM documents d "
        "JOIN entity_aliases ea ON ea.alias = d.supplier_or_customer "
        "LEFT JOIN entities e_cur ON e_cur.id = d.entity_id "
        "LEFT JOIN entities e_new ON e_new.id = ea.entity_id "
        "WHERE d.is_void = 0 "
        "AND (d.entity_id IS NULL OR d.entity_id != ea.entity_id)"
    ).fetchall()

    for row in doc_rows:
        is_new = row["current_entity_id"] is None
        if is_new:
            reason = "Supplier name matches a registered alias"
        else:
            reason = f"'{row['current_entity_name']}' has no alias matching supplier name"
        result.details.append(
            {
                "type": "document",
                "id": row["id"],
                "name": row["supplier_or_customer"],
                "current_entity_id": row["current_entity_id"],
                "current_entity_name": row["current_entity_name"],
                "resolved_entity_id": row["resolved_entity_id"],
                "resolved_entity_name": row["resolved_entity_name"],
                "change": "new_link" if is_new else "reassign",
                "match_method": "alias",
                "reason": reason,
            }
        )
        if is_new:
            result.new_linked_docs += 1
        else:
            result.reassigned_docs += 1

    if not dry_run:
        conn.execute(
            "UPDATE documents SET entity_id = ("
            "  SELECT ea.entity_id FROM entity_aliases ea "
            "  WHERE ea.alias = documents.supplier_or_customer"
            ") WHERE is_void = 0 "
            "AND EXISTS ("
            "  SELECT 1 FROM entity_aliases ea "
            "  WHERE ea.alias = documents.supplier_or_customer"
            ") "
            "AND (entity_id IS NULL OR entity_id != ("
            "  SELECT ea2.entity_id FROM entity_aliases ea2 "
            "  WHERE ea2.alias = documents.supplier_or_customer"
            "))"
        )

    # 2. Bank transactions: IBAN-based resolution
    bank_iban_rows = conn.execute(
        "SELECT bt.id, bt.counterparty_name, bt.counterparty_account, "
        "  bt.entity_id AS current_entity_id, "
        "  ei.entity_id AS resolved_entity_id, "
        "  e_cur.name AS current_entity_name, e_new.name AS resolved_entity_name "
        "FROM bank_transactions bt "
        "JOIN entity_ibans ei ON ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
        "  bt.counterparty_account, ' ', ''), '-', ''), '.', '')) "
        "LEFT JOIN entities e_cur ON e_cur.id = bt.entity_id "
        "LEFT JOIN entities e_new ON e_new.id = ei.entity_id "
        "WHERE bt.counterparty_account IS NOT NULL "
        "AND (bt.entity_id IS NULL OR bt.entity_id != ei.entity_id)"
    ).fetchall()

    for row in bank_iban_rows:
        is_new = row["current_entity_id"] is None
        iban = row["counterparty_account"]
        if is_new:
            reason = f"Counterparty IBAN {iban} is registered"
        else:
            reason = f"IBAN {iban} not registered to '{row['current_entity_name']}'"
        result.details.append(
            {
                "type": "bank_transaction",
                "id": row["id"],
                "name": row["counterparty_name"],
                "current_entity_id": row["current_entity_id"],
                "current_entity_name": row["current_entity_name"],
                "resolved_entity_id": row["resolved_entity_id"],
                "resolved_entity_name": row["resolved_entity_name"],
                "change": "new_link" if is_new else "reassign",
                "match_method": "iban",
                "reason": reason,
            }
        )
        if is_new:
            result.new_linked_bank += 1
        else:
            result.reassigned_bank += 1

    if not dry_run:
        conn.execute(
            "UPDATE bank_transactions SET entity_id = ("
            "  SELECT ei.entity_id FROM entity_ibans ei "
            "  WHERE ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
            "    bank_transactions.counterparty_account, ' ', ''), '-', ''), '.', ''))"
            ") WHERE counterparty_account IS NOT NULL "
            "AND EXISTS ("
            "  SELECT 1 FROM entity_ibans ei "
            "  WHERE ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
            "    bank_transactions.counterparty_account, ' ', ''), '-', ''), '.', ''))"
            ") "
            "AND (entity_id IS NULL OR entity_id != ("
            "  SELECT ei2.entity_id FROM entity_ibans ei2 "
            "  WHERE ei2.iban = UPPER(REPLACE(REPLACE(REPLACE("
            "    bank_transactions.counterparty_account, ' ', ''), '-', ''), '.', ''))"
            "))"
        )

    # 3. Bank transactions: alias-based resolution (remaining unlinked or mismatched)
    #    Skip if IBAN is registered to a different entity than the alias match.
    #    Also exclude rows already covered by the IBAN pass above.
    iban_matched_ids = {row["id"] for row in bank_iban_rows}
    bank_alias_rows = conn.execute(
        "SELECT bt.id, bt.counterparty_name, bt.entity_id AS current_entity_id, "
        "  ea.entity_id AS resolved_entity_id, "
        "  e_cur.name AS current_entity_name, e_new.name AS resolved_entity_name "
        "FROM bank_transactions bt "
        "JOIN entity_aliases ea ON ea.alias = bt.counterparty_name "
        "LEFT JOIN entities e_cur ON e_cur.id = bt.entity_id "
        "LEFT JOIN entities e_new ON e_new.id = ea.entity_id "
        "WHERE bt.counterparty_name IS NOT NULL "
        "AND (bt.entity_id IS NULL OR bt.entity_id != ea.entity_id) "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM entity_ibans ei "
        "  WHERE ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
        "    bt.counterparty_account, ' ', ''), '-', ''), '.', ''))"
        ") "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM entity_ibans ei "
        "  WHERE ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
        "    bt.counterparty_account, ' ', ''), '-', ''), '.', '')) "
        "  AND ei.entity_id != ea.entity_id"
        ")"
    ).fetchall()

    for row in bank_alias_rows:
        if row["id"] in iban_matched_ids:
            continue
        is_new = row["current_entity_id"] is None
        if is_new:
            reason = "Counterparty name matches a registered alias"
        else:
            reason = f"'{row['current_entity_name']}' has no alias matching counterparty name"
        result.details.append(
            {
                "type": "bank_transaction",
                "id": row["id"],
                "name": row["counterparty_name"],
                "current_entity_id": row["current_entity_id"],
                "current_entity_name": row["current_entity_name"],
                "resolved_entity_id": row["resolved_entity_id"],
                "resolved_entity_name": row["resolved_entity_name"],
                "change": "new_link" if is_new else "reassign",
                "match_method": "alias",
                "reason": reason,
            }
        )
        if is_new:
            result.new_linked_bank += 1
        else:
            result.reassigned_bank += 1

    if not dry_run:
        conn.execute(
            "UPDATE bank_transactions SET entity_id = ("
            "  SELECT ea.entity_id FROM entity_aliases ea "
            "  WHERE ea.alias = bank_transactions.counterparty_name"
            ") WHERE counterparty_name IS NOT NULL "
            "AND EXISTS ("
            "  SELECT 1 FROM entity_aliases ea "
            "  WHERE ea.alias = bank_transactions.counterparty_name"
            ") "
            "AND (entity_id IS NULL OR entity_id != ("
            "  SELECT ea2.entity_id FROM entity_aliases ea2 "
            "  WHERE ea2.alias = bank_transactions.counterparty_name"
            ")) "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM entity_ibans ei "
            "  WHERE ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
            "    bank_transactions.counterparty_account, ' ', ''), '-', ''), '.', ''))"
            ") "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM entity_ibans ei "
            "  WHERE ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
            "    bank_transactions.counterparty_account, ' ', ''), '-', ''), '.', '')) "
            "  AND ei.entity_id != ("
            "    SELECT ea3.entity_id FROM entity_aliases ea3 "
            "    WHERE ea3.alias = bank_transactions.counterparty_name"
            "  )"
            ")"
        )
        conn.commit()

    total = (
        result.reassigned_docs
        + result.reassigned_bank
        + result.new_linked_docs
        + result.new_linked_bank
    )
    logger.info(
        "recheck_entity_links: %d changes (reassign docs=%d, bank=%d; new docs=%d, bank=%d)",
        total,
        result.reassigned_docs,
        result.reassigned_bank,
        result.new_linked_docs,
        result.new_linked_bank,
    )
    return result


@holds("Applying these party links", years=_recheck_reach)
def apply_recheck_selection(conn: Connection, items: list[dict]) -> int:
    """Apply entity link changes for a user-selected subset of items."""
    from komptine.documents import validate_entity_id

    applied = 0
    for item in items:
        item_type = item["type"]
        item_id = item["id"]
        resolved_entity_id = item["resolved_entity_id"]
        validate_entity_id(conn, resolved_entity_id)
        if item_type == "document":
            conn.execute(
                "UPDATE documents SET entity_id = ? WHERE id = ?",
                (resolved_entity_id, item_id),
            )
        elif item_type == "bank_transaction":
            conn.execute(
                "UPDATE bank_transactions SET entity_id = ? WHERE id = ?",
                (resolved_entity_id, item_id),
            )
        else:
            raise ValueError(f"Unknown item type: {item_type}")
        applied += 1
    conn.commit()
    logger.info("apply_recheck_selection: applied %d changes", applied)
    return applied


def _auto_learn_ibans(conn: Connection) -> int:
    """Record IBANs from bank transactions that have an entity but no entity_ibans entry yet.

    Skips card-payment aggregator codes, values not shaped like an account
    identifier (attachment filenames, free text), and IBANs shared by
    multiple entities.
    """
    rows = conn.execute(
        "SELECT DISTINCT "
        "  UPPER(REPLACE(REPLACE(REPLACE("
        "    bt.counterparty_account, ' ', ''), '-', ''), '.', '')) AS norm_iban, "
        "  bt.entity_id "
        "FROM bank_transactions bt "
        "WHERE bt.entity_id IS NOT NULL "
        "AND bt.counterparty_account IS NOT NULL "
        "AND bt.counterparty_account != '' "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM entity_ibans ei WHERE ei.iban = "
        "    UPPER(REPLACE(REPLACE(REPLACE("
        "      bt.counterparty_account, ' ', ''), '-', ''), '.', ''))"
        ")"
    ).fetchall()
    learned = 0
    card_ibans = card_payment_ibans(conn)
    for r in rows:
        iban = r["norm_iban"]
        # learn_iban re-checks both, but filtering here avoids the
        # per-candidate uniqueness query below for obvious non-accounts.
        if _is_card_iban(iban, card_ibans) or not looks_like_account_number(iban):
            continue
        # Only learn if this IBAN is used by exactly one entity in bank_transactions
        entity_count = conn.execute(
            "SELECT COUNT(DISTINCT entity_id) FROM bank_transactions "
            "WHERE UPPER(REPLACE(REPLACE(REPLACE("
            "  counterparty_account, ' ', ''), '-', ''), '.', '')) = ? "
            "AND entity_id IS NOT NULL",
            (iban,),
        ).fetchone()[0]
        if entity_count != 1:
            continue
        result = learn_iban(conn, r["entity_id"], iban, card_ibans=card_ibans, _commit=False)
        if result:
            learned += 1
    return learned


# ---------------------------------------------------------------------------
# Aggregation: auto-create entities from bank/document counterparty names
# ---------------------------------------------------------------------------


def _normalize(name: str, noise: re.Pattern[str]) -> str:
    """Normalize a counterparty name for grouping.

    Strips store numbers, payment-terminal prefixes, legal suffixes,
    city/location noise (*noise*: :func:`company_name_noise`), and deduplicates
    repeated words so that '1234 KAPPA BRUSSEL' and '1234 KAPPA BRUSSEL BRUSSEL'
    both become 'KAPPA'.
    """
    s = name.strip()
    s = _PAYMENT_PREFIX.sub("", s)
    s = _STORE_SUFFIX.sub("", s)
    s = _E_COMMERCE_SUFFIX.sub("", s)
    s = _LEADING_DIGITS.sub("", s)
    # Strip trailing standalone digits (store codes like "1234", "5678")
    s = re.sub(r"\s+\d+\s*$", "", s)
    # Strip embedded standalone digit sequences (branch codes like "100", "12")
    s = _STANDALONE_DIGITS.sub(" ", s)
    # Iteratively strip legal suffixes and city/location noise (interleaved,
    # since removing a city may reveal a legal suffix and vice versa)
    prev = ""
    while prev != s:
        prev = s
        s = _LEGAL_SUFFIXES.sub("", s).strip()
        s = noise.sub("", s).strip()
    s = re.sub(r"\s+", " ", s).strip()
    s = s.upper()
    # Deduplicate consecutive identical words ("BRUSSEL BRUSSEL" → "BRUSSEL")
    words = s.split()
    deduped = [w for i, w in enumerate(words) if i == 0 or w != words[i - 1]]
    s = " ".join(deduped)
    # Deduplicate repeated entity name blocks ("IOTA SA IOTA" → "IOTA")
    # Find if the first word appears again later; if so, the prefix before the
    # second occurrence (with suffixes stripped) is the entity name.
    words = s.split()
    if len(words) >= 2:
        first = words[0]
        for i in range(1, len(words)):
            if words[i] == first:
                prefix = " ".join(words[:i])
                prefix = _LEGAL_SUFFIXES.sub("", prefix).strip()
                if prefix:
                    s = prefix
                break
    return s


def _pick_canonical(names: list[str]) -> str:
    """Pick the best canonical name from a group of variants."""
    # Prefer title-case or mixed-case names over ALL-CAPS
    mixed = [n for n in names if not n.isupper() and not n.islower()]
    if mixed:
        return max(mixed, key=len)
    return max(names, key=len)


@holds("Giving these records their counterparty", years=_years_reading_unlinked_documents)
def aggregate_entities(conn: Connection, *, dry_run: bool = False) -> AggregateResult:
    """Scan bank_transactions and documents for counterparty names, group by
    normalized form, create entities and aliases, then link records.

    Names are grouped once stripped of a trailing place: komptine's and the company's
    (:func:`company_name_noise`).

    When *dry_run* is True the function executes the full logic inside a
    SAVEPOINT that is always rolled back, so the caller sees realistic
    counts without any database side-effects.
    """
    logger.info("aggregate_entities: starting (dry_run=%s)", dry_run)
    noise = company_name_noise(conn)
    if dry_run:
        conn.execute("SAVEPOINT aggregate_dry_run")
    result = AggregateResult()

    existing_aliases = {
        r["alias"].lower() for r in conn.execute("SELECT alias FROM entity_aliases").fetchall()
    }

    # Collect all counterparty names
    bank_names: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT DISTINCT counterparty_name FROM bank_transactions "
        "WHERE counterparty_name IS NOT NULL AND entity_id IS NULL"
    ).fetchall():
        raw = row["counterparty_name"]
        if raw.lower() in existing_aliases:
            continue
        key = _normalize(raw, noise)
        if not key:
            continue
        bank_names.setdefault(key, []).append(raw)

    doc_names: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT DISTINCT supplier_or_customer FROM documents "
        "WHERE is_void = 0 AND entity_id IS NULL"
    ).fetchall():
        raw = row["supplier_or_customer"]
        if raw.lower() in existing_aliases:
            continue
        key = _normalize(raw, noise)
        if not key:
            continue
        doc_names.setdefault(key, []).append(raw)

    # Merge keys
    all_keys = set(bank_names.keys()) | set(doc_names.keys())

    for key in sorted(all_keys):
        bank_variants = bank_names.get(key, [])
        doc_variants = doc_names.get(key, [])
        all_variants = bank_variants + doc_variants

        canonical = _pick_canonical(all_variants)

        # Check if an entity already exists for any of these aliases
        existing_entity = None
        for v in all_variants:
            existing_entity = find_entity_by_alias(conn, v)
            if existing_entity:
                break

        if existing_entity:
            entity_id = existing_entity.id
        else:
            entity_type = "supplier"
            if bank_variants and doc_variants:
                entity_type = "supplier"
            cursor = conn.execute(
                "INSERT INTO entities (name, entity_type) VALUES (?, ?)",
                (canonical, entity_type),
            )
            entity_id = cursor.lastrowid
            result.entities_created += 1

        # Add aliases (skip duplicates)
        for v in all_variants:
            if v.lower() in existing_aliases:
                continue
            try:
                source = "bank" if v in bank_variants else "document"
                conn.execute(
                    "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (?, ?, ?)",
                    (entity_id, v, source),
                )
                existing_aliases.add(v.lower())
                result.aliases_created += 1
            except IntegrityError:
                result.skipped.append(v)

    # Link bank transactions
    linked_bank = conn.execute(
        "UPDATE bank_transactions SET entity_id = ("
        "  SELECT ea.entity_id FROM entity_aliases ea "
        "  WHERE ea.alias = bank_transactions.counterparty_name"
        ") WHERE entity_id IS NULL AND counterparty_name IS NOT NULL "
        "AND EXISTS ("
        "  SELECT 1 FROM entity_aliases ea "
        "  WHERE ea.alias = bank_transactions.counterparty_name"
        ")"
    ).rowcount
    result.bank_txns_linked = linked_bank

    # Link documents
    linked_docs = conn.execute(
        "UPDATE documents SET entity_id = ("
        "  SELECT ea.entity_id FROM entity_aliases ea "
        "  WHERE ea.alias = documents.supplier_or_customer"
        ") WHERE entity_id IS NULL AND is_void = 0 "
        "AND EXISTS ("
        "  SELECT 1 FROM entity_aliases ea "
        "  WHERE ea.alias = documents.supplier_or_customer"
        ")"
    ).rowcount
    result.documents_linked = linked_docs

    _auto_learn_ibans(conn)
    if dry_run:
        conn.execute("ROLLBACK TO aggregate_dry_run")
        conn.execute("RELEASE aggregate_dry_run")
    else:
        conn.commit()
    logger.info(
        "aggregate_entities: done (dry_run=%s) — created=%d, bank_linked=%d, docs_linked=%d",
        dry_run,
        result.entities_created,
        result.bank_txns_linked,
        result.documents_linked,
    )
    return result


@holds(
    "Merging these parties",
    years=lambda conn, target_id, source_id, *a, **k: _payroll_party_among(
        conn, [target_id, source_id]
    ),
)
def merge_entities(
    conn: Connection,
    target_id: int,
    source_id: int,
    *,
    commit: bool = True,
) -> None:
    """Merge source entity into target: move aliases and references, delete source.

    Commits, unless ``commit`` is False: then the merge is one step of a larger
    change that the caller commits, or rolls back, as a whole.
    """
    target = get_entity(conn, target_id)
    source = get_entity(conn, source_id)
    if target is None:
        raise ValidationError(f"Target entity not found: {target_id}")
    if source is None:
        raise ValidationError(f"Source entity not found: {source_id}")
    if target_id == source_id:
        raise ValidationError("Cannot merge entity with itself")

    conn.execute(
        "UPDATE entity_aliases SET entity_id = ? WHERE entity_id = ?",
        (target_id, source_id),
    )
    conn.execute(
        "UPDATE OR IGNORE entity_vat_numbers SET entity_id = ? WHERE entity_id = ?",
        (target_id, source_id),
    )
    conn.execute(
        "DELETE FROM entity_vat_numbers WHERE entity_id = ?",
        (source_id,),
    )
    conn.execute(
        "UPDATE OR IGNORE entity_ibans SET entity_id = ? WHERE entity_id = ?",
        (target_id, source_id),
    )
    conn.execute(
        "DELETE FROM entity_ibans WHERE entity_id = ?",
        (source_id,),
    )
    conn.execute(
        "UPDATE bank_transactions SET entity_id = ? WHERE entity_id = ?",
        (target_id, source_id),
    )
    conn.execute(
        "UPDATE documents SET entity_id = ? WHERE entity_id = ?",
        (target_id, source_id),
    )
    conn.execute(
        "UPDATE counterparty_rules SET entity_id = ? WHERE entity_id = ?",
        (target_id, source_id),
    )
    conn.execute("DELETE FROM entities WHERE id = ?", (source_id,))
    if commit:
        conn.commit()


# ---------------------------------------------------------------------------
# VAT number suggestions from document supplier_vat
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VatSuggestion:
    """A candidate VAT number assignment derived from document supplier_vat fields."""

    entity_id: int
    entity_name: str
    vat_number_canonical: str
    country_code: str | None
    doc_count: int
    already_assigned: bool


@dataclass(frozen=True)
class VatConflict:
    """A VAT number appearing on documents linked to different entities."""

    vat_number_canonical: str
    entities: list[dict]  # [{entity_id, entity_name, doc_count}]


def suggest_vat_numbers(
    conn: Connection,
) -> tuple[list[VatSuggestion], list[VatConflict]]:
    """Analyze documents' supplier_vat to find VAT numbers that map uniquely to entities.

    Returns (suggestions, conflicts):
    - suggestions: entity-VAT pairings where the VAT maps to exactly one entity
    - conflicts: VAT numbers that appear on documents linked to different entities
    """
    from komptine.utils import VatNumber

    rows = conn.execute(
        "SELECT d.supplier_vat, d.entity_id, e.name AS entity_name, COUNT(*) AS doc_count "
        "FROM documents d "
        "JOIN entities e ON e.id = d.entity_id "
        "WHERE d.supplier_vat IS NOT NULL AND d.supplier_vat != '' "
        "AND d.entity_id IS NOT NULL "
        "AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        "GROUP BY d.supplier_vat, d.entity_id "
        "ORDER BY doc_count DESC"
    ).fetchall()

    # Group by canonical VAT → set of entity_ids (to detect conflicts)
    canonical_map: dict[str, list[dict]] = {}
    for row in rows:
        parsed = VatNumber.parse(row["supplier_vat"])
        if parsed is None:
            continue
        canonical = parsed.canonical
        canonical_map.setdefault(canonical, []).append(
            {
                "entity_id": row["entity_id"],
                "entity_name": row["entity_name"],
                "country": parsed.country,
                "doc_count": row["doc_count"],
            }
        )

    # Load already-assigned VAT numbers
    existing_vats = {
        r["vat_number"]
        for r in conn.execute("SELECT vat_number FROM entity_vat_numbers").fetchall()
    }

    suggestions: list[VatSuggestion] = []
    conflicts: list[VatConflict] = []

    for canonical, entries in canonical_map.items():
        if is_own_company_vat(conn, canonical):
            continue

        entity_ids = {e["entity_id"] for e in entries}
        if len(entity_ids) != 1:
            conflicts.append(
                VatConflict(
                    vat_number_canonical=canonical,
                    entities=[
                        {
                            "entity_id": e["entity_id"],
                            "entity_name": e["entity_name"],
                            "doc_count": e["doc_count"],
                        }
                        for e in entries
                    ],
                )
            )
            continue

        entry = entries[0]
        total_docs = sum(e["doc_count"] for e in entries)
        already = canonical in existing_vats

        suggestions.append(
            VatSuggestion(
                entity_id=entry["entity_id"],
                entity_name=entry["entity_name"],
                vat_number_canonical=canonical,
                country_code=entry["country"],
                doc_count=total_docs,
                already_assigned=already,
            )
        )

    suggestions.sort(key=lambda s: (-s.doc_count, s.entity_name))
    conflicts.sort(key=lambda c: c.vat_number_canonical)
    return suggestions, conflicts


def list_with_counts(conn: Connection) -> list[dict]:
    """List entities with aliases, identifiers and linked record counts."""
    rows = conn.execute(
        "SELECT e.id, e.name, e.entity_type, e.category, "
        "  COALESCE(bt.cnt, 0) AS bank_tx_count, "
        "  COALESCE(dc.cnt, 0) AS doc_count "
        "FROM entities e "
        "LEFT JOIN ("
        "  SELECT entity_id, COUNT(*) AS cnt "
        "  FROM bank_transactions WHERE entity_id IS NOT NULL "
        "  GROUP BY entity_id"
        ") bt ON bt.entity_id = e.id "
        "LEFT JOIN ("
        "  SELECT entity_id, COUNT(*) AS cnt "
        "  FROM documents WHERE entity_id IS NOT NULL AND is_void = 0 "
        "  GROUP BY entity_id"
        ") dc ON dc.entity_id = e.id "
        "ORDER BY e.name"
    ).fetchall()

    alias_rows = conn.execute(
        "SELECT entity_id, alias FROM entity_aliases ORDER BY alias"
    ).fetchall()
    aliases_by_entity: dict[int, list[str]] = {}
    for ar in alias_rows:
        aliases_by_entity.setdefault(ar["entity_id"], []).append(ar["alias"])

    vat_rows = conn.execute(
        "SELECT entity_id, vat_number FROM entity_vat_numbers ORDER BY vat_number"
    ).fetchall()
    vats_by_entity: dict[int, list[str]] = {}
    for vr in vat_rows:
        vats_by_entity.setdefault(vr["entity_id"], []).append(vr["vat_number"])

    iban_rows = conn.execute("SELECT entity_id, iban FROM entity_ibans ORDER BY iban").fetchall()
    ibans_by_entity: dict[int, list[str]] = {}
    for ir in iban_rows:
        ibans_by_entity.setdefault(ir["entity_id"], []).append(ir["iban"])

    enriched = []
    for r in rows:
        alias_names = aliases_by_entity.get(r["id"], [])
        vats = vats_by_entity.get(r["id"], [])
        enriched.append(
            {
                "id": r["id"],
                "name": r["name"],
                "entity_type": r["entity_type"],
                "category": r["category"],
                "vat_number": vats[0] if vats else None,
                "vat_numbers": vats,
                "ibans": ibans_by_entity.get(r["id"], []),
                "aliases": alias_names,
                "bank_tx_count": r["bank_tx_count"],
                "doc_count": r["doc_count"],
            }
        )

    return enriched
