"""Canonicalize bare VAT numbers to BE0-prefixed form and dedup.

Migration 044 stripped separators but didn't add the country prefix for
bare numbers (e.g. '123456789' stayed as-is instead of 'BE0123456789').
This caused duplicates when add_vat_number() later inserted the canonical
form for the same entity.

Rules:
- 9-digit bare number  → BE0 + digits  (e.g. 123456789 → BE0123456789)
- 10-digit bare number → BE + digits   (e.g. 1234567890 → BE1234567890)
- Already prefixed     → skip
- After update, dedup: keep lowest id per (entity_id, vat_number)
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
os.environ.setdefault("KOMPTINE_SECRET_KEY", "unused")

from komptine.db import get_connection


def run():
    conn = get_connection()

    rows = conn.execute(
        "SELECT id, entity_id, vat_number, country_code FROM entity_vat_numbers"
    ).fetchall()

    # Build canonical form for each bare number
    bare_to_canonical = {}
    for r in rows:
        vat = r["vat_number"]
        if vat[:1].isalpha():
            continue
        if len(vat) == 9:
            bare_to_canonical[r["id"]] = ("BE0" + vat, r["entity_id"])
        elif len(vat) == 10:
            bare_to_canonical[r["id"]] = ("BE" + vat, r["entity_id"])

    # Find already-canonicalized rows that would collide with our updates.
    # Delete these first (they're duplicates — the bare row has the lower id).
    existing_canonical = {r["vat_number"]: r["id"] for r in rows if r["vat_number"][:1].isalpha()}
    to_delete = []
    for _bare_id, (canonical, _eid) in bare_to_canonical.items():
        if canonical in existing_canonical:
            to_delete.append(existing_canonical[canonical])

    if to_delete:
        placeholders = ",".join("?" for _ in to_delete)
        conn.execute(f"DELETE FROM entity_vat_numbers WHERE id IN ({placeholders})", to_delete)
        conn.commit()
        print(f"Removed {len(to_delete)} duplicate(s) that already had canonical form.")

    # Now update bare numbers to canonical form
    updated = 0
    for bare_id, (canonical, _eid) in bare_to_canonical.items():
        conn.execute(
            "UPDATE entity_vat_numbers SET vat_number = ?, country_code = ? WHERE id = ?",
            (canonical, "BE", bare_id),
        )
        updated += 1
    if updated:
        conn.commit()
        print(f"Canonicalized {updated} VAT numbers.")

    # Verify
    remaining_bare = conn.execute(
        "SELECT COUNT(*) as c FROM entity_vat_numbers "
        "WHERE SUBSTR(vat_number, 1, 1) BETWEEN '0' AND '9'"
    ).fetchone()
    print(f"Remaining bare numbers: {remaining_bare['c']}")


if __name__ == "__main__":
    run()
