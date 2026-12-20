"""Rubric 19 « Avance aux associés sur la répartition de l'actif net (-) » as the NBB models it.

Every NBB model reads 19 as a positive amount (met:am1) subtracted inside equity:
10/15 = 10/11 + 12 + 13 + 14 + 15 − 19 (va_03.02.0_0006) and 10/49 = 10/15 + 16 + 17/49
(va_03.02.0_0017). komptine reads 19 as a positive amount beside 10/15: an advance in
debit must not make it negative, drop it from the XBRL and leave the advance in 10/15.
A BNB-filed year keeps the form it was deposited with.

Synthetic company: 10,000 paid in, an advance of 3,000 paid to the shareholders on 19.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from decimal import Decimal

import pytest

from komptine.accounts import BUNDLED_PCMN_CSV, seed_accounts
from komptine.bnb import compute_annual_accounts, write_xbrl
from komptine.journal import JournalEntryLine, create_journal_entry

#: The apport each model books: an NV's capital, an SRL's apport hors capital.
_APPORT = {"kap": "100", "app": "1109"}


def _book(conn, on: str, debit: str, credit: str, amount: str) -> None:
    create_journal_entry(
        conn,
        on,
        "OUV" if on.endswith("-01-01") else "FIN",
        "Synthetic",
        [
            JournalEntryLine(debit, Decimal(amount), Decimal("0")),
            JournalEntryLine(credit, Decimal("0"), Decimal(amount)),
        ],
    )


def _company(conn, legal_form: str) -> None:
    seed_accounts(conn, BUNDLED_PCMN_CSV)
    _book(conn, "2025-01-01", "550", _APPORT[legal_form], "10000")
    _book(conn, "2025-06-30", "19", "550", "3000")
    conn.commit()


def _file_bnb(conn, year: int) -> None:
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (?, '2026-06-30', 'Jean Exemple')",
        (year,),
    )
    conn.commit()


def _passiva(conn, year: int, legal_form: str) -> tuple[dict, dict]:
    data = compute_annual_accounts(
        conn, year, schema="abridged", legal_form=legal_form, fy_start=f"{year}-01-01"
    )
    s = data["sections"]
    return (
        {k: Decimal(v) for k, v in s["3.2"].items()},
        {k: Decimal(v) for k, v in s["3.2_prior"].items()},
    )


def _current_facts(path) -> dict[str, tuple[str, Decimal]]:
    """bas member → (metric, amount) of every period-N balance-sheet fact of the instance."""
    root = ET.parse(path).getroot()
    xn = "{http://www.xbrl.org/2003/instance}"
    dn = "{http://xbrl.org/2006/xbrldi}"
    contexts = {}
    for c in root.findall(f"{xn}context"):
        contexts[c.get("id")] = {
            m.get("dimension").split(":")[-1]: m.text for m in c.iter(f"{dn}explicitMember")
        }
    facts = {}
    for el in root:
        dims = contexts.get(el.get("contextRef"), {})
        metric = el.tag.split("}")[-1]
        if metric in ("am1", "am2") and dims.get("prd") == "prd:m1" and "bas" in dims:
            facts.setdefault(dims["bas"], (metric, Decimal(el.text)))
    return facts


@pytest.mark.parametrize("legal_form", ["kap", "app"])
def test_19_is_shown_positive_and_subtracted_inside_equity(db_conn, legal_form):
    _company(db_conn, legal_form)
    p, _ = _passiva(db_conn, 2025, legal_form)

    assert p["19"] == Decimal("3000.00")
    assert p["10/15"] == Decimal("7000.00")
    assert p["10/49"] == Decimal("7000.00")
    # The NBB's own formulas.
    assert p["10/15"] == p["10/11"] + p["12"] + p["13"] + p["14"] + p["15"] - p["19"]
    assert p["10/49"] == p["10/15"] + p["16"] + p["17/49"]


@pytest.mark.parametrize("legal_form", ["kap", "app"])
def test_the_xbrl_carries_19_and_equity_net_of_it(db_conn, tmp_path, legal_form):
    _company(db_conn, legal_form)
    data = compute_annual_accounts(
        db_conn, 2025, schema="abridged", legal_form=legal_form, fy_start="2025-01-01"
    )
    assert not [w for w in data["warnings"] if "imbalance" in w]
    out = tmp_path / "advance.xbrl"
    write_xbrl(
        data,
        out,
        enterprise_number="0123456749",
        schema="abridged",
        legal_form=legal_form,
        allow_incomplete=True,
    )
    facts = _current_facts(out)

    assert facts["bas:m46"] == ("am1", Decimal("3000.00"))  # 19
    assert facts["bas:m37"][1] == Decimal("7000.00")  # 10/15
    assert facts["bas:m25"][1] == Decimal("7000.00")  # 10/49 = 20/58


def test_a_bnb_filed_year_regenerates_what_it_deposited(db_conn, tmp_path):
    """Filed 2025 was deposited with 19 signed beside 10/15: it stays so, fact for fact."""
    _company(db_conn, "kap")
    _file_bnb(db_conn, 2025)
    p, _ = _passiva(db_conn, 2025, "kap")

    assert p["19"] == Decimal("-3000.00")
    assert p["10/15"] == Decimal("10000.00")
    assert p["10/49"] == Decimal("7000.00")

    data = compute_annual_accounts(
        db_conn, 2025, schema="abridged", legal_form="kap", fy_start="2025-01-01"
    )
    out = tmp_path / "filed.xbrl"
    write_xbrl(data, out, enterprise_number="0123456749", schema="abridged", allow_incomplete=True)
    facts = _current_facts(out)
    assert "bas:m46" not in facts
    assert facts["bas:m37"][1] == Decimal("10000.00")


def test_the_n_minus_1_column_follows_the_filing_of_n_minus_1(db_conn):
    """The prior column reads N-1 the way N-1 was deposited; the year itself follows the NBB."""
    _company(db_conn, "kap")
    p, prior = _passiva(db_conn, 2026, "kap")
    assert (p["19"], prior["19"]) == (Decimal("3000.00"), Decimal("3000.00"))
    assert prior["10/15"] == Decimal("7000.00")

    _file_bnb(db_conn, 2025)
    p, prior = _passiva(db_conn, 2026, "kap")
    assert p["19"] == Decimal("3000.00")
    assert p["10/15"] == Decimal("7000.00")
    assert prior["19"] == Decimal("-3000.00")
    assert prior["10/15"] == Decimal("10000.00")
    assert prior["10/49"] == p["10/49"] == Decimal("7000.00")


def test_without_an_advance_the_sections_do_not_change(db_conn):
    """No 19 balance: the sections are the same, filed or not, and 19 prints «0.00».

    A sign turned by multiplication gives a negative zero, which the iXBRL prints «-0.00».
    """
    seed_accounts(db_conn, BUNDLED_PCMN_CSV)
    _book(db_conn, "2025-01-01", "550", "100", "10000")
    db_conn.commit()

    def sections():
        data = compute_annual_accounts(
            db_conn, 2025, schema="abridged", legal_form="kap", fy_start="2025-01-01"
        )
        return data["sections"]["3.2"], data["sections"]["3.2_prior"]

    unfiled = sections()
    _file_bnb(db_conn, 2025)
    assert sections() == unfiled
    assert unfiled[0]["19"] == unfiled[1]["19"] == "0.00"
    assert unfiled[0]["10/15"] == unfiled[0]["10/49"] == "10000.00"
