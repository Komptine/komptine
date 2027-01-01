"""Tests for FX conversion and rate management."""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.exceptions import MissingRateError, ValidationError
from komptine.fx import balance_by_currency, list_rates, set_rate, to_reporting_currency
from tests.synthetic import fake_iban

# --- set_rate ---


def test_set_rate(db_conn):
    rate = set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.92"))
    assert rate.from_currency == "USD"
    assert rate.to_currency == "EUR"
    assert rate.rate == Decimal("0.92")


def test_set_rate_update(db_conn):
    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.90"))
    updated = set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.92"))
    assert updated.rate == Decimal("0.92")

    rates = list_rates(db_conn)
    assert len(rates) == 1  # Upserted, not duplicated


def test_set_rate_negative_raises(db_conn):
    with pytest.raises(ValidationError, match="positive"):
        set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("-0.5"))


def test_set_rate_with_source(db_conn):
    rate = set_rate(db_conn, "GBP", "EUR", "2025-12-31", Decimal("1.17"), "ECB")
    assert rate.source == "ECB"


# --- list_rates ---


def test_list_rates(db_conn):
    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.92"))
    set_rate(db_conn, "GBP", "EUR", "2025-12-31", Decimal("1.17"))
    rates = list_rates(db_conn)
    assert len(rates) == 2


def test_list_rates_filter_year(db_conn):
    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.92"))
    set_rate(db_conn, "USD", "EUR", "2024-12-31", Decimal("0.90"))

    rates_2025 = list_rates(db_conn, year=2025)
    assert len(rates_2025) == 1
    assert rates_2025[0].rate == Decimal("0.92")


def test_list_rates_empty(db_conn):
    assert list_rates(db_conn) == []


# --- to_reporting_currency ---


def test_to_reporting_currency_eur_passthrough(db_conn):
    result = to_reporting_currency(Decimal("100.00"), "EUR", "2025-12-31", db_conn)
    assert result == Decimal("100.00")


def test_to_reporting_currency_conversion(db_conn):
    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.92"))
    result = to_reporting_currency(Decimal("100.00"), "USD", "2025-12-31", db_conn)
    assert result == Decimal("92.00")


def test_to_reporting_currency_missing_rate(db_conn):
    with pytest.raises(MissingRateError, match="USD"):
        to_reporting_currency(Decimal("100.00"), "USD", "2025-12-31", db_conn)


def test_to_reporting_currency_rounding(db_conn):
    set_rate(db_conn, "GBP", "EUR", "2025-12-31", Decimal("1.17"))
    result = to_reporting_currency(Decimal("333.33"), "GBP", "2025-12-31", db_conn)
    assert result == Decimal("390.00")  # 333.33 * 1.17 = 389.9961 → 390.00


# --- Issue #11: year-end reporting rates ---


def test_set_yearly_reporting_rates_stores_source_and_derived(db_conn):
    from komptine.fx import set_yearly_reporting_rates

    set_yearly_reporting_rates(
        db_conn,
        2021,
        Decimal("1.1326"),
        Decimal("40000"),
    )

    pairs = {(r.from_currency, r.to_currency): r.rate for r in list_rates(db_conn, 2021)}
    assert pairs[("EUR", "USD")] == Decimal("1.1326")
    assert pairs[("BTC", "USD")] == Decimal("40000")
    # Derived — stored quantised to 8 decimal places
    precision = Decimal("0.00000001")
    assert pairs[("USD", "EUR")] == (Decimal(1) / Decimal("1.1326")).quantize(precision)
    assert pairs[("BTC", "EUR")] == (Decimal("40000") / Decimal("1.1326")).quantize(precision)


def test_usd_to_eur_uses_the_yearly_rate(db_conn):
    """100 USD at 2021 rate (EUR/USD=1.1326) → EUR = 100/1.1326."""
    from komptine.fx import set_yearly_reporting_rates

    set_yearly_reporting_rates(db_conn, 2021, Decimal("1.1326"), Decimal("40000"))
    result = to_reporting_currency(Decimal("100.00"), "USD", "2021-12-31", db_conn)
    expected = (Decimal("100.00") / Decimal("1.1326")).quantize(Decimal("0.01"))
    assert result == expected


def test_btc_to_eur_goes_through_usd(db_conn):
    """BTC → EUR = (BTC × BTC/USD) / EUR/USD."""
    from komptine.fx import set_yearly_reporting_rates

    set_yearly_reporting_rates(db_conn, 2021, Decimal("1.1326"), Decimal("40000"))
    result = to_reporting_currency(Decimal("1"), "BTC", "2021-12-31", db_conn)
    expected = (Decimal("40000") / Decimal("1.1326")).quantize(Decimal("0.01"))
    assert result == expected


def test_seed_known_year_end_rates(db_conn):
    from komptine.fx import seed_known_year_end_rates

    n = seed_known_year_end_rates(db_conn)
    assert n == 5
    # EUR→USD and the derived USD→EUR per year → 2 rows/year × 5 years = 10
    rates = list_rates(db_conn)
    assert len(rates) == 10
    assert {(r.from_currency, r.to_currency) for r in rates} == {("EUR", "USD"), ("USD", "EUR")}


def test_seed_is_idempotent(db_conn):
    from komptine.fx import seed_known_year_end_rates

    seed_known_year_end_rates(db_conn)
    seed_known_year_end_rates(db_conn)
    assert len(list_rates(db_conn)) == 10


def test_the_seed_is_the_ecbs_year_end_reference_rate(db_conn):
    """Public reference data only: the ECB's USD rate on the last publication day of each year."""
    from komptine.fx import ECB_YEAR_END_EUR_USD, seed_known_year_end_rates

    shipped = dict(ECB_YEAR_END_EUR_USD)
    assert shipped == {
        2021: Decimal("1.1326"),
        2022: Decimal("1.0666"),
        2023: Decimal("1.1050"),
        2024: Decimal("1.0389"),
        2025: Decimal("1.1750"),
    }
    seed_known_year_end_rates(db_conn)
    seeded = {r.rate_date: r for r in list_rates(db_conn) if r.from_currency == "EUR"}
    assert {date: r.rate for date, r in seeded.items()} == {
        f"{year}-12-31": rate for year, rate in shipped.items()
    }
    assert {r.source for r in seeded.values()} == {"komptine seed"}


def test_the_seed_writes_no_crypto_rate_and_leaves_a_companys_own(db_conn):
    """komptine ships no market price: a company that holds a crypto-asset records its own rate."""
    from komptine.fx import seed_known_year_end_rates

    set_rate(db_conn, "BTC", "USD", "2022-12-31", Decimal("20000"))
    assert seed_known_year_end_rates(db_conn) == 5
    pairs = {(r.from_currency, r.to_currency, r.rate_date): r.rate for r in list_rates(db_conn)}
    assert pairs[("BTC", "USD", "2022-12-31")] == Decimal("20000")
    assert [key for key in pairs if "BTC" in key[:2]] == [("BTC", "USD", "2022-12-31")]
    # The year's USD rate is the ECB's, seeded beside the company's own crypto rate.
    assert pairs[("EUR", "USD", "2022-12-31")] == Decimal("1.0666")


def test_fx_seed_command_names_what_it_seeds(db_conn, monkeypatch):
    from click.testing import CliRunner

    from komptine.cli import main

    class _Shared:
        """The test connection, which the command must not close."""

        def __getattr__(self, name):
            return getattr(db_conn, name)

        def close(self):
            pass

    monkeypatch.setattr("komptine.cli._get_conn", lambda _ctx: _Shared())
    help_text = CliRunner().invoke(main, ["fx", "seed", "--help"]).output
    assert "ECB" in help_text and "BTC" not in help_text
    result = CliRunner().invoke(main, ["fx", "seed"])
    assert result.exit_code == 0, result.output
    assert "5 year(s) of 2021–2025" in result.output


def test_set_yearly_rejects_non_positive_rates(db_conn):
    from komptine.fx import set_yearly_reporting_rates

    with pytest.raises(ValidationError, match="eur_usd"):
        set_yearly_reporting_rates(db_conn, 2025, Decimal("0"))
    with pytest.raises(ValidationError, match="btc_usd"):
        set_yearly_reporting_rates(
            db_conn,
            2025,
            Decimal("1.1"),
            Decimal("-1"),
        )


# --- balance_by_currency ---


def test_balance_by_currency_eur_only(db_conn):
    """EUR-only entries produce a single EUR row with assets and liabilities."""
    from komptine.accounts import add_account
    from komptine.journal import JournalEntryLine, create_journal_entry

    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "440", "Fournisseurs", "liability")

    create_journal_entry(
        db_conn,
        "2025-01-15",
        "ACH",
        "Purchase",
        [
            JournalEntryLine("440", Decimal("0"), Decimal("1000.00")),
            JournalEntryLine("550", Decimal("1000.00"), Decimal("0")),
        ],
    )

    rows = balance_by_currency(db_conn, 2025)
    assert len(rows) == 1
    assert rows[0].currency == "EUR"
    assert rows[0].assets == Decimal("1000.00")
    assert rows[0].liabilities == Decimal("-1000.00")
    assert rows[0].assets_eur == Decimal("1000.00")
    assert rows[0].liabilities_eur == Decimal("-1000.00")


def test_balance_by_currency_with_fx(db_conn):
    """FX entries show original currency balance and EUR equivalent."""
    from komptine.accounts import add_account
    from komptine.fx import seed_known_year_end_rates
    from komptine.journal import JournalEntryLine, create_journal_entry

    seed_known_year_end_rates(db_conn)
    add_account(db_conn, "550", "Banque USD", "asset")
    add_account(db_conn, "100", "Capital", "equity")

    create_journal_entry(
        db_conn,
        "2025-06-01",
        "OD",
        "USD deposit",
        [
            JournalEntryLine(
                "550",
                Decimal("500.00"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("500.00"),
            ),
            JournalEntryLine(
                "100",
                Decimal("0"),
                Decimal("500.00"),
            ),
        ],
    )

    rows = balance_by_currency(db_conn, 2025)
    currencies = {r.currency for r in rows}
    assert "EUR" in currencies
    assert "USD" in currencies

    usd_row = next(r for r in rows if r.currency == "USD")
    assert usd_row.assets == Decimal("500.00")

    # EUR equivalent at 2025 year-end rate
    usd_eur_rate = Decimal("1") / Decimal("1.175")
    expected_eur = (Decimal("500.00") * usd_eur_rate).quantize(Decimal("0.01"))
    assert usd_row.assets_eur == expected_eur


def test_balance_by_currency_missing_rate_raises(db_conn):
    """Missing FX rate raises MissingRateError."""
    from komptine.accounts import add_account
    from komptine.journal import JournalEntryLine, create_journal_entry

    add_account(db_conn, "550", "Banque USD", "asset")
    add_account(db_conn, "100", "Capital", "equity")

    create_journal_entry(
        db_conn,
        "2025-06-01",
        "OD",
        "USD deposit",
        [
            JournalEntryLine(
                "550",
                Decimal("500.00"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("500.00"),
            ),
            JournalEntryLine("100", Decimal("0"), Decimal("500.00")),
        ],
    )

    with pytest.raises(MissingRateError, match="USD"):
        balance_by_currency(db_conn, 2025)


def test_balance_by_currency_empty(db_conn):
    """No entries returns empty list."""
    assert balance_by_currency(db_conn, 2025) == []


def test_book_bank_transaction_foreign_currency(db_conn):
    """Booking a USD bank TX propagates original_currency to journal lines."""
    from komptine.accounts import add_account
    from komptine.matching import book_bank_transaction

    add_account(db_conn, "5500", "Banque USD", "asset")
    add_account(db_conn, "6181", "Sous-traitants", "expense")

    usd_iban = fake_iban(1)
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, 'USD', '5500')",
        (usd_iban,),
    )
    db_conn.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Exemple Design Ltd', 'supplier')"
    )
    entity_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, currency, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            usd_iban,
            "2025-06-16",
            "2025-06-16",
            "-842.30",
            "USD",
            "Exemple Design Ltd",
            "REF-USD1",
            "batch1",
            "5500",
            entity_id,
        ),
    )
    tx_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.commit()

    entry_id = book_bank_transaction(db_conn, tx_id, "6181")

    lines = db_conn.execute(
        "SELECT account_code, debit, credit, original_currency, original_amount "
        "FROM journal_entry_lines WHERE entry_id = ? ORDER BY account_code",
        (entry_id,),
    ).fetchall()

    assert len(lines) == 2
    for line in lines:
        assert line["original_currency"] == "USD"
        assert Decimal(line["original_amount"]) == Decimal("842.30")

    bank_line = [ln for ln in lines if ln["account_code"] == "5500"][0]
    assert Decimal(bank_line["credit"]) == Decimal("842.30")
    expense_line = [ln for ln in lines if ln["account_code"] == "6181"][0]
    assert Decimal(expense_line["debit"]) == Decimal("842.30")


def test_book_bank_transaction_eur_no_original_currency(db_conn):
    """Booking an EUR bank TX does NOT set original_currency."""
    from komptine.accounts import add_account
    from komptine.matching import book_bank_transaction

    add_account(db_conn, "5501", "Banque EUR", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")

    eur_iban = fake_iban(2)
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, 'EUR', '5501')",
        (eur_iban,),
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Telenet', 'supplier')")
    entity_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, currency, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            eur_iban,
            "2025-03-15",
            "2025-03-15",
            "-100.00",
            "EUR",
            "Telenet",
            "REF-EUR1",
            "batch1",
            "5501",
            entity_id,
        ),
    )
    tx_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.commit()

    entry_id = book_bank_transaction(db_conn, tx_id, "6110")

    lines = db_conn.execute(
        "SELECT account_code, original_currency, original_amount "
        "FROM journal_entry_lines WHERE entry_id = ?",
        (entry_id,),
    ).fetchall()

    for line in lines:
        assert line["original_currency"] is None
        assert line["original_amount"] is None


# --- a closed year keeps its rates -----------------------------


def _close(conn, year: int) -> None:
    conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, closed_by, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json) VALUES (?, '2026-03-01T00:00:00', 'marie', "
        "'{}', '{}', '[]', '{}')",
        (year,),
    )


def _stored(conn, frm: str, to: str, day: str):
    row = conn.execute(
        "SELECT rate FROM exchange_rates WHERE from_currency = ? AND to_currency = ? "
        "AND rate_date = ?",
        (frm, to, day),
    ).fetchone()
    return Decimal(row["rate"]) if row else None


def test_a_closed_years_rate_cannot_be_rewritten(db_conn):
    from komptine.exceptions import YearClosedError

    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.90"))
    _close(db_conn, 2025)
    with pytest.raises(YearClosedError):
        set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.95"))
    assert _stored(db_conn, "USD", "EUR", "2025-12-31") == Decimal("0.90")


def test_a_rate_cannot_be_added_to_a_closed_year(db_conn):
    from komptine.exceptions import YearClosedError

    _close(db_conn, 2025)
    with pytest.raises(YearClosedError):
        set_rate(db_conn, "USD", "EUR", "2025-06-30", Decimal("0.91"))
    assert _stored(db_conn, "USD", "EUR", "2025-06-30") is None


def test_the_same_rate_may_be_written_again_in_a_closed_year(db_conn):
    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.90"))
    _close(db_conn, 2025)
    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.90"), "ECB")
    assert _stored(db_conn, "USD", "EUR", "2025-12-31") == Decimal("0.90")


def test_the_seed_never_overwrites_a_companys_rate(db_conn):
    from komptine.fx import seed_known_year_end_rates

    set_rate(db_conn, "EUR", "USD", "2023-12-31", Decimal("1.2000"))
    assert seed_known_year_end_rates(db_conn) == 4
    assert _stored(db_conn, "EUR", "USD", "2023-12-31") == Decimal("1.2000")
    assert _stored(db_conn, "USD", "EUR", "2023-12-31") is None
    assert seed_known_year_end_rates(db_conn) == 0


def test_the_seed_leaves_a_closed_year_alone(db_conn):
    from komptine.fx import seed_known_year_end_rates

    _close(db_conn, 2024)
    assert seed_known_year_end_rates(db_conn) == 1
    for year in range(2021, 2025):
        assert _stored(db_conn, "USD", "EUR", f"{year}-12-31") is None
    assert _stored(db_conn, "USD", "EUR", "2025-12-31") is not None


def test_an_ecb_import_leaves_a_closed_years_rates(db_conn, tmp_path):
    from komptine.fx import import_ecb_csv

    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.90"))
    _close(db_conn, 2025)
    path = tmp_path / "eurofxref-hist.csv"
    path.write_text("Date,USD,\n2026-01-02,1.20,\n2025-12-31,1.25,\n", encoding="utf-8")

    stats = import_ecb_csv(db_conn, str(path))

    assert (stats["rows"], stats["closed_year_rows"]) == (1, 1)
    assert _stored(db_conn, "USD", "EUR", "2025-12-31") == Decimal("0.90")
    assert _stored(db_conn, "USD", "EUR", "2026-01-02") is not None


@pytest.mark.parametrize("filed", [False, True], ids=["closed", "BNB-filed"])
def test_prior_year_rate_cannot_change_a_locked_years_pnl(db_conn, filed):
    from komptine.accounts import add_account
    from komptine.exceptions import YearClosedError
    from komptine.journal import JournalEntryLine, create_journal_entry
    from komptine.positions import create_position
    from komptine.reports import profit_and_loss
    from komptine.year_close import close_year, integrity_check, mark_bnb_filed

    for code, label, kind in (
        ("5500", "USD bank", "asset"),
        ("100", "Capital", "equity"),
        ("655", "FX loss", "expense"),
        ("755", "FX gain", "income"),
    ):
        add_account(db_conn, code, label, kind)
    set_rate(db_conn, "USD", "EUR", "2024-12-31", Decimal("0.80"))
    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.90"))
    create_journal_entry(
        db_conn,
        "2024-01-01",
        "OUV",
        "Opening USD holding",
        [
            JournalEntryLine(
                "5500",
                Decimal("1000"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("1000"),
            ),
            JournalEntryLine("100", Decimal("0"), Decimal("800")),
        ],
    )
    create_position(
        db_conn,
        "5500",
        "USD",
        "2024-01-01",
        Decimal("1000"),
        Decimal("0.80"),
        "mark_to_market",
    )
    close_year(db_conn, 2025, closed_by="reviewer", force_warnings=True)
    if filed:
        mark_bnb_filed(db_conn, 2025, "reviewer", reference="Synthetic filing")

    assert profit_and_loss(db_conn, "2025-01-01", "2025-12-31").result_before_tax == Decimal("100")
    assert integrity_check(db_conn, 2025)["is_clean"]
    with pytest.raises(YearClosedError):
        set_rate(db_conn, "USD", "EUR", "2024-12-31", Decimal("0.85"))
    set_rate(db_conn, "USD", "EUR", "2024-12-31", Decimal("0.8000"), "ECB")
    assert profit_and_loss(db_conn, "2025-01-01", "2025-12-31").result_before_tax == Decimal("100")
    assert integrity_check(db_conn, 2025)["is_clean"]
    set_rate(db_conn, "USD", "EUR", "2026-01-02", Decimal("0.95"))


@pytest.mark.parametrize("day", ["2023-06-01", "2024-12-30", "2024-12-31"])
def test_historical_daily_rates_cannot_change_nearest_prior_fallback(db_conn, day):
    from komptine.exceptions import YearClosedError
    from komptine.fx import get_rate

    set_rate(db_conn, "USD", "EUR", "2024-12-30", Decimal("0.80"))
    _close(db_conn, 2025)
    with pytest.raises(YearClosedError):
        set_rate(db_conn, "USD", "EUR", day, Decimal("0.85"))
    assert get_rate(db_conn, "USD", "EUR", "2025-01-02") == Decimal("0.80")


@pytest.mark.parametrize("rate_format", ["csv", "sdmx"])
def test_ecb_import_preserves_rates_before_a_locked_year(db_conn, tmp_path, rate_format):
    from komptine.fx import import_ecb_csv, import_ecb_sdmx

    set_rate(db_conn, "USD", "EUR", "2024-12-31", Decimal("0.90"))
    _close(db_conn, 2025)
    path = tmp_path / "rates.txt"
    if rate_format == "csv":
        path.write_text(
            "Date,USD,\n2026-01-02,1.20,\n2024-12-31,1.25,\n2024-12-30,1.10,\n",
            encoding="utf-8",
        )
        stats = import_ecb_csv(db_conn, str(path))
    else:
        path.write_text(
            '<CompactData><Series CURRENCY="USD" CURRENCY_DENOM="EUR">'
            '<Obs TIME_PERIOD="2026-01-02" OBS_VALUE="1.20"/>'
            '<Obs TIME_PERIOD="2024-12-31" OBS_VALUE="1.25"/>'
            '<Obs TIME_PERIOD="2024-12-30" OBS_VALUE="1.10"/>'
            "</Series></CompactData>",
            encoding="utf-8",
        )
        stats = import_ecb_sdmx(db_conn, str(path))

    assert (stats["rows"], stats["closed_year_rows"]) == (1, 2)
    assert _stored(db_conn, "USD", "EUR", "2024-12-31") == Decimal("0.90")
    assert _stored(db_conn, "USD", "EUR", "2024-12-30") is None
    assert _stored(db_conn, "USD", "EUR", "2026-01-02") is not None


def test_yearly_rates_cannot_be_added_before_a_locked_year(db_conn):
    from komptine.exceptions import YearClosedError
    from komptine.fx import set_yearly_reporting_rates

    _close(db_conn, 2025)
    with pytest.raises(YearClosedError):
        set_yearly_reporting_rates(db_conn, 2024, Decimal("1.25"), Decimal("50000"))
    assert list_rates(db_conn) == []


def test_superseded_snapshots_do_not_lock_historical_rates(db_conn):
    from komptine.year_close import reopen_year

    _close(db_conn, 2025)
    reopen_year(db_conn, 2025, reopened_by="reviewer", reason="Correct historical rates")
    set_rate(db_conn, "USD", "EUR", "2024-12-31", Decimal("0.85"))
    assert _stored(db_conn, "USD", "EUR", "2024-12-31") == Decimal("0.85")


@pytest.mark.parametrize("filed", [False, True])
def test_historical_rate_lock_respects_closed_year_correction(db_conn, filed):
    from komptine.exceptions import YearClosedError
    from komptine.year_close import mark_bnb_filed

    _close(db_conn, 2024)
    _close(db_conn, 2025)
    if filed:
        mark_bnb_filed(db_conn, 2024, "reviewer", reference="Synthetic filing")
    db_conn.execute("INSERT INTO closed_year_correction_active (token) VALUES ('test')")
    if filed:
        with pytest.raises(YearClosedError):
            set_rate(db_conn, "USD", "EUR", "2023-12-31", Decimal("0.85"))
    else:
        set_rate(db_conn, "USD", "EUR", "2023-12-31", Decimal("0.85"))
    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.95"))
