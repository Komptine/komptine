"""Write-downs and losses by asset: shares (1217 / 1052), bonds (1020), receivables.

Art. 198 §1 7° CIR92: a write-down or a realised loss on shares is never
deductible — DNA code 1217, its later reversal a 1052 question komptine cannot
settle. Art. 22 §1 1° AR/CIR92: a write-down on bonds is never exempt — the
taxed reserve 1020, whose change enters the base. A write-down on a receivable
is exempt only under art. 48 CIR92 — a judgement, so a blocker. A return filed
before the rule keeps its old figures, one filed after keeps the rule; a
company with no such movement computes exactly as before.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.biztax import compute_tax_return
from komptine.biztax_fillsheet import compute_fill_sheet, fill_sheet_text
from komptine.fx import set_rate
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.positions import create_position
from komptine.reports import dna_report, profit_and_loss

ZERO = Decimal("0")


def _je(conn, date, journal, *lines):
    return create_journal_entry(conn, date, journal, "t", list(lines))


def _l(account, debit="0", credit="0", currency=None):
    if currency is None:
        return JournalEntryLine(account, Decimal(debit), Decimal(credit))
    amount = Decimal(debit) if Decimal(debit) else Decimal(credit)
    return JournalEntryLine(
        account, Decimal(debit), Decimal(credit), original_currency=currency, original_amount=amount
    )


def _accounts(conn, *specs):
    for code, label, kind in specs:
        add_account(conn, code, label, kind)


@pytest.fixture
def books(db_conn):
    """Alpha NV: opened 2024 with 100.000 cash, sells 20.000 a year."""
    _accounts(
        db_conn,
        ("100", "Capital", "equity"),
        ("140", "Bénéfice reporté", "equity"),
        ("550", "Banque", "asset"),
        ("700", "Ventes", "income"),
        ("2800", "Participations dans des entreprises liées - valeur d'acquisition", "asset"),
        ("2809", "Participations dans des entreprises liées - réductions de valeur", "asset"),
        ("660", "Amortissements et réductions de valeur exceptionnels", "expense"),
        ("661", "Moins-values sur réalisations d'immobilisations", "expense"),
        ("6631", "Moins-values sur réalisation d'immobilisations financières", "expense"),
        ("760", "Reprises d'amortissements et de réductions de valeur", "income"),
    )
    _je(db_conn, "2024-01-01", "OUV", _l("550", debit="100000"), _l("100", credit="100000"))
    for year in (2024, 2025):
        _je(db_conn, f"{year}-03-01", "VEN", _l("550", debit="20000"), _l("700", credit="20000"))
    db_conn.commit()
    return db_conn


def _buy_participation(conn, date="2025-02-01", cost="10000"):
    _je(conn, date, "OD", _l("2800", debit=cost), _l("550", credit=cost))


#: ISoc returns filed the day before the rule took effect, and on that very day
#: (timestamps as ``year_close.mark_biztax_filed`` records them).
FILED_BEFORE_RULE = "2026-10-29T16:45:00+00:00"
FILED_WITH_RULE = "2026-10-30T08:00:00+00:00"


def _file(conn, year, *, biztax_filed_at: str | None):
    """The BNB deposit of ``year``, and its ISoc return when ``biztax_filed_at`` is set."""
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, biztax_filed_at) VALUES (?, ?, ?)",
        (year, f"{year + 1}-06-30", biztax_filed_at),
    )
    conn.commit()


def _fx_accounts(conn):
    _accounts(
        conn,
        ("651", "Réductions de valeur sur actifs circulants", "expense"),
        ("655", "Écarts de conversion des devises", "expense"),
        ("755", "Écarts de conversion des devises", "income"),
        ("7562", "Reprises de réductions de valeur sur actifs circulants", "income"),
    )


def _share_row(tax_return):
    rows = [r for r in tax_return.cadre_iii.rows if r.biztax_code == "1217"]
    assert len(rows) <= 1
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Shares — 1217
# ---------------------------------------------------------------------------


def test_a_write_down_on_2809_is_added_back_on_1217_and_the_base_rises(books):
    _buy_participation(books)
    _je(books, "2025-12-31", "OD", _l("660", debit="4000"), _l("2809", credit="4000"))
    books.commit()

    tr = compute_tax_return(books, 2025)
    fiscal = tr.fiscal_tax
    assert fiscal.pretax_result == Decimal("16000.00")
    assert fiscal.non_tax_dna == Decimal("4000.00")
    assert fiscal.taxable_base == fiscal.pretax_result + Decimal("4000")
    row = _share_row(tr)
    assert row.non_deductible_amount == Decimal("4000.00")
    assert "actions ou parts" in row.account_label
    assert tr.cadre_iii.share_losses_dna == Decimal("4000.00")
    assert tr.cross_check_ok and not [w for w in tr.warnings if "differs" in w]

    sheet = compute_fill_sheet(books, 2025)
    line = sheet.line("1217")
    assert line.amount == Decimal("4000.00")
    assert "2809 : 4000,00" in line.source
    assert "partage total de l'avoir social" in line.source
    # The form's own arithmetic still ties: 1410 = 1080 + 1240.
    assert sheet.line("1410").amount == sheet.line("1080").amount + sheet.line("1240").amount
    assert sheet.blockers == ()


def test_a_realised_loss_on_a_share_sale_is_added_back_on_1217(books):
    _buy_participation(books)
    _je(
        books,
        "2025-06-01",
        "OD",
        _l("550", debit="7000"),
        _l("661", debit="3000"),
        _l("2800", credit="10000"),
    )
    books.commit()

    tr = compute_tax_return(books, 2025)
    assert _share_row(tr).non_deductible_amount == Decimal("3000.00")
    assert tr.fiscal_tax.taxable_base == Decimal("20000.00")  # 17.000 result + 3.000

    line = compute_fill_sheet(books, 2025).line("1217")
    assert line.amount == Decimal("3000.00")
    assert "(661) : 3000,00" in line.source


def test_the_legal_charts_loss_account_is_read_too(books):
    """6631, « moins-values sur réalisation d'immobilisations financières » of the legal
    chart: the loss on a share sale booked there is added back like one on 661."""
    _buy_participation(books)
    _je(
        books,
        "2025-06-01",
        "OD",
        _l("550", debit="7000"),
        _l("6631", debit="3000"),
        _l("2800", credit="10000"),
    )
    books.commit()

    tr = compute_tax_return(books, 2025)
    assert _share_row(tr).non_deductible_amount == Decimal("3000.00")
    line = compute_fill_sheet(books, 2025).line("1217")
    assert line.amount == Decimal("3000.00")
    assert "(6631) : 3000,00" in line.source


def test_a_write_down_that_leaves_with_its_shares_is_not_a_reversal(books):
    """Sold after a write-down: the 2809 debit at disposal is no reprise (no
    1052), and only the loss left on 661 is added back."""
    _buy_participation(books, date="2024-02-01")
    _je(books, "2024-12-31", "OD", _l("660", debit="4000"), _l("2809", credit="4000"))
    _je(
        books,
        "2025-06-01",
        "OD",
        _l("550", debit="5000"),
        _l("2809", debit="4000"),
        _l("661", debit="1000"),
        _l("2800", credit="10000"),
    )
    books.commit()

    assert compute_fill_sheet(books, 2024).line("1217").amount == Decimal("4000.00")
    sheet = compute_fill_sheet(books, 2025)
    assert sheet.line("1217").amount == Decimal("1000.00")
    assert sheet.blockers == ()


def test_a_reversal_on_2809_is_the_1052_blocker(books):
    _buy_participation(books, date="2024-02-01")
    _je(books, "2024-12-31", "OD", _l("660", debit="4000"), _l("2809", credit="4000"))
    _je(books, "2025-12-31", "OD", _l("2809", debit="1500"), _l("760", credit="1500"))
    books.commit()

    sheet = compute_fill_sheet(books, 2025)
    (blocker,) = sheet.blockers
    assert "1052" in blocker and "2809 : 1500,00" in blocker
    with pytest.raises(KeyError, match="1217"):
        sheet.line("1217")
    # The reversal stays in the result, taxed, until the filer decides.
    fiscal = compute_tax_return(books, 2025).fiscal_tax
    assert fiscal.taxable_base == fiscal.pretax_result == Decimal("21500.00")


def _foreign_participation(conn) -> int:
    """A participation bought for 10.000 CHF at 0,95, carried at the lower of
    cost or market: 0,85 at the end of 2025, 0,90 at the end of 2026."""
    _fx_accounts(conn)
    add_account(conn, "280000", "Participations - valeur d'acquisition (CHF)", "asset")
    for date, rate in (("2024-12-31", "0.95"), ("2025-12-31", "0.85"), ("2026-12-31", "0.90")):
        set_rate(conn, "CHF", "EUR", date, Decimal(rate), "test")
    eid = _je(
        conn,
        "2025-03-01",
        "OD",
        _l("280000", debit="10000", currency="CHF"),
        _l("550", credit="9500"),
    )
    pid = create_position(
        conn,
        "280000",
        "CHF",
        "2025-03-01",
        Decimal("10000"),
        Decimal("0.95"),
        "impairment_only",
        journal_entry_id=eid,
    )
    conn.commit()
    return pid


def test_a_foreign_currency_share_position_impairment_goes_to_1217_not_the_generic_blocker(books):
    """A participation held in CHF, carried at the lower of cost or market:
    its write-down is on shares whatever the currency — 1217, not « à trancher »."""
    pid = _foreign_participation(books)

    tr = compute_tax_return(books, 2025)
    assert _share_row(tr).non_deductible_amount == Decimal("1000.00")
    assert tr.fiscal_tax.taxable_base == tr.fiscal_tax.pretax_result + Decimal("1000")

    sheet = compute_fill_sheet(books, 2025)
    assert f"position #{pid} (651) : 1000,00" in sheet.line("1217").source
    assert not any("postes non monétaires" in b for b in sheet.blockers)
    (shares,) = [c for c in sheet.fx if "actions ou parts" in c.label]
    assert shares.accounts == "651" and shares.effect == Decimal("-1000.00")
    assert not any("non monétaires (évaluation" in c.label for c in sheet.fx)


def test_a_share_position_recovery_is_the_1052_blocker(books):
    """The franc recovers in 2026: the read-time reprise (7562) is in the
    result, and whether 1052 neutralises it is the filer's call."""
    pid = _foreign_participation(books)
    _je(books, "2026-03-01", "VEN", _l("550", debit="20000"), _l("700", credit="20000"))
    books.commit()

    sheet = compute_fill_sheet(books, 2026)
    with pytest.raises(KeyError, match="1217"):
        sheet.line("1217")
    (blocker,) = sheet.blockers
    assert "1052" in blocker and f"position #{pid} (7562) : 500,00" in blocker
    fiscal = compute_tax_return(books, 2026).fiscal_tax
    assert fiscal.taxable_base == fiscal.pretax_result == Decimal("20500.00")


def test_a_share_position_sold_at_a_loss_goes_to_1217(books):
    """Shares held as a non-monetary « currency » of the register, on 284:
    the realisation the register reads at closure (652) is a loss on shares."""
    from komptine.positions import create_closure

    _fx_accounts(books)
    _accounts(
        books,
        ("284000", "Autres actions et parts", "asset"),
        ("652", "Moins-values sur réalisations d'actifs circulants", "expense"),
        ("752", "Plus-values sur réalisations d'actifs circulants", "income"),
    )
    books.execute(
        "INSERT INTO company_info (key, value) VALUES ('non_monetary_currencies', '[\"XYZ\"]')"
    )
    set_rate(books, "XYZ", "EUR", "2024-12-31", Decimal("50"), "test")
    set_rate(books, "XYZ", "EUR", "2025-12-31", Decimal("40"), "test")
    buy = _je(
        books,
        "2025-02-01",
        "OD",
        _l("284000", debit="100", currency="XYZ"),
        _l("550", credit="5000"),
    )
    pid = create_position(
        books,
        "284000",
        "XYZ",
        "2025-02-01",
        Decimal("100"),
        Decimal("50"),
        "frozen",
        journal_entry_id=buy,
    )
    sale = _je(
        books,
        "2025-06-01",
        "OD",
        _l("550", debit="4000"),
        _l("284000", credit="100", currency="XYZ"),
    )
    create_closure(books, pid, "2025-06-01", Decimal("100"), journal_entry_id=sale)
    books.commit()

    tr = compute_tax_return(books, 2025)
    assert _share_row(tr).non_deductible_amount == Decimal("1000.00")
    assert tr.fiscal_tax.taxable_base == Decimal("20000.00")  # 19.000 result + 1.000
    sheet = compute_fill_sheet(books, 2025)
    assert f"position #{pid} (652) : 1000,00" in sheet.line("1217").source
    (shares,) = [c for c in sheet.fx if "actions ou parts" in c.label]
    assert shares.accounts == "652"
    assert not any("réalisées sur postes non monétaires" in c.label for c in sheet.fx)


def test_an_eth_position_impairment_keeps_the_generic_blocker(books):
    """A crypto-asset trading pool kept under 51 is no share account: its
    write-down stays « à trancher » (deductible, or taxed reserve 1020)."""
    _fx_accounts(books)
    add_account(books, "5101", "Trading ETH", "asset")
    books.execute(
        "INSERT INTO company_info (key, value) VALUES ('non_monetary_currencies', '[\"ETH\"]')"
    )
    set_rate(books, "ETH", "EUR", "2024-12-31", Decimal("2000"), "test")
    set_rate(books, "ETH", "EUR", "2025-12-31", Decimal("1500"), "test")
    eid = _je(
        books, "2025-03-01", "OD", _l("5101", debit="2", currency="ETH"), _l("550", credit="4000")
    )
    create_position(
        books,
        "5101",
        "ETH",
        "2025-03-01",
        Decimal("2"),
        Decimal("2000"),
        "impairment_only",
        journal_entry_id=eid,
    )
    books.commit()

    tr = compute_tax_return(books, 2025)
    assert _share_row(tr) is None and tr.cadre_iii.share_items == ()
    assert tr.fiscal_tax.taxable_base == tr.fiscal_tax.pretax_result == Decimal("19000.00")

    sheet = compute_fill_sheet(books, 2025)
    with pytest.raises(KeyError, match="1217"):
        sheet.line("1217")
    (blocker,) = sheet.blockers
    assert "postes non monétaires" in blocker and "1020" in blocker
    (impairment,) = [c for c in sheet.fx if "Réductions de valeur" in c.label]
    assert impairment.effect == Decimal("-1000.00") and "actions" not in impairment.label


def test_which_positions_hold_shares():
    """280 / 282 / 284 hold shares whatever the currency; a position under 51 is
    never read as shares — a crypto-asset or currency pool looks the same there."""
    from types import SimpleNamespace

    from komptine.write_downs import is_share_position

    def pos(account, currency):
        return SimpleNamespace(account_code=account, currency=currency)

    assert is_share_position(pos("280000", "CHF"))
    assert is_share_position(pos("2820", "GBP"))
    assert is_share_position(pos("2840", "XYZ"))
    assert not is_share_position(pos("2809", "CHF"))
    assert not is_share_position(pos("2841", "CHF"))
    assert not is_share_position(pos("5100", "CHF"))
    assert not is_share_position(pos("5101", "BTC"))
    assert not is_share_position(pos("5200", "CHF"))
    assert not is_share_position(pos("4162", "CHF"))


def test_a_trading_pool_under_51_is_no_share_account(books):
    """A loss booked against a 510 account the register holds a position on is
    a trading pool's, not a disposal of shares: no 1217. The same loss against
    a 510 account without a position is a share sale's."""
    from komptine.write_downs import share_losses

    _accounts(
        books,
        ("5100", "Actions et parts - valeur d'acquisition", "asset"),
        ("5101", "Placement A", "asset"),
        ("652", "Moins-values sur réalisations d'actifs circulants", "expense"),
    )
    eid = _je(
        books, "2025-02-01", "OD", _l("5101", debit="1", currency="BTC"), _l("550", credit="40000")
    )
    create_position(
        books,
        "5101",
        "BTC",
        "2025-02-01",
        Decimal("1"),
        Decimal("40000"),
        "frozen",
        journal_entry_id=eid,
    )
    _je(books, "2025-03-01", "OD", _l("5100", debit="6000"), _l("550", credit="6000"))
    _je(
        books,
        "2025-04-01",
        "OD",
        _l("652", debit="300"),
        _l("5101", credit="0.01", currency="BTC"),
    )
    _je(
        books,
        "2025-05-01",
        "OD",
        _l("550", debit="5000"),
        _l("652", debit="1000"),
        _l("5100", credit="6000"),
    )
    books.commit()

    # A first half-year: no read-time atom, only the booked lines.
    items = share_losses(books, "2025-01-01", "2025-06-30", _cache={}).items
    assert [(i.kind, i.amount) for i in items] == [("realised_loss", Decimal("1000.00"))]
    assert "(652)" in items[0].source


# ---------------------------------------------------------------------------
# Bonds — the taxed reserve 1020
# ---------------------------------------------------------------------------


def test_a_bond_write_down_is_the_taxed_reserve_1020_over_two_years(books):
    _fx_accounts(books)
    _accounts(
        books,
        ("520", "Titres à revenu fixe - valeur d'acquisition", "asset"),
        ("529", "Titres à revenu fixe - réductions de valeur actées", "asset"),
    )
    _je(books, "2025-02-01", "OD", _l("520", debit="10000"), _l("550", credit="10000"))
    _je(books, "2025-12-31", "OD", _l("651", debit="800"), _l("529", credit="800"))
    _je(books, "2026-03-01", "VEN", _l("550", debit="10000"), _l("700", credit="10000"))
    _je(books, "2026-12-31", "OD", _l("529", debit="300"), _l("7562", credit="300"))
    books.commit()

    # 2025: the write-down is deducted by the result and taxed by the reserve.
    fiscal = compute_tax_return(books, 2025).fiscal_tax
    assert (fiscal.taxed_write_downs_start, fiscal.taxed_write_downs_end) == (ZERO, Decimal("800"))
    assert fiscal.non_tax_dna == ZERO
    assert fiscal.taxable_base == Decimal("20000.00")  # 19.200 result + 800
    sheet = compute_fill_sheet(books, 2025)
    line = sheet.line("1020")
    assert (line.start, line.amount) == (ZERO, Decimal("800.00"))
    reserves = sheet.line("1040")
    assert reserves.amount - reserves.start == sheet.line("1080").amount
    assert sheet.line("1410").amount == sheet.line("1080").amount + sheet.line("1240").amount
    assert sheet.blockers == ()

    # 2026: the partial reversal lowers the reserve, and the base with it.
    tr = compute_tax_return(books, 2026)
    assert tr.fiscal_tax.taxed_write_downs_change == Decimal("-300.00")
    assert tr.cadre_viii.taxed_write_downs_change == Decimal("-300.00")
    assert tr.fiscal_tax.taxable_base == Decimal("10000.00")  # 10.300 result − 300
    assert tr.cross_check_ok and not [w for w in tr.warnings if "differs" in w]
    sheet = compute_fill_sheet(books, 2026)
    line = sheet.line("1020")
    assert (line.start, line.amount) == (Decimal("800.00"), Decimal("500.00"))
    assert sheet.blockers == ()

    # 2025's return filed before the rule: it never declared that 1020, so
    # 2026's opening balance is a question, not a fact.
    _file(books, 2025, biztax_filed_at=FILED_BEFORE_RULE)
    with pytest.raises(KeyError, match="1020"):
        compute_fill_sheet(books, 2025).line("1020")
    (blocker,) = compute_fill_sheet(books, 2026).blockers
    assert "1020" in blocker and "800,00" in blocker


# ---------------------------------------------------------------------------
# Receivables — the art. 48 blocker
# ---------------------------------------------------------------------------


def test_a_write_down_on_409_is_the_receivables_blocker(books):
    _accounts(
        books,
        ("400", "Clients", "asset"),
        ("409", "Réductions de valeur créances commerciales (-)", "asset"),
        ("6340", "Dotation réductions de valeur créances commerciales", "expense"),
    )
    _je(books, "2025-04-01", "VEN", _l("400", debit="3000"), _l("700", credit="3000"))
    _je(books, "2025-12-31", "OD", _l("6340", debit="500"), _l("409", credit="500"))
    books.commit()

    (blocker,) = compute_fill_sheet(books, 2025).blockers
    assert "409 : dotations 500,00" in blocker
    for token in ("art. 48 CIR92", "1101", "204.3", "1020"):
        assert token in blocker
    assert "2812" not in blocker
    # komptine decides nothing: the write-down stays deducted.
    assert compute_tax_return(books, 2025).fiscal_tax.non_tax_dna == ZERO


def test_a_write_down_on_2819_says_bonds_are_never_exempt(books):
    add_account(books, "2819", "Créances sur des entreprises liées - réductions de valeur", "asset")
    _je(books, "2025-12-31", "OD", _l("660", debit="200"), _l("2819", credit="200"))
    books.commit()

    (blocker,) = compute_fill_sheet(books, 2025).blockers
    assert "2819 : dotations 200,00" in blocker
    assert "2812, 2832, 2852" in blocker and "jamais exonérée" in blocker


# ---------------------------------------------------------------------------
# Filed years, and companies without such movements
# ---------------------------------------------------------------------------


def _filed_year_books(conn):
    """2025 with a write-down on shares (2809), on a receivable (409), on bonds (529)."""
    _accounts(
        conn,
        ("409", "Réductions de valeur créances commerciales (-)", "asset"),
        ("6340", "Dotation réductions de valeur créances commerciales", "expense"),
        ("529", "Titres à revenu fixe - réductions de valeur actées", "asset"),
        ("651", "Réductions de valeur sur actifs circulants", "expense"),
    )
    _buy_participation(conn)
    _je(conn, "2025-12-31", "OD", _l("660", debit="4000"), _l("2809", credit="4000"))
    _je(conn, "2025-12-31", "OD", _l("6340", debit="500"), _l("409", credit="500"))
    _je(conn, "2025-12-31", "OD", _l("651", debit="800"), _l("529", credit="800"))
    conn.commit()


def test_a_return_filed_before_the_rule_keeps_its_old_figures(books):
    """BNB-filed only: its return is still to file, so it gets the rule. Its
    return filed before the rule existed: the figures and blockers it was
    filed with."""
    from komptine.write_downs import RULE_SINCE

    assert FILED_BEFORE_RULE[:10] < RULE_SINCE
    _filed_year_books(books)

    _file(books, 2025, biztax_filed_at=None)
    sheet = compute_fill_sheet(books, 2025)
    assert sheet.line("1217").amount == Decimal("4000.00")
    assert sheet.line("1020").amount == Decimal("800.00")
    assert any("409" in b for b in sheet.blockers)

    books.execute(
        "UPDATE annual_filings SET biztax_filed_at = ? WHERE year = 2025", (FILED_BEFORE_RULE,)
    )
    books.commit()
    tr = compute_tax_return(books, 2025)
    fiscal = tr.fiscal_tax
    # Every write-down deducted, as when the return was filed.
    assert fiscal.non_tax_dna == ZERO
    assert (fiscal.taxed_write_downs_start, fiscal.taxed_write_downs_end) == (ZERO, ZERO)
    assert fiscal.taxable_base == fiscal.pretax_result == Decimal("14700.00")
    assert _share_row(tr) is None and tr.cadre_iii.share_items == ()
    assert dna_report(books, 2025).share_items == ()
    sheet = compute_fill_sheet(books, 2025)
    with pytest.raises(KeyError, match="1217"):
        sheet.line("1217")
    with pytest.raises(KeyError, match="1020"):
        sheet.line("1020")
    assert sheet.blockers == ()


def test_a_return_filed_after_the_rule_keeps_its_1217_add_back(books):
    """Filed on the day the rule took effect, or later: the return was filed
    with the 1217 / 1020 add-backs, and marking it filed must not take them
    out — komptine keeps showing the figures it was filed with, and the next
    exercise opens on the 1020 that return declared."""
    from komptine.write_downs import RULE_SINCE

    assert FILED_WITH_RULE[:10] == RULE_SINCE
    _filed_year_books(books)
    unfiled = compute_fill_sheet(books, 2025)
    base = compute_tax_return(books, 2025).fiscal_tax.taxable_base

    _file(books, 2025, biztax_filed_at=FILED_WITH_RULE)
    tr = compute_tax_return(books, 2025)
    assert _share_row(tr).non_deductible_amount == Decimal("4000.00")
    assert tr.fiscal_tax.taxable_base == base == tr.fiscal_tax.pretax_result + Decimal("4800")
    filed = compute_fill_sheet(books, 2025)
    assert filed.line("1217").amount == Decimal("4000.00")
    for code in ("1020", "1040", "1080", "1217", "1240", "1410", "1460"):
        assert filed.line(code) == unfiled.line(code), code
    assert filed.blockers == unfiled.blockers
    next_year = compute_fill_sheet(books, 2026)
    assert next_year.line("1020").start == Decimal("800.00")
    assert not any("1020" in b for b in next_year.blockers)


def _figures(conn) -> dict:
    out: dict = {}
    for year in (2024, 2025):
        sheet = compute_fill_sheet(conn, year)
        out[("sheet", year)] = sheet.as_dict()
        out[("text", year)] = fill_sheet_text(sheet)
        tr = compute_tax_return(conn, year)
        f = tr.fiscal_tax
        out[("fiscal", year)] = (
            f.pretax_result,
            f.non_tax_dna,
            f.investment_deduction,
            f.taxable_base,
            f.computed_total,
            f.remaining_fiscal_losses,
        )
        out[("cadre_iii", year)] = [
            (r.account_code, r.non_deductible_amount, r.biztax_code) for r in tr.cadre_iii.rows
        ]
        out[("warnings", year)] = tr.warnings
        out[("dna", year)] = [
            (r.account_code, r.expense_amount, r.non_deductible_amount)
            for r in dna_report(conn, year).rows
        ]
        pnl = profit_and_loss(conn, f"{year}-01-01", f"{year}-12-31")
        out[("pnl", year)] = (
            [(r.account_code, r.amount) for r in pnl.rows],
            pnl.tax_provision,
            pnl.net_result,
        )
    return out


def test_no_movement_changes_nothing(books, monkeypatch):
    """Shares and bonds bought, a tangible asset sold at a loss on 661, a
    restaurant bill, a crypto-asset written down: no movement the rules read,
    so every figure and every blocker is the one the old code gives — the
    same code with the rule switched off."""
    import komptine.write_downs as write_downs

    _fx_accounts(books)
    _accounts(
        books,
        ("2400", "Mobilier", "asset"),
        ("520", "Titres à revenu fixe - valeur d'acquisition", "asset"),
        ("5101", "Trading ETH", "asset"),
        ("6130", "Frais de restaurant", "expense"),
    )
    _buy_participation(books)
    _je(books, "2024-05-01", "ACH", _l("2400", debit="2000"), _l("550", credit="2000"))
    _je(books, "2025-02-01", "OD", _l("520", debit="5000"), _l("550", credit="5000"))
    _je(books, "2025-06-15", "ACH", _l("6130", debit="1000"), _l("550", credit="1000"))
    _je(
        books,
        "2025-09-01",
        "OD",
        _l("550", debit="500"),
        _l("661", debit="1500"),
        _l("2400", credit="2000"),
    )
    books.execute(
        "INSERT INTO company_info (key, value) VALUES ('non_monetary_currencies', '[\"ETH\"]')"
    )
    set_rate(books, "ETH", "EUR", "2024-12-31", Decimal("2000"), "test")
    set_rate(books, "ETH", "EUR", "2025-12-31", Decimal("1500"), "test")
    eid = _je(
        books, "2025-03-01", "OD", _l("5101", debit="2", currency="ETH"), _l("550", credit="4000")
    )
    create_position(
        books,
        "5101",
        "ETH",
        "2025-03-01",
        Decimal("2"),
        Decimal("2000"),
        "impairment_only",
        journal_entry_id=eid,
    )
    books.commit()

    new = _figures(books)
    monkeypatch.setattr(write_downs, "rule_applies", lambda *args, **kwargs: False)
    old = _figures(books)
    assert new == old
    assert any("postes non monétaires" in b for b in new[("sheet", 2025)]["blockers"])


# ---------------------------------------------------------------------------
# Surfaces
# ---------------------------------------------------------------------------


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    """Alpha NV's books behind the dashboard: a 2809 write-down and a 529 one."""
    import sqlite3

    from fastapi.testclient import TestClient

    from komptine.api import create_app
    from komptine.auth import hash_password, save_users
    from komptine.db import init_db

    db_file = tmp_path / "write_downs.db"

    def _connect(*_args, **_kwargs):
        c = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c

    monkeypatch.setenv("KOMPTINE_AUTH", "1")
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
    monkeypatch.setattr("komptine.db.get_connection", _connect)
    monkeypatch.setattr("komptine.api.get_connection", _connect)
    monkeypatch.setattr("komptine.dashboard.get_connection", _connect)

    conn = _connect()
    init_db(conn)
    _accounts(
        conn,
        ("100", "Capital", "equity"),
        ("550", "Banque", "asset"),
        ("700", "Ventes", "income"),
        ("2800", "Participations - valeur d'acquisition", "asset"),
        ("2809", "Participations - réductions de valeur", "asset"),
        ("660", "Amortissements et réductions de valeur exceptionnels", "expense"),
        ("529", "Titres à revenu fixe - réductions de valeur actées", "asset"),
        ("651", "Réductions de valeur sur actifs circulants", "expense"),
    )
    _je(conn, "2025-01-01", "OUV", _l("550", debit="100000"), _l("100", credit="100000"))
    _je(conn, "2025-03-01", "VEN", _l("550", debit="20000"), _l("700", credit="20000"))
    _je(conn, "2025-04-01", "OD", _l("2800", debit="10000"), _l("550", credit="10000"))
    _je(conn, "2025-12-31", "OD", _l("660", debit="4000"), _l("2809", credit="4000"))
    _je(conn, "2025-12-31", "OD", _l("651", debit="800"), _l("529", credit="800"))
    conn.commit()
    conn.close()
    save_users({"boss": {"password": hash_password("pw"), "role": "superuser"}})
    with TestClient(create_app()) as client:
        yield client, _connect


def test_the_pages_and_the_pdf_show_1217_and_1020(dashboard, tmp_path):
    import io

    from pypdf import PdfReader

    from komptine.biztax import save_va_majoration
    from komptine.biztax_pdf import write_biztax_pdf

    client, connect = dashboard
    page = client.get("/dashboard/biztax?year=2025", auth=("boss", "pw"))
    assert page.status_code == 200, page.text
    assert "code 1217" in page.text and "codes 1020 and 1009" in page.text
    sheet = client.get("/dashboard/biztax/fill-sheet?year=2025", auth=("boss", "pw"))
    assert sheet.status_code == 200 and "1217" in sheet.text and "1020" in sheet.text
    pnl = client.get("/dashboard/pnl?year=2025", auth=("boss", "pw"))
    assert pnl.status_code == 200 and "Taxable write-downs and provisions" in pnl.text
    dna = client.get("/dashboard/dna?year=2025", auth=("boss", "pw"))
    assert dna.status_code == 200 and "Write-downs and capital losses on shares" in dna.text
    data = client.get("/biztax/return?year=2025", auth=("boss", "pw")).json()
    assert data["fiscal_tax"]["taxed_write_downs_end"] == "800.00"
    assert data["cadre_viii"]["taxed_write_downs_change"] == "800.00"

    conn = connect()
    try:
        save_va_majoration(conn, 2025, rate_pct="6.75", basis="taux légal 2025")
        conn.commit()
        write_biztax_pdf(
            compute_tax_return(conn, 2025),
            {},
            tmp_path / "isoc.pdf",
            company={"name": "Alpha NV", "enterprise_number": "BE0123456749"},
        )
    finally:
        conn.close()
    reader = PdfReader(io.BytesIO((tmp_path / "isoc.pdf").read_bytes()))
    text = "\n".join(page.extract_text() for page in reader.pages)
    assert "actions ou parts" in text and "codes 1020 et 1009" in text
