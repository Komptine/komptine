"""The BizTax fill sheet: the return on the official 275.1.A / 275U codes.

The sheet computes no tax figure of its own — every amount comes from
``compute_tax_return`` — so these tests pin the MAPPING: which figure lands on
which official code, that the codes tie to each other the way the form's own
arithmetic does, and that what cannot be mapped is reported, never guessed.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal

import pytest
from click.testing import CliRunner

from komptine.accounts import add_account
from komptine.biztax import compute_tax_return, save_biztax_filing_data
from komptine.biztax_fillsheet import biztax_amount, compute_fill_sheet, fill_sheet_text
from komptine.fx import set_rate
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.positions import create_closure, create_position

ZERO = Decimal("0")


def _je(conn, date, journal, lines):
    return create_journal_entry(conn, date, journal, "t", lines)


def _line(account, debit="0", credit="0", currency=None):
    if currency is None:
        return JournalEntryLine(account, Decimal(debit), Decimal(credit))
    amount = Decimal(debit) if Decimal(debit) else Decimal(credit)
    return JournalEntryLine(
        account,
        Decimal(debit),
        Decimal(credit),
        original_currency=currency,
        original_amount=amount,
    )


@pytest.fixture
def profit_db(db_conn):
    """A profitable 2025: sale 20000, maintenance 5000, restaurant 1000
    (310 DNA), legal reserve 5000 → 7000, carried-forward profit 35000."""
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("130", "Réserve légale", "equity"),
        ("140", "Bénéfice reporté", "equity"),
        ("550", "Banque", "asset"),
        ("6110", "Entretien", "expense"),
        ("6130", "Frais de restaurant", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(db_conn, code, label, kind)
    _je(
        db_conn,
        "2025-01-01",
        "OUV",
        [
            _line("550", debit="50000"),
            _line("130", credit="5000"),
            _line("140", credit="35000"),
            _line("100", credit="10000"),
        ],
    )
    _je(db_conn, "2025-03-15", "VEN", [_line("550", debit="20000"), _line("700", credit="20000")])
    _je(db_conn, "2025-04-01", "ACH", [_line("6110", debit="5000"), _line("550", credit="5000")])
    _je(db_conn, "2025-06-15", "ACH", [_line("6130", debit="1000"), _line("550", credit="1000")])
    _je(db_conn, "2025-12-31", "OD", [_line("140", debit="2000"), _line("130", credit="2000")])
    db_conn.commit()
    return db_conn


def test_turnover_is_all_normal_income_when_70_is_under_half(db_conn):
    """Art. 1:24 CSA: a company whose income is mostly rents booked in 74
    declares its operating + financial income (70 to 75) as « chiffre
    d'affaires », never the non-recurring income (76). Here: 2000,00 in 70,
    25000,00 of rents."""
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("550", "Banque", "asset"),
        ("703", "Ventes de services", "income"),
        ("7440", "Loyers perçus", "income"),
        ("763", "Plus-values sur réalisation d'actifs immobilisés", "income"),
    ):
        add_account(db_conn, code, label, kind)
    _je(db_conn, "2025-01-01", "OUV", [_line("550", debit="1000"), _line("100", credit="1000")])
    _je(
        db_conn,
        "2025-02-01",
        "VEN",
        [_line("550", debit="2000"), _line("703", credit="2000")],
    )
    _je(
        db_conn,
        "2025-03-01",
        "OD",
        [_line("550", debit="25000"), _line("7440", credit="25000")],
    )
    _je(db_conn, "2025-04-01", "OD", [_line("550", debit="5000"), _line("763", credit="5000")])
    db_conn.commit()

    line = compute_fill_sheet(db_conn, 2025).line("1873")
    assert line.amount == Decimal("27000.00")
    assert "1:24" in line.source


def test_1874_is_the_filed_balance_sheet_total_not_the_netted_one(db_conn):
    """A receivable account in credit is a debt: the deposit grosses it up to
    the liabilities (non-compensation), so the « total du bilan » is the
    presented one, larger than the netted one by that credit."""
    from komptine.reports import balance_sheet

    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("550", "Banque", "asset"),
        ("416", "Créances diverses", "asset"),
    ):
        add_account(db_conn, code, label, kind)
    _je(db_conn, "2025-01-01", "OUV", [_line("550", debit="1000"), _line("100", credit="1000")])
    _je(db_conn, "2025-03-01", "OD", [_line("550", debit="500"), _line("416", credit="500")])
    db_conn.commit()

    assert balance_sheet(db_conn, "2025-12-31").total_assets == Decimal("1000.00")  # netted
    assert compute_fill_sheet(db_conn, 2025).line("1874").amount == Decimal("1500.00")


def test_a_profit_year_never_prints_minus_zero(profit_db):
    """No loss: the N codes read « 0,00 », not « -0,00 »."""
    sheet = compute_fill_sheet(profit_db, 2025)
    assert sheet.line("1722").amount_text == "0,00"
    assert sheet.line("1730").amount_text == "0,00"


def test_amount_is_in_the_websites_format():
    """Decimal comma, two decimals, no thousands separator, leading minus."""
    assert biztax_amount(Decimal("1234.5")) == "1234,50"
    assert biztax_amount(Decimal("-123456.78")) == "-123456,78"
    assert biztax_amount(Decimal("0")) == "0,00"
    assert biztax_amount(Decimal("1234567.894")) == "1234567,89"


def test_the_codes_tie_like_the_forms_own_arithmetic(profit_db):
    tr = compute_tax_return(profit_db, 2025)
    sheet = compute_fill_sheet(profit_db, 2025)
    net = tr.cadre_i.result_of_period

    reserve = sheet.line("1005")
    assert (reserve.start, reserve.amount) == (Decimal("5000.00"), Decimal("7000.00"))
    carried = sheet.line("1008")
    assert carried.start == Decimal("35000.00")
    assert carried.amount == Decimal("35000.00") + net - Decimal("2000")
    assert sheet.line("1080").amount == net

    assert sheet.line("1208").amount == Decimal("310.00")
    assert sheet.line("1240").amount == tr.cadre_iii.total_dna
    # The tax provision is DNA too — on 1201, never on komptine's old "1301".
    assert sheet.line("1201").amount == tr.cadre_iii.tax_provision_dna

    # 1410 = 1080 + 1240 + 1320 (no dividends) = pre-tax result + non-tax DNA.
    assert sheet.line("1410").amount == sheet.line("1080").amount + sheet.line("1240").amount
    assert sheet.line("1410").amount == Decimal("14310.00")
    assert sheet.line("1460").amount == tr.fiscal_tax.taxable_base
    assert sheet.line("1873").amount == Decimal("20000.00")
    assert sheet.blockers == ()

    # komptine's internal Cadre numbers never reach the sheet.
    with pytest.raises(KeyError, match="1060"):
        sheet.line("1060")
    with pytest.raises(KeyError, match="1301"):
        sheet.line("1301")


def test_a_6404_line_without_write_off_detail_goes_to_1239_and_says_so(profit_db):
    """Hand-booked, it has no per-document nature to split on."""
    add_account(profit_db, "6404", "TVA irrécupérable non admise (DNA)", "expense")
    _je(profit_db, "2025-07-01", "OD", [_line("6404", debit="53.18"), _line("550", credit="53.18")])
    profit_db.commit()

    sheet = compute_fill_sheet(profit_db, 2025)
    assert sheet.line("1239").amount == Decimal("53.18")
    assert any("6404" in n for n in sheet.notes)


def test_the_write_off_dna_follows_the_nature_of_each_piece(profit_db):
    """Lost VAT on a fuel bill is a car cost (1205); a pièce with no booked
    nature went to DNA in full by prudence and stays on 1239, named."""
    import json

    add_account(profit_db, "6404", "TVA irrécupérable non admise (DNA)", "expense")
    eid = _je(profit_db, "2025-12-31", "OD", [_line("6404", debit="60"), _line("550", credit="60")])
    breakdown = [
        {
            "document_id": "a" * 32,
            "vat": "80.00",
            "accounts": ["6140"],
            "rate": "0.5000",
            "deductible": "40.00",
            "dna": "40.00",
            "resolved": True,
        },
        {
            "document_id": "b" * 32,
            "vat": "10.00",
            "accounts": ["6120"],
            "rate": "1.0000",
            "deductible": "10.00",
            "dna": "0.00",
            "resolved": True,
        },
        {
            "document_id": "c" * 32,
            "vat": "20.00",
            "accounts": [],
            "rate": "0",
            "deductible": "0.00",
            "dna": "20.00",
            "resolved": False,
        },
    ]
    profit_db.execute(
        "INSERT INTO vat_write_offs (expiry_year, amount, deductible_amount, dna_amount, "
        "document_count, breakdown_json, entry_id, basis, created_by) "
        "VALUES (2025, '110.00', '50.00', '60.00', 3, ?, ?, 'test', 'test')",
        (json.dumps(breakdown), eid),
    )
    profit_db.commit()

    sheet = compute_fill_sheet(profit_db, 2025)
    assert sheet.line("1205").amount == Decimal("40.00")
    assert sheet.line("1239").amount == Decimal("20.00")
    assert any("cccccccc" in n and "prudence" in n for n in sheet.notes)
    assert sheet.line("1240").amount == compute_tax_return(profit_db, 2025).cadre_iii.total_dna


def test_fines_go_on_1203_whichever_fines_account_carries_them(profit_db):
    """6430 (ordinary fines), 6640 (non-recurring ones) and 658x are the fines
    prefixes of vat.DNA_INCOME_DEDUCTIBILITY: all three are art. 53, 6°, so
    all three are declared on 1203 — none falls to 1239 with a note."""
    for code, label in (
        ("6430", "Amendes et pénalités"),
        ("6640", "Amendes et pénalités non récurrentes"),
        ("6580", "Amendes"),
    ):
        add_account(profit_db, code, label, "expense")
    _je(profit_db, "2025-05-01", "OD", [_line("6430", debit="100"), _line("550", credit="100")])
    _je(profit_db, "2025-06-01", "OD", [_line("6640", debit="200"), _line("550", credit="200")])
    _je(profit_db, "2025-07-01", "OD", [_line("6580", debit="300"), _line("550", credit="300")])
    profit_db.commit()

    sheet = compute_fill_sheet(profit_db, 2025)
    assert sheet.line("1203").amount == Decimal("600.00")
    with pytest.raises(KeyError, match="1239"):
        sheet.line("1239")
    assert not any(code in n for n in sheet.notes for code in ("6430", "6640", "6580"))


def test_a_loss_on_the_disposal_of_a_fixed_asset_is_no_fine(profit_db):
    """663 is the legal chart's « moins-values sur réalisation d'actifs immobilisés »: an
    earlier chart kept fines there, and a disposal loss booked on it was added back whole."""
    from komptine.vat import resolve_income_deductibility

    assert resolve_income_deductibility("663") == Decimal("1")
    assert resolve_income_deductibility("6630") == Decimal("1")
    add_account(profit_db, "6630", "Moins-values sur réalisation d'immobilisations", "expense")
    _je(profit_db, "2025-06-01", "OD", [_line("6630", debit="200"), _line("550", credit="200")])
    profit_db.commit()

    sheet = compute_fill_sheet(profit_db, 2025)
    with pytest.raises(KeyError, match="1203"):
        sheet.line("1203")


def test_a_book_that_kept_its_fines_on_663_keeps_them_non_deductible(profit_db):
    """Migration 501: the earlier label on 663 and a posting mean fines were booked there.
    Each posted account gets an override at 0 %, so no figure of that book moves."""
    from komptine.db import shipped_path
    from komptine.vat import load_income_deductibility_overrides, resolve_income_deductibility

    migration = (shipped_path("migrations") / "501_fines_on_the_former_663.sql").read_text(
        encoding="utf-8"
    )
    add_account(profit_db, "663", "Pénalités et amendes exceptionnelles", "expense")
    profit_db.executescript(migration)
    assert load_income_deductibility_overrides(profit_db) == {}  # nothing posted: nothing kept

    _je(profit_db, "2025-06-01", "OD", [_line("663", debit="200"), _line("550", credit="200")])
    profit_db.commit()
    profit_db.executescript(migration)
    profit_db.executescript(migration)  # running it again changes nothing
    overrides = load_income_deductibility_overrides(profit_db)
    assert overrides == {"663": Decimal("0")}
    assert resolve_income_deductibility("663", overrides) == Decimal("0")
    assert compute_fill_sheet(profit_db, 2025).line("1203").amount == Decimal("200.00")


def test_a_book_on_the_legal_chart_gets_no_override(profit_db):
    from komptine.db import shipped_path
    from komptine.vat import load_income_deductibility_overrides

    migration = (shipped_path("migrations") / "501_fines_on_the_former_663.sql").read_text(
        encoding="utf-8"
    )
    add_account(profit_db, "663", "Moins-values sur réalisation d'actifs immobilisés", "expense")
    _je(profit_db, "2025-06-01", "OD", [_line("663", debit="200"), _line("550", credit="200")])
    profit_db.commit()
    profit_db.executescript(migration)
    assert load_income_deductibility_overrides(profit_db) == {}


def test_every_seeded_fines_account_is_added_back_on_1203():
    """The bundled chart and the two DNA tables must agree: an account the
    seed labels as a fine is 0 % deductible and declared on 1203: one missing
    from both tables would let a fine reduce the taxable base."""
    import csv
    import re
    from pathlib import Path

    from komptine.biztax_fillsheet import _dna_code
    from komptine.vat import resolve_income_deductibility

    csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
    with open(csv_path, encoding="utf-8", newline="") as f:
        fines = [
            row["code"]
            for row in csv.DictReader(f)
            if row["account_type"] == "expense" and re.search(r"amende|pénalit", row["label"], re.I)
        ]
    assert {"6430", "6640"} <= set(fines)
    assert "663" not in fines
    for code in fines:
        assert resolve_income_deductibility(code) == ZERO, code
        assert _dna_code(code, set()) == "1203", code


def test_an_immunised_reserve_is_never_mapped_silently(profit_db):
    add_account(profit_db, "132", "Réserves immunisées", "equity")
    _je(profit_db, "2025-12-31", "OD", [_line("140", debit="1000"), _line("132", credit="1000")])
    profit_db.commit()

    sheet = compute_fill_sheet(profit_db, 2025)
    assert any("132" in b for b in sheet.blockers)


def test_declared_dividends_block_the_sheet(profit_db):
    save_biztax_filing_data(profit_db, 2025, "IV", {"dividends": "1000"})
    profit_db.commit()

    sheet = compute_fill_sheet(profit_db, 2025)
    assert any("1301" in b for b in sheet.blockers)


def test_a_loss_year_feeds_the_carryforward(db_conn):
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("141", "Perte reportée", "equity"),
        ("550", "Banque", "asset"),
        ("6110", "Entretien", "expense"),
    ):
        add_account(db_conn, code, label, kind)
    _je(
        db_conn,
        "2025-01-01",
        "OUV",
        [
            _line("550", debit="70000"),
            _line("141", debit="30000"),
            _line("100", credit="100000"),
        ],
    )
    _je(db_conn, "2025-04-01", "ACH", [_line("6110", debit="5000"), _line("550", credit="5000")])
    db_conn.commit()

    sheet = compute_fill_sheet(db_conn, 2025)
    assert sheet.line("1410").amount == Decimal("-5000.00")
    # The form marks 1721 / 1722 / 1730 N (-): losses are typed negative.
    assert sheet.line("1721").amount == Decimal("-30000.00")
    assert sheet.line("1722").amount == Decimal("-5000.00")
    assert sheet.line("1730").amount == Decimal("-35000.00")
    assert sheet.line("1730").amount_text == "-35000,00"
    # BizTax f-rcorp-2911: 1722 must equal the negative part of 1490 (which it
    # derives from the TYPED 1431, « Belge » column) — an empty 1431 fails it.
    assert sheet.line("1431").computed is False
    assert sheet.line("1490").amount == sheet.line("1431").amount == Decimal("-5000.00")
    assert sheet.line("1722").amount == min(sheet.line("1490").amount, ZERO)
    assert sheet.line("1436").amount == ZERO
    assert sheet.line("1460").amount == ZERO


# ---------------------------------------------------------------------------
# Foreign-currency results
# ---------------------------------------------------------------------------


def _fx_accounts(conn):
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("550", "Banque", "asset"),
        ("651", "Réductions de valeur sur placements", "expense"),
        ("655", "Écarts de conversion des devises", "expense"),
        ("755", "Écarts de conversion des devises", "income"),
        ("7562", "Reprises de réductions de valeur", "income"),
    ):
        add_account(conn, code, label, kind)
    _je(conn, "2025-01-01", "OUV", [_line("550", debit="100000"), _line("100", credit="100000")])


def test_an_unrealised_fx_loss_on_a_monetary_item_is_in_the_result(db_conn):
    """A USD receivable converted at the closing rate: the loss is inside the
    result (hence deducted), reported as monetary, and blocks nothing."""
    _fx_accounts(db_conn)
    add_account(db_conn, "4162", "Créance USD", "asset")
    set_rate(db_conn, "USD", "EUR", "2024-12-31", Decimal("0.90"), "test")
    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.85"), "test")
    eid = _je(
        db_conn,
        "2025-06-01",
        "OD",
        [
            _line("4162", debit="1000", currency="USD"),
            _line("550", credit="900"),
        ],
    )
    create_position(
        db_conn,
        "4162",
        "USD",
        "2025-06-01",
        Decimal("1000"),
        Decimal("0.90"),
        "mark_to_market",
        journal_entry_id=eid,
    )
    db_conn.commit()

    sheet = compute_fill_sheet(db_conn, 2025)
    (monetary,) = sheet.fx
    assert monetary.accounts == "655"
    assert monetary.effect == Decimal("-50.00")
    assert "monétaires" in monetary.label
    assert sheet.line("1410").amount == Decimal("-50.00")
    assert sheet.blockers == ()


def test_an_impairment_on_a_non_monetary_item_must_be_decided(db_conn):
    """LCM on BTC: whether the write-down is deductible or a taxable reserve
    (1020) is a decision, so the sheet refuses to pass it silently."""
    _fx_accounts(db_conn)
    add_account(db_conn, "5101", "Crypto-actifs", "asset")
    db_conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('non_monetary_currencies', '[\"BTC\"]')"
    )
    set_rate(db_conn, "BTC", "EUR", "2024-12-31", Decimal("50000"), "test")
    set_rate(db_conn, "BTC", "EUR", "2025-12-31", Decimal("40000"), "test")
    eid = _je(
        db_conn,
        "2025-03-01",
        "OD",
        [
            _line("5101", debit="1", currency="BTC"),
            _line("550", credit="50000"),
        ],
    )
    create_position(
        db_conn,
        "5101",
        "BTC",
        "2025-03-01",
        Decimal("1"),
        Decimal("50000"),
        "impairment_only",
        journal_entry_id=eid,
    )
    db_conn.commit()

    sheet = compute_fill_sheet(db_conn, 2025)
    impairment = [c for c in sheet.fx if "Réductions de valeur" in c.label]
    assert impairment and impairment[0].effect == Decimal("-10000.00")
    assert any("1020" in b for b in sheet.blockers)


def test_a_foreign_currency_dna_line_is_valued_at_its_anchor_not_its_native_amount(db_conn):
    """A GBP restaurant bill: the DNA add-back must use the same EUR value as
    the P&L, never the 100 GBP read as 100 euros."""
    from komptine.reports import dna_report, profit_and_loss

    _fx_accounts(db_conn)
    add_account(db_conn, "5501", "Banque GBP", "asset")
    add_account(db_conn, "6130", "Frais de restaurant", "expense")
    set_rate(db_conn, "GBP", "EUR", "2024-12-31", Decimal("1.15"), "test")
    set_rate(db_conn, "GBP", "EUR", "2025-12-31", Decimal("1.115"), "test")
    fund = _je(
        db_conn,
        "2025-01-05",
        "OD",
        [
            _line("5501", debit="10000", currency="GBP"),
            _line("550", credit="11500"),
        ],
    )
    pid = create_position(
        db_conn,
        "5501",
        "GBP",
        "2025-01-05",
        Decimal("10000"),
        Decimal("1.15"),
        "mark_to_market",
        journal_entry_id=fund,
    )
    spend = _je(
        db_conn,
        "2025-05-01",
        "FIN",
        [
            _line("6130", debit="100", currency="GBP"),
            _line("5501", credit="100", currency="GBP"),
        ],
    )
    create_closure(db_conn, pid, "2025-05-01", Decimal("100"), journal_entry_id=spend)
    db_conn.commit()

    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    pnl_6130 = next(r.amount for r in pnl.rows if r.account_code == "6130")
    dna_6130 = next(r for r in dna_report(db_conn, 2025).rows if r.account_code == "6130")
    assert pnl_6130 != Decimal("100")
    assert dna_6130.expense_amount == pnl_6130
    assert compute_fill_sheet(db_conn, 2025).line("1208").amount == dna_6130.non_deductible_amount


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def test_text_rendering_carries_the_websites_format(profit_db):
    text = fill_sheet_text(compute_fill_sheet(profit_db, 2025))
    assert "20000,00" in text
    assert "20.000" not in text and "20,000.00" not in text
    assert "1437" in text


def test_json_amounts_are_strings_in_the_websites_format(profit_db):
    data = compute_fill_sheet(profit_db, 2025).as_dict()
    lines = {line["code"]: line for s in data["sections"] for line in s["lines"]}
    assert lines["1005"]["start"] == "5000,00"
    assert lines["1005"]["amount"] == "7000,00"
    assert lines["1240"]["computed"] is True


@pytest.fixture
def cli_db(tmp_path, monkeypatch):
    """File-backed SQLite DB reachable through the CLI's get_connection."""
    from komptine.db import init_db

    db_file = tmp_path / "cli.db"

    def _connect(*_args, **_kwargs):
        c = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c

    seed = _connect()
    init_db(seed)
    add_account(seed, "100", "Capital", "equity")
    add_account(seed, "550", "Banque", "asset")
    add_account(seed, "700", "Ventes", "income")
    _je(seed, "2025-01-01", "OUV", [_line("550", debit="1000"), _line("100", credit="1000")])
    _je(seed, "2025-03-01", "VEN", [_line("550", debit="1234.5"), _line("700", credit="1234.5")])
    seed.commit()
    seed.close()
    monkeypatch.setattr("komptine.cli.get_connection", _connect)
    return _connect


def test_cli_prints_the_sheet(cli_db):
    from komptine.cli import main

    result = CliRunner().invoke(main, ["export", "biztax-fill-sheet", "--year", "2025"])
    assert result.exit_code == 0, result.output
    assert "1873" in result.output and "1234,50" in result.output

    result = CliRunner().invoke(main, ["export", "biztax-fill-sheet", "--year", "2025", "--json"])
    assert result.exit_code == 0, result.output
    assert '"assessment_year": 2026' in result.output
