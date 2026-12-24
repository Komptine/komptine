"""Section 13 (micro) / 14 (abridged) «Conflits d'intérêts et contrats» reaches the
deposit — text on met:str1 under bas:m109 / part:m7 / typ:m33, which
lives only in the -f model entry point."""

from __future__ import annotations

import xml.etree.ElementTree as ET

from komptine.bnb import (
    compute_annual_accounts,
    conflicts_section_key,
    save_filing_data,
    write_ixbrl,
    write_xbrl,
)
from tests.test_bnb import TestWriteIxbrl

_MET = {"met": "http://www.nbb.be/be/fr/cbso/dict/met"}
_REPORT = (
    "Verslag over een belangenconflict.\n\nOvereenkomst tussen de vennootschap en een bestuurder."
)


def _data(text: str | None) -> dict:
    data = TestWriteIxbrl()._minimal_data()
    if text is not None:
        data["sections"]["conflicts_of_interest"] = {"text": text}
    return data


def test_section_key_follows_the_schema():
    assert conflicts_section_key("micro") == "13"
    assert conflicts_section_key("abridged") == "14"


def test_compute_loads_the_schema_section(db_conn):
    save_filing_data(db_conn, 2025, "13", {"text": _REPORT})
    micro = compute_annual_accounts(db_conn, 2025, schema="micro")
    assert micro["sections"]["conflicts_of_interest"]["text"] == _REPORT
    abridged = compute_annual_accounts(db_conn, 2025, schema="abridged")
    assert abridged["sections"]["conflicts_of_interest"] == {}


def test_xbrl_emits_the_text_on_the_pinned_coordinates(tmp_path):
    out = tmp_path / "c.xbrl"
    write_xbrl(_data(_REPORT), out, language="nl", schema="micro", allow_incomplete=True)
    content = out.read_text(encoding="utf-8")
    root = ET.parse(out).getroot()
    facts = root.findall(".//met:str1", _MET)
    assert [f.text for f in facts] == [_REPORT]  # str1 keeps the paragraphs
    assert "bas:m109" in content and "part:m7" in content and "typ:m33" in content
    assert "mod/m07/m07-f.xsd" in content  # the section exists only in -f


def test_without_text_the_deposit_is_byte_identical(tmp_path):
    for section in (None, "", {"sans_objet": True}):
        data = TestWriteIxbrl()._minimal_data()
        if isinstance(section, dict):
            data["sections"]["conflicts_of_interest"] = section
        elif section == "":
            data["sections"]["conflicts_of_interest"] = {"text": ""}
        out = tmp_path / "none.xbrl"
        write_xbrl(data, out, language="nl", schema="micro", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "bas:m109" not in content, section
        assert "mod/m07/m07-a.xsd" in content, section


def test_ixbrl_renders_the_section_in_the_filing_language(tmp_path):
    out = tmp_path / "c.html"
    write_ixbrl(_data(_REPORT), out, language="fr", schema="micro", allow_incomplete=True)
    content = out.read_text(encoding="utf-8")
    assert "13 — Conflits d&#x27;intérêts et contrats" in content or (
        "13 — Conflits d'intérêts et contrats" in content
    )
    assert 'name="met:str1"' in content
    assert "bas:m109" in content
    assert "m07-f.xsd" in content
    write_ixbrl(_data(_REPORT), out, language="nl", schema="abridged", allow_incomplete=True)
    content = out.read_text(encoding="utf-8")
    assert "14 — Belangenconflicten en overeenkomsten" in content
    assert "m01-f.xsd" in content
