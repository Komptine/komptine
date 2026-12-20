"""The vendored Intervat schemas are the official files, byte for byte.

``src/komptine/schemas/intervat/SOURCES.md`` names each schema's source archive and SHA-256.
A schema that changed without a newer official archive must fail here.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

SCHEMAS = Path(__file__).resolve().parents[1] / "src/komptine/schemas/intervat"


def _pinned() -> dict[str, str]:
    """``SOURCES.md``: each schema's file name and SHA-256 (the table's last column)."""
    pinned = {}
    for line in (SCHEMAS / "SOURCES.md").read_text(encoding="utf-8").splitlines():
        match = re.match(r"\| `([^`]+\.xsd)` .*\| `([0-9a-f]{64})` \|$", line)
        if match:
            pinned[match.group(1)] = match.group(2)
    return pinned


def test_every_schema_is_the_official_file():
    pinned = _pinned()
    assert sorted(pinned) == sorted(p.name for p in SCHEMAS.glob("*.xsd"))
    for name, digest in pinned.items():
        assert hashlib.sha256((SCHEMAS / name).read_bytes()).hexdigest() == digest, name
