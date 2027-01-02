"""A financial year closing on another date than 31 December (komptine.exercise)."""

from __future__ import annotations

import datetime
import sqlite3
from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.company import load_company, set_company
from komptine.db import shipped_path
from komptine.exceptions import ValidationError, YearClosedError
from komptine.exercise import CALENDAR, Closing, load_closing, parse_closing, require_calendar_year
from komptine.fixed_assets import (
    accumulated_depreciation,
    add_asset,
    depreciation_for_year,
    list_assets,
)
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import balance_sheet, profit_and_loss

JUNE = Closing(6)
D = Decimal


@pytest.fixture
def june_db(db_conn):
    """« Exemple SRL », closing on 30 June, with an opening and two exercises of entries."""
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("140", "Bénéfice reporté", "equity"),
        ("241", "Matériel", "asset"),
        ("2419", "Amortissements", "asset"),
        ("440", "Fournisseurs", "liability"),
        ("550", "Banque", "asset"),
        ("6100", "Loyer", "expense"),
        ("6302", "Dotations", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(db_conn, code, label, kind)
    set_company(db_conn, {"name": "Exemple SRL", "legal_form": "app"}, username="test")
    set_company(
        db_conn, {"financial_year_end": "06-30"}, username="test", basis="art. 10 of the statutes"
    )
    db_conn.commit()
    return db_conn


def _book(conn, date, debit, credit, amount, journal="OD"):
    amount = D(amount)
    return create_journal_entry(
        conn,
        date,
        journal,
        f"{debit} / {credit}",
        [
            JournalEntryLine(account_code=debit, debit=amount, credit=D("0")),
            JournalEntryLine(account_code=credit, debit=D("0"), credit=amount),
        ],
    )


def _two_exercises(conn):
    _book(conn, "2024-07-01", "550", "100", "10000", journal="OUV")
    _book(conn, "2024-09-10", "550", "700", "5000")
    _book(conn, "2025-06-30", "6100", "550", "1000")  # last day of exercise 2025
    _book(conn, "2025-07-01", "6100", "550", "300")  # first day of exercise 2026
    _book(conn, "2026-02-15", "550", "700", "2000")


# --- the dates -----------------------------------------------------------------------------


def test_calendar_company_reads_dates_as_before():
    assert CALENDAR.bounds(2025) == ("2025-01-01", "2025-12-31")
    assert CALENDAR.year_of("2025-01-01") == CALENDAR.year_of("2025-12-31") == 2025
    assert CALENDAR.quarters_ending_in(2025) == [(2025, 1), (2025, 2), (2025, 3), (2025, 4)]
    assert CALENDAR.assessment_year(2025) == 2026
    assert CALENDAR.sql_year("d") == "CAST(SUBSTR(d, 1, 4) AS INTEGER)"


def test_june_exercise_is_named_after_the_year_it_closes_in():
    assert JUNE.bounds(2026) == ("2025-07-01", "2026-06-30")
    assert JUNE.year_of("2025-06-30") == 2025
    assert JUNE.year_of("2025-07-01") == JUNE.year_of("2026-06-30") == 2026
    assert JUNE.quarters_ending_in(2026) == [(2025, 3), (2025, 4), (2026, 1), (2026, 2)]
    assert JUNE.assessment_year(2026) == 2026
    assert list(JUNE.exercises_within("2025-07-01", "2026-06-29")) == []
    assert list(JUNE.exercises_within("2024-01-01", "2026-12-31")) == [2025, 2026]


@pytest.mark.parametrize("month", range(1, 13))
def test_exercises_follow_each_other_without_a_gap(month):
    """Leap years included: every day belongs to exactly one exercise, in Python and in SQL."""
    closing = Closing(month)
    conn = sqlite3.connect(":memory:")
    for year in range(2023, 2029):
        start, end = closing.bounds(year)
        assert closing.year_of(start) == closing.year_of(end) == year
        after = datetime.date.fromisoformat(end) + datetime.timedelta(days=1)
        assert after.isoformat() == closing.start(year + 1)
        assert closing.days(year) in (365, 366)
        for date in (start, end):
            assert (
                conn.execute(f"SELECT {closing.sql_year(':d')}", {"d": date}).fetchone()[0] == year
            )


def test_february_closing_takes_the_leap_day():
    assert Closing(2).end(2024) == "2024-02-29"
    assert Closing(2).year_of("2024-02-29") == 2024
    assert parse_closing("02-29") == parse_closing("02-28") == Closing(2)
    assert Closing(2).month_day == "02-28"


@pytest.mark.parametrize("value", ["30-06", "06-29", "13-31", "6-30", "2026-06-30", "", "00-00"])
def test_a_closing_date_is_the_last_day_of_a_month(value):
    with pytest.raises(ValidationError):
        parse_closing(value)


# --- the setting ---------------------------------------------------------------------------


def test_setting_needs_a_basis_and_is_audited(db_conn):
    with pytest.raises(ValidationError, match="basis"):
        set_company(db_conn, {"financial_year_end": "06-30"}, username="test")
    assert load_closing(db_conn) == CALENDAR
    set_company(db_conn, {"financial_year_end": "06-30"}, username="test", basis="art. 10")
    assert load_closing(db_conn) == JUNE
    assert load_company(db_conn)["financial_year_end"] == "06-30"
    logged = db_conn.execute(
        "SELECT changes FROM audit_log WHERE entity_id = 'financial_year_end'"
    ).fetchone()
    assert "art. 10" in logged["changes"] and "06-30" in logged["changes"]


def test_setting_is_refused_once_a_year_is_closed(june_db):
    june_db.execute(
        "INSERT INTO year_snapshots (year, closed_at, closed_by, balance_sheet_json, pnl_json,"
        " trial_balance_json, vat_snapshots_json, metadata_json)"
        " VALUES (2025, '2025-09-01', 'test', '{}', '{}', '[]', '[]', '{}')"
    )
    with pytest.raises(ValidationError, match="closed years"):
        set_company(june_db, {"financial_year_end": "12-31"}, username="test", basis="art. 10")
    # Writing the same date again changes nothing, so it is not refused.
    assert not set_company(
        june_db, {"financial_year_end": "06-30"}, username="test", basis="art. 10"
    )


def test_what_is_not_converted_refuses(june_db):
    from komptine.biztax_fillsheet import compute_fill_sheet
    from komptine.bnb import compute_annual_accounts
    from komptine.vehicles import add_vehicle

    with pytest.raises(ValidationError, match="not supported yet"):
        compute_annual_accounts(june_db, 2026)
    with pytest.raises(ValidationError, match="not supported yet"):
        compute_fill_sheet(june_db, 2026, linked_conn=None)
    with pytest.raises(ValidationError, match="not supported yet"):
        add_vehicle(june_db, description="Car", fuel_type="diesel", acquisition_date="2025-08-01")


def test_a_part_not_converted_records_nothing_either(june_db, tmp_path):
    from komptine.bnb_import import import_prior_comparatives
    from komptine.form275f import mark_275f_filed, save_275f_filing_data, set_payment_nature

    filed = tmp_path / "filed.xbrl"  # refused before the file is read
    for record in (
        lambda: import_prior_comparatives(
            june_db, filed, year=2026, source_name=filed.name, username="test"
        ),
        lambda: save_275f_filing_data(june_db, 2026, "note", {}),
        lambda: set_payment_nature(june_db, 2026, 1, "services"),
        lambda: mark_275f_filed(june_db, 2026),
    ):
        with pytest.raises(ValidationError, match="not supported yet"):
            record()


def test_a_calendar_company_is_never_refused(db_conn):
    require_calendar_year(db_conn, "anything")


def _change_closing(conn, to="09-30"):
    set_company(conn, {"financial_year_end": to}, username="test", basis="new statutes")


def test_a_reopened_year_holds_the_closing_date(june_db):
    """Reopening keeps the snapshot, superseded: it still names an exercise by its number."""
    from komptine.year_close import reopen_year

    _two_exercises(june_db)
    _close_2025(june_db)
    reopen_year(june_db, 2025, reopened_by="test", reason="a late invoice")
    with pytest.raises(ValidationError, match="closed years"):
        _change_closing(june_db)


@pytest.mark.parametrize(
    ("held", "statement"),
    [
        (
            "answers about the wages of a year",
            "INSERT INTO wage_reconciliation_waivers"
            " (year, item_type, ref_id, amount, explanation, validated_by)"
            " VALUES (2025, 'no_payroll', '62', '900', 'no staff', 'test')",
        ),
        (
            "accepted differences with a closed year",
            "INSERT INTO integrity_waivers (year, section, account_or_grid, snapshot_value,"
            " computed_value, delta, waiver_type, reason, waived_by)"
            " VALUES (2025, 'bs', '550', '1', '2', '1', 'correction', 'why', 'test')",
        ),
        (
            "data for the 275F",
            "INSERT INTO form_275f_data (year, section_key, data)"
            " VALUES (2025, 'payment_natures', '{}')",
        ),
        (
            "a corporate tax write-off",
            "INSERT INTO tax_write_offs (year, aer_reference, enrolled_amount, computed_total,"
            " amount, entry_id, booked_year, basis, created_by)"
            " SELECT 2024, 'AER', '100', '90', '10', id, 2025, 'why', 'test'"
            " FROM journal_entries LIMIT 1",
        ),
    ],
    ids=["wages", "integrity", "275F", "tax write-off"],
)
def test_what_is_recorded_by_exercise_holds_the_closing_date(june_db, held, statement):
    _two_exercises(june_db)
    assert june_db.execute(statement).rowcount == 1
    with pytest.raises(ValidationError, match=held):
        _change_closing(june_db)


def test_a_whole_first_annuity_holds_the_closing_date(db_conn):
    """Whole in the second exercise under 31 December, it would fall in the first under 30 June."""
    from komptine.biztax import save_constitution_date

    for code, label, kind in (
        ("241", "Matériel", "asset"),
        ("2419", "Amortissements", "asset"),
        ("6302", "Dotations", "expense"),
    ):
        add_account(db_conn, code, label, kind)
    set_company(db_conn, {"name": "Jean Exemple", "legal_form": "pp"}, username="test")
    save_constitution_date(db_conn, "2025-09-15", basis="the KBO", username="test")
    _asset(db_conn, "2026-03-01", full_first_year=True)
    with pytest.raises(ValidationError, match="assets with a whole first annuity"):
        _change_closing(db_conn, "06-30")


def _calendar_trade(conn):
    """A company closing on 31 December, a customer with its rule, a sale of June 2025."""
    from komptine.matching import add_rule

    for code, label, kind in (
        ("400", "Clients", "asset"),
        ("290", "Créances à plus d'un an", "asset"),
        ("440", "Fournisseurs", "liability"),
        ("550", "Banque", "asset"),
        ("604", "Achats", "expense"),
        ("703", "Services", "income"),
    ):
        add_account(conn, code, label, kind)
    set_company(conn, {"name": "Exemple SRL", "legal_form": "app"}, username="test")
    conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Alpha NV', 'customer')")
    add_rule(conn, entity_id=1, account_code="703")
    _sale(conn, "s1", "2025-06-10", "1210.00")


def test_an_invoice_booked_unpaid_holds_the_closing_date(db_conn):
    """Booked unpaid on 31 December 2025, a sale of June 2025 would sit in exercise 2026 under
    a 30 June closing, with its revenue, though nothing settles it yet."""
    from komptine import open_items

    _calendar_trade(db_conn)
    assert open_items.book_unpaid(db_conn, 2025, username="test").booked

    with pytest.raises(ValidationError, match="invoices booked unpaid at a closing date"):
        _change_closing(db_conn, "06-30")


def test_a_closing_entry_reclassified_still_holds_the_closing_date(db_conn):
    """Moved from 400 to 290 by hand, it is still the entry book_unpaid wrote for the sale."""
    from komptine import open_items
    from komptine.journal import get_journal_entry, update_journal_entry

    _calendar_trade(db_conn)
    ((_doc, entry_id),) = open_items.book_unpaid(db_conn, 2025, username="test").booked
    entry = get_journal_entry(db_conn, entry_id)
    update_journal_entry(
        db_conn,
        entry_id,
        entry.entry_date,
        entry.journal_code,
        entry.description,
        [
            JournalEntryLine(
                "290" if line.account_code == "400" else line.account_code,
                line.debit,
                line.credit,
            )
            for line in entry.lines
        ],
    )
    db_conn.commit()

    with pytest.raises(ValidationError, match="invoices booked unpaid at a closing date"):
        _change_closing(db_conn, "06-30")


def test_an_entry_id_given_again_does_not_carry_the_closing_entry_s_identity(db_conn):
    """The closing entry deleted, SQLite gives its id to the next entry: a manual booking of
    the same invoice there is an ordinary booking, and holds nothing."""
    from komptine import open_items
    from komptine.journal import delete_journal_entry

    _calendar_trade(db_conn)
    ((_doc, closing_entry),) = open_items.book_unpaid(db_conn, 2025, username="test").booked
    delete_journal_entry(db_conn, closing_entry, "booked by hand instead", deleted_by="test")
    db_conn.commit()
    manual = _book(db_conn, "2025-06-10", "400", "703", "1210.00")
    assert manual == closing_entry  # the id is given again
    db_conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, 's1', '1210.00', '2025-06-10')",
        (manual,),
    )
    db_conn.commit()

    assert open_items.closing_link_hold(db_conn, manual, "s1") is None
    _change_closing(db_conn, "06-30")
    assert load_company(db_conn)["financial_year_end"] == "06-30"


def test_the_origin_of_the_closing_links_written_before_it_is_recorded(db_conn):
    """migrations/508: a closing link of book_unpaid gets its origin, a link made later on a
    reused entry id does not."""
    from komptine import open_items
    from komptine.db import apply_migration, shipped_path

    _calendar_trade(db_conn)
    ((_doc, closing_entry),) = open_items.book_unpaid(db_conn, 2025, username="test").booked
    db_conn.execute("UPDATE entry_document_links SET origin = NULL")
    db_conn.execute(
        "UPDATE audit_log SET created_at = '2026-01-05 10:00:00' WHERE action = 'book_unpaid'"
    )
    db_conn.execute("UPDATE entry_document_links SET created_at = '2026-01-05 10:00:00'")
    _sale(db_conn, "s2", "2025-07-10", "300.00")
    later = _book(db_conn, "2025-07-10", "400", "703", "300.00")
    db_conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date, "
        "created_at) VALUES (?, 's2', '300.00', '2025-07-10', '2026-02-01 09:00:00')",
        (later,),
    )
    db_conn.commit()

    sql = (shipped_path("migrations") / "508_entry_link_origin.sql").read_text(encoding="utf-8")
    apply_migration(db_conn, "508_entry_link_origin.sql", sql)
    origins = dict(
        db_conn.execute("SELECT document_id, origin FROM entry_document_links").fetchall()
    )
    assert origins == {"s1": "book_unpaid", "s2": None}
    assert closing_entry != later


def _migrate_origins(conn) -> dict:
    """Run migrations/508 on a database of the version before it, all written in one second."""
    from komptine.db import apply_migration, shipped_path

    second = "2026-01-05 10:00:00"
    conn.execute("UPDATE entry_document_links SET origin = NULL, created_at = ?", (second,))
    conn.execute("UPDATE audit_log SET created_at = ?", (second,))
    conn.execute("UPDATE entry_deletions SET deleted_at = ?", (second,))
    conn.commit()
    sql = (shipped_path("migrations") / "508_entry_link_origin.sql").read_text(encoding="utf-8")
    apply_migration(conn, "508_entry_link_origin.sql", sql)
    return dict(conn.execute("SELECT document_id, origin FROM entry_document_links").fetchall())


@pytest.mark.parametrize("by_hand", [True, False], ids=["audited", "unaudited"])
def test_a_reused_entry_id_linked_in_the_same_second_is_not_a_closing_link(db_conn, by_hand):
    """The closing entry deleted, its id given to a manual booking of the same invoice, linked,
    all in one second, then the upgrade: the manual link is an ordinary one."""
    from komptine import open_items
    from komptine.audit import log_audit
    from komptine.journal import delete_entry_by_hand, delete_journal_entry

    _calendar_trade(db_conn)
    ((_doc, closing_entry),) = open_items.book_unpaid(db_conn, 2025, username="test").booked
    if by_hand:  # audited: the API's DELETE and its link route
        delete_entry_by_hand(db_conn, closing_entry, username="test", reason="booked by hand")
    else:  # a writer that leaves only its entry_deletions row
        delete_journal_entry(db_conn, closing_entry, "rebooked", deleted_by="test")
    manual = _book(db_conn, "2025-06-10", "400", "703", "1210.00")
    assert manual == closing_entry  # the id is given again
    db_conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, 's1', '1210.00', '2025-06-10')",
        (manual,),
    )
    if by_hand:
        log_audit(
            db_conn,
            "test",
            "create",
            "entry_document_link",
            manual,
            {"entry_id": {"old": None, "new": manual}, "document_id": {"old": None, "new": "s1"}},
        )

    assert _migrate_origins(db_conn) == {"s1": None}
    assert open_items.closing_link_hold(db_conn, manual, "s1") is None
    _change_closing(db_conn, "06-30")
    assert load_company(db_conn)["financial_year_end"] == "06-30"


@pytest.mark.parametrize("by_hand", [True, False], ids=["audited", "unaudited"])
def test_a_closing_entry_booked_again_in_the_same_second_keeps_its_origin(db_conn, by_hand):
    """Booked unpaid, the closing entry deleted, booked unpaid again on the same id, all in one
    second: the deletion came before the second booking, which keeps its protection."""
    from komptine import open_items
    from komptine.journal import delete_entry_by_hand, delete_journal_entry

    _calendar_trade(db_conn)
    ((_doc, first),) = open_items.book_unpaid(db_conn, 2025, username="test").booked
    if by_hand:
        delete_entry_by_hand(db_conn, first, username="test", reason="booked again")
    else:
        delete_journal_entry(db_conn, first, "rebooked", deleted_by="test")
    db_conn.commit()
    ((_doc, again),) = open_items.book_unpaid(db_conn, 2025, username="test").booked
    assert again == first  # the id is given again

    assert _migrate_origins(db_conn) == {"s1": "book_unpaid"}
    assert open_items.closing_link_hold(db_conn, again, "s1") is not None
    assert open_items.book_unpaid(db_conn, 2025, username="test").booked == []


def test_a_bank_entry_named_like_a_closing_one_is_no_closing_entry(db_conn):
    """A bank entry whose description reads « Unpaid on … », unbooked, its id then taken by the
    closing entry, in one second: its deletion is no deleted closing entry."""
    from komptine import open_items
    from komptine.journal import delete_journal_entry

    _calendar_trade(db_conn)
    tx = db_conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE-TEST', '2025-11-03', '2025-11-03', '-50.00', 'Beta', 'R9', 'b', '550', 1)"
    ).lastrowid
    bank_entry = create_journal_entry(
        db_conn,
        date="2025-11-03",
        journal_code="FIN",
        description="Unpaid on 2025-12-31: reminder fee",
        lines=[
            JournalEntryLine("400", D("50.00"), D("0")),
            JournalEntryLine("550", D("0"), D("50.00")),
        ],
        bank_transaction_id=tx,
    )
    delete_journal_entry(db_conn, bank_entry, "Unbook: attribution removed")
    db_conn.commit()
    ((_doc, closing),) = open_items.book_unpaid(db_conn, 2025, username="test").booked
    assert closing == bank_entry  # the id is given again

    assert _migrate_origins(db_conn) == {"s1": "book_unpaid"}
    assert open_items.closing_link_hold(db_conn, closing, "s1") is not None
    assert open_items.book_unpaid(db_conn, 2025, username="test").booked == []


@pytest.mark.parametrize("link_by_hand", [True, False], ids=["link-audited", "link-unaudited"])
def test_one_audited_deletion_accounts_for_one_deletion_only(db_conn, link_by_hand):
    """An entry deleted by hand, the closing entry booked on its id and deleted by a writer
    that leaves no audit row, with the same name and reason, then a manual booking linked
    there, in one second: the audit row answers for the first deletion alone."""
    from komptine import open_items
    from komptine.audit import log_audit
    from komptine.journal import delete_entry_by_hand, delete_journal_entry

    _calendar_trade(db_conn)
    earlier = _book(db_conn, "2025-05-02", "604", "440", "10.00")
    delete_entry_by_hand(db_conn, earlier, username="test", reason="wrong entry")
    db_conn.commit()
    ((_doc, closing),) = open_items.book_unpaid(db_conn, 2025, username="test").booked
    assert closing == earlier
    delete_journal_entry(db_conn, closing, "wrong entry", deleted_by="test")
    manual = _book(db_conn, "2025-06-10", "400", "703", "1210.00")
    assert manual == closing
    db_conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, 's1', '1210.00', '2025-06-10')",
        (manual,),
    )
    if link_by_hand:
        log_audit(
            db_conn,
            "test",
            "create",
            "entry_document_link",
            manual,
            {"entry_id": {"old": None, "new": manual}, "document_id": {"old": None, "new": "s1"}},
        )

    assert _migrate_origins(db_conn) == {"s1": None}
    assert open_items.closing_link_hold(db_conn, manual, "s1") is None


def test_a_closing_entry_booked_twice_then_deleted_in_the_same_second_leaves_nothing(db_conn):
    """Each closing entry on that id was deleted, the last one too: the link on the entry that
    holds the id now was written by hand."""
    from komptine import open_items
    from komptine.journal import delete_journal_entry

    _calendar_trade(db_conn)
    for _ in range(2):
        ((_doc, closing),) = open_items.book_unpaid(db_conn, 2025, username="test").booked
        delete_journal_entry(db_conn, closing, "rebooked", deleted_by="test")
        db_conn.commit()
    manual = _book(db_conn, "2025-06-10", "400", "703", "1210.00")
    assert manual == closing
    db_conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, 's1', '1210.00', '2025-06-10')",
        (manual,),
    )
    assert _migrate_origins(db_conn) == {"s1": None}


def test_a_closing_link_unlinked_and_linked_again_in_the_same_second_is_an_ordinary_one(db_conn):
    """The link the human wrote again is theirs: a fresh database records no origin for it."""
    from komptine import open_items
    from komptine.audit import log_audit

    _calendar_trade(db_conn)
    ((_doc, closing_entry),) = open_items.book_unpaid(db_conn, 2025, username="test").booked
    db_conn.execute("DELETE FROM entry_document_links")
    log_audit(
        db_conn,
        "test",
        "delete",
        "entry_document_link",
        closing_entry,
        {
            "entry_id": {"old": closing_entry, "new": None},
            "document_id": {"old": "s1", "new": None},
        },
    )
    db_conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, 's1', '1210.00', '2025-06-10')",
        (closing_entry,),
    )
    assert _migrate_origins(db_conn) == {"s1": None}


def test_a_closing_link_of_the_same_second_keeps_its_origin(db_conn):
    """Nothing after book_unpaid touched its entry or its link: the origin is recorded."""
    from komptine import open_items

    _calendar_trade(db_conn)
    open_items.book_unpaid(db_conn, 2025, username="test")
    assert _migrate_origins(db_conn) == {"s1": "book_unpaid"}


def test_an_invoice_booked_by_hand_does_not_hold_the_closing_date(db_conn):
    """An OD on 604 / 440 linked to its supplier invoice is an ordinary booking, not a year end."""
    _calendar_trade(db_conn)
    entry_id = _book(db_conn, "2025-03-10", "604", "440", "605.00")
    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) VALUES ('p1', 'h-p1', 'purchase_invoice', 'Alpha NV', 'P1', "
        "'2025-03-10', '605.00', '0', '605.00', 'f.pdf', 1)"
    )
    db_conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, 'p1', '605.00', '2025-03-10')",
        (entry_id,),
    )
    db_conn.commit()

    _change_closing(db_conn, "06-30")
    assert load_company(db_conn)["financial_year_end"] == "06-30"


# --- the figures ---------------------------------------------------------------------------


def test_result_and_balance_sheet_follow_the_exercise(june_db):
    _two_exercises(june_db)
    first = profit_and_loss(june_db, *JUNE.bounds(2025))
    second = profit_and_loss(june_db, *JUNE.bounds(2026))
    assert first.result_before_tax == D("4000")
    assert second.result_before_tax == D("1700")
    # The year's tax lands on the exercise that earned it, once.
    assert [t.year for t in first.tax_details] == [2025]
    assert [t.year for t in second.tax_details] == [2026]
    assert first.tax_details[0].taxable_base == D("4000.00")
    for end in ("2025-06-30", "2026-06-30", "2025-12-31"):
        bs = balance_sheet(june_db, end)
        assert bs.total_assets == bs.total_liabilities_equity


def test_loss_is_carried_from_one_exercise_to_the_next(june_db):
    _book(june_db, "2024-07-01", "550", "100", "10000", journal="OUV")
    _book(june_db, "2025-03-01", "6100", "550", "900")
    _book(june_db, "2025-07-01", "550", "700", "1500")
    second = profit_and_loss(june_db, *JUNE.bounds(2026)).tax_details[0]
    assert second.opening_fiscal_losses == D("900.00")
    assert second.taxable_base == D("600.00")


def _asset(conn, acquired, **more):
    return add_asset(
        conn,
        label="Machine",
        asset_account="241",
        depreciation_account="6302",
        accumulated_account="2419",
        acquisition_date=acquired,
        acquisition_cost=D("3650"),
        useful_life_years=5,
        **more,
    )


def test_depreciation_is_pro_rata_from_the_purchase_to_30_june(june_db):
    _asset(june_db, "2026-06-01")
    (asset,) = list_assets(june_db)
    assert depreciation_for_year(asset, 2025) == D("0")
    assert depreciation_for_year(asset, 2026) == D("60.00")  # 730 a year x 30 / 365 days
    assert depreciation_for_year(asset, 2027) == D("730.00")
    assert sum(depreciation_for_year(asset, y) for y in range(2026, 2033)) == D("3650.00")
    assert accumulated_depreciation(asset, 2027) == D("790.00")


def test_depreciation_moves_result_and_balance_sheet_together(june_db):
    _two_exercises(june_db)
    _asset(june_db, "2025-07-01")
    _book(june_db, "2025-07-01", "241", "550", "3650")
    assert profit_and_loss(june_db, *JUNE.bounds(2025)).result_before_tax == D("4000")
    assert profit_and_loss(june_db, *JUNE.bounds(2026)).result_before_tax == D("970")
    bs = balance_sheet(june_db, "2026-06-30")
    assert bs.total_assets == bs.total_liabilities_equity


# --- closing and its locks -----------------------------------------------------------------


def _close_2025(conn):
    from komptine.year_close import close_year

    close_year(conn, 2025, "test", force_warnings=True)


def test_closing_locks_the_exercise_and_not_the_calendar_year(june_db):
    from komptine.year_close import integrity_check

    _two_exercises(june_db)
    _close_2025(june_db)
    assert integrity_check(june_db, 2025)["diffs"] == []
    with pytest.raises(YearClosedError):
        _book(june_db, "2025-06-30", "6100", "550", "1")
    with pytest.raises(YearClosedError):
        _book(june_db, "2024-07-01", "6100", "550", "1")
    _book(june_db, "2025-07-01", "6100", "550", "1")
    _book(june_db, "2025-12-31", "6100", "550", "1")


def test_triggers_lock_the_exercise_under_raw_sql(june_db):
    """The database refuses by itself, on both sides of 30 June."""
    _two_exercises(june_db)
    _close_2025(june_db)
    insert = (
        "INSERT INTO journal_entries (entry_date, journal_code, description) VALUES (?, 'OD', 'x')"
    )
    for date in ("2024-07-01", "2024-12-31", "2025-06-30"):
        with pytest.raises(sqlite3.IntegrityError, match="closed fiscal year"):
            june_db.execute(insert, (date,))
    for date in ("2024-06-30", "2025-07-01"):
        june_db.execute(insert, (date,))
    with pytest.raises(sqlite3.IntegrityError, match="closed fiscal year"):
        june_db.execute(
            "UPDATE journal_entries SET entry_date = '2025-06-30' WHERE entry_date = '2025-07-01'"
        )
    with pytest.raises(sqlite3.IntegrityError, match="closed fiscal year"):
        june_db.execute("DELETE FROM journal_entries WHERE entry_date = '2025-06-30'")


def test_snapshot_keeps_the_four_quarters_of_the_exercise(june_db):
    import json

    _two_exercises(june_db)
    _close_2025(june_db)
    row = june_db.execute("SELECT vat_snapshots_json AS v FROM year_snapshots").fetchone()
    periods = [(v["year"], v["period"]) for v in json.loads(row["v"])]
    assert periods == [(2024, 3), (2024, 4), (2025, 1), (2025, 2)]


def test_audit_reads_the_exercise(june_db):
    from komptine.audit import run_audit

    _two_exercises(june_db)
    failed = [
        c.key for c in run_audit(june_db, 2025).checks if not c.passed and c.severity == "error"
    ]
    assert failed == []


def test_doctor_opens_on_the_exercise_that_is_over(june_db):
    from komptine.doctor import default_year, diagnose

    _two_exercises(june_db)
    today = datetime.date(2025, 8, 1)
    assert default_year(june_db, today) == 2025
    diagnosis = diagnose(june_db, 2026, today=today, linked_conn=None)
    assert {s.step: s.status for s in diagnosis.steps}["07"] == "not_yet"
    assert "2026" in str(diagnosis.steps[6].findings[0].message)


def test_an_exercise_that_is_over_asks_for_its_wage_redistribution(june_db, monkeypatch):
    """Closed on 30 June 2025, exercise 2025 is no longer running in the rest of 2025."""
    from click.testing import CliRunner

    from komptine.audit import _check_wage_redistribution
    from komptine.cli import main

    add_account(june_db, "62", "Rémunérations", "expense")
    _book(june_db, "2025-03-01", "62", "550", "900")
    _book(june_db, "2025-08-01", "62", "550", "300")
    last_day = _check_wage_redistribution(june_db, today=datetime.date(2025, 6, 30))
    assert last_day.passed and "2025: 900 still running" in str(last_day.details)
    over = _check_wage_redistribution(june_db, today=datetime.date(2025, 7, 1))
    assert not over.passed and "2025: 900" in str(over.details)
    assert "2026" not in str(over.details)  # the exercise that began on 1 July

    class September(datetime.date):
        @classmethod
        def today(cls):
            return cls(2025, 9, 1)

    monkeypatch.setattr(datetime, "date", September)
    monkeypatch.setattr("komptine.cli._get_conn", lambda ctx: june_db)
    result = CliRunner().invoke(main, ["wage", "status"])
    assert result.exit_code == 0, result.output
    ended, running = result.output.strip().splitlines()
    assert ended.startswith("2025") and "UNRESOLVED" in ended
    assert running.startswith("2026") and "still running" in running


def test_the_handover_covers_the_lost_vat_written_off_in_its_exercise(june_db):
    """Lost VAT is written off on 31 December of its expiry year, a calendar year: exercise
    2026 holds 31 December 2025, and the pool of 2026 belongs to exercise 2027."""
    from komptine.doctor import books_fingerprint

    _two_exercises(june_db)
    entry = june_db.execute("SELECT MIN(id) FROM journal_entries").fetchone()[0]

    def decisions(expiry_year):
        doc_id = f"lapsed-{expiry_year}"
        june_db.execute(
            "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer,"
            " document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat,"
            " source_file) VALUES (?, ?, 'purchase_invoice', 'Alpha NV', ?, ?, '100', '21',"
            " '121', 'f.pdf')",
            (doc_id, doc_id, doc_id, f"{expiry_year - 3}-05-01"),
        )
        return (
            (
                "INSERT INTO lost_deduction_confirmations"
                " (document_id, expiry_year, basis, confirmed_by) VALUES (?, ?, 'b', 'test')",
                (doc_id, expiry_year),
            ),
            (
                "INSERT INTO lost_vat_rate_overrides (document_id, rate, basis, decided_by)"
                " VALUES (?, '0.5', 'b', 'test')",
                (doc_id,),
            ),
            (
                "INSERT INTO vat_write_offs (expiry_year, amount, deductible_amount, dna_amount,"
                " document_count, breakdown_json, entry_id, basis, created_by)"
                " VALUES (?, '21', '0', '21', 1, '[]', ?, 'b', 'test')",
                (expiry_year, entry),
            ),
        )

    for expiry_year, reopens in ((2026, False), (2025, True)):
        for statement, params in decisions(expiry_year):
            before = books_fingerprint(june_db, 2026, "09")
            june_db.execute(statement, params)
            changed = books_fingerprint(june_db, 2026, "09") != before
            assert changed is reopens, (expiry_year, statement)


# --- migration -----------------------------------------------------------------------------


def test_migration_gives_the_triggers_of_the_schema():
    """An older database gets, by migration 507, the triggers a new one is created with."""

    from komptine.db import get_memory_connection, init_db, migrate, shipped_path

    def triggers(conn):
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master"
            " WHERE type = 'trigger' AND name LIKE '%closed_year%'"
        )
        return {r["name"]: " ".join(r["sql"].replace("IF NOT EXISTS ", "").split()) for r in rows}

    fresh, older = get_memory_connection(), get_memory_connection()
    init_db(fresh)
    init_db(older)
    for name in triggers(older):
        older.execute(f"DROP TRIGGER {name}")
    older.execute("INSERT INTO _migrations (name) VALUES ('100_other.sql')")
    migrate(older, shipped_path("migrations"))
    assert triggers(older) == triggers(fresh) and len(triggers(fresh)) == 6


# --- the web pages and exports -------------------------------------------------------------


def _web(tmp_path, monkeypatch, closing_date):
    """A client over the same two exercises, for a company closing on ``closing_date``."""
    from fastapi.testclient import TestClient

    from komptine.accounts import seed_accounts
    from komptine.api import create_app
    from tests.test_dashboard import _make_local_get_connection, apply_schema

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    fake = _make_local_get_connection(tmp_path / f"web_{closing_date}.db")
    for module in ("db", "api", "dashboard"):
        monkeypatch.setattr(f"komptine.{module}.get_connection", fake)
    conn = fake()
    apply_schema(conn)
    seed_accounts(conn, shipped_path("data", "pcmn_accounts.csv"))
    set_company(conn, {"name": "Exemple SRL", "legal_form": "app"}, username="test")
    if closing_date != "12-31":
        set_company(conn, {"financial_year_end": closing_date}, username="test", basis="art. 10")
    held = {r["code"] for r in conn.execute("SELECT code FROM accounts WHERE is_active = 1")}
    if "6100" not in held:
        add_account(conn, "6100", "Loyer", "expense")
    _two_exercises(conn)
    conn.commit()
    conn.close()
    return TestClient(create_app(), raise_server_exceptions=False)


def _pages():
    from komptine.dashboard import router

    pages = sorted(
        {r.path for r in router.routes if "GET" in (r.methods or ()) and "{" not in r.path}
    )
    assert len(pages) > 40, "the routes were not found: nothing would be tested"
    return pages


#: What is not computed yet for another closing date: refused, with the reason.
_REFUSED = {
    "/dashboard/biztax.pdf",
    "/dashboard/biztax/fill-sheet",
    "/dashboard/export/annual-accounts.html",
    "/dashboard/export/annual-accounts.xbrl",
    "/dashboard/form-275f",
    "/dashboard/form-275f.pdf",
    "/dashboard/form-275f.xlsx",
    "/dashboard/form-275u",
    "/dashboard/form-275u.pdf",
    "/dashboard/form-275u.xlsx",
}


def test_every_other_page_works_for_a_june_closing_as_for_a_december_one(tmp_path, monkeypatch):
    def statuses(closing_date):
        client = _web(tmp_path, monkeypatch, closing_date)
        return {p: client.get(p, params={"year": 2026}, follow_redirects=False) for p in _pages()}

    june, december = statuses("06-30"), statuses("12-31")
    differ = {p for p in june if june[p].status_code != december[p].status_code}
    assert differ <= _REFUSED
    for path in _REFUSED:
        assert june[path].status_code in (400, 409), path
        assert "not supported yet for a financial year closing on 06-30" in june[path].text, path


def test_pages_and_exports_carry_the_exercise_dates(tmp_path, monkeypatch):
    client = _web(tmp_path, monkeypatch, "06-30")
    page = client.get("/dashboard/balance-sheet", params={"year": 2026}).text
    assert "2026-06-30" in page and "2026-12-31" not in page
    page = client.get("/dashboard/pnl", params={"year": 2026}).text
    assert "from=2025-07-01&to=2026-06-30" in page.replace("&amp;", "&")
    page = client.get("/dashboard/export", params={"year": 2026}).text
    assert "only available for a year closing on 31 December" in page
    good = client.get("/export/pnl.xlsx", params={"from": "2025-07-01", "to": "2026-06-30"})
    assert good.status_code == 200
    calendar = client.get("/export/pnl.xlsx", params={"from": "2025-01-01", "to": "2025-12-31"})
    assert calendar.status_code == 400
    assert client.get("/export/balance-sheet.xlsx?date=2026-06-30").status_code == 200
    assert client.get("/export/balance-sheet.xlsx?date=2026-12-31").status_code == 400


def test_a_long_first_exercise_needs_a_31_december_closing(tmp_path, monkeypatch):
    route, body = "/company-info/pnl_year_groups", {"value": "[[2025, 2026]]"}
    june = _web(tmp_path, monkeypatch, "06-30")
    refused = june.put(route, json=body)
    assert refused.status_code == 400
    assert "not supported yet for a financial year closing on 06-30" in refused.json()["detail"]
    assert june.get(route).status_code == 404
    assert _web(tmp_path, monkeypatch, "12-31").put(route, json=body).status_code == 200


def test_cli_records_the_closing_date(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from komptine.cli import main
    from tests.test_dashboard import _make_local_get_connection, apply_schema

    fake = _make_local_get_connection(tmp_path / "cli.db")
    conn = fake()
    apply_schema(conn)
    conn.commit()
    conn.close()
    monkeypatch.setattr("komptine.cli._get_conn", lambda ctx: fake())
    args = ["company", "set", "--year-end", "06-30", "--username", "test"]
    refused = CliRunner().invoke(main, args)
    assert refused.exit_code == 1 and "basis" in refused.output
    done = CliRunner().invoke(main, [*args, "--basis", "art. 10 of the statutes"])
    assert done.exit_code == 0 and "financial_year_end: — → 06-30" in done.output


# --- komptine's VAT filing: quarters read by exercise -------------------------------------


def _vat_filing_from(conn, start: str, end: str | None = None):
    from komptine.vat_filing import enable_vat_filing, end_vat_filing

    enable_vat_filing(conn, start=start, basis="komptine files", username="test")
    if end is not None:
        end_vat_filing(conn, from_quarter=end, basis="an accountant files", username="test")
    conn.commit()


def test_the_end_of_the_vat_filing_does_not_move_into_a_closed_exercise(june_db):
    """2025-Q4 belongs to exercise 2026 (July 2025 to June 2026): its engine stays."""
    from komptine.vat_filing import end_vat_filing
    from komptine.year_close import close_year

    _vat_filing_from(june_db, "2025-Q3", end="2026-Q1")
    close_year(june_db, 2026, "test", force_warnings=True)

    with pytest.raises(ValidationError, match="2026 is closed"):
        end_vat_filing(june_db, from_quarter="2025-Q4", basis="moved earlier", username="test")
    with pytest.raises(ValidationError, match="2026 is closed"):
        end_vat_filing(june_db, from_quarter="2026-Q2", basis="moved later", username="test")


def test_the_vat_filing_starts_after_a_closed_exercise_in_the_same_calendar_year(june_db):
    """Exercise 2025 ends on 30 June 2025: from 2025-Q3 on, no quarter of it changes engine."""
    from komptine.vat_filing import enable_vat_filing, filing_mode

    _close_2025(june_db)
    with pytest.raises(ValidationError, match="2025 is closed"):
        enable_vat_filing(june_db, start="2025-Q2", basis="komptine files", username="test")
    _vat_filing_from(june_db, "2025-Q3")
    assert filing_mode(june_db).start == (2025, 3)


# --- the year end of an exercise closing on 30 June ---------------------------------------


@pytest.fixture
def june_trade(june_db):
    """« Exemple SRL » (30 June) with one customer, its rule, and sales in two exercises."""
    from komptine.matching import add_rule

    for code, label, kind in (
        ("400", "Clients", "asset"),
        ("409", "Réductions de valeur", "asset"),
        ("604", "Achats de marchandises", "expense"),
        ("703", "Services", "income"),
    ):
        add_account(june_db, code, label, kind)
    june_db.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE-TEST', 'EUR', '550')"
    )
    june_db.execute("INSERT INTO entities (name, entity_type) VALUES ('Alpha NV', 'customer')")
    june_db.commit()
    add_rule(june_db, entity_id=1, account_code="703")
    june_db.commit()
    _book(june_db, "2024-07-01", "550", "100", "10000", journal="OUV")
    _book(june_db, "2024-09-10", "550", "700", "5000")
    return june_db


def _sale(conn, doc_id, day, gross, *, due=None):
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, due_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, 'sale_invoice', 'Alpha NV', ?, ?, ?, ?, '0', ?, 'f.pdf', 1)",
        (doc_id, "hash-" + doc_id, doc_id.upper(), day, due, gross, gross),
    )
    conn.commit()


def _entry_dates(conn, entry_id):
    return conn.execute(
        "SELECT entry_date FROM journal_entries WHERE id = ?", (entry_id,)
    ).fetchone()["entry_date"]


def test_an_invoice_unpaid_on_30_june_is_booked_then_and_settled_in_the_next_exercise(
    june_trade,
):
    from komptine import open_items
    from komptine.matching import auto_book_bank_to_account

    _sale(june_trade, "s1", "2025-06-10", "1210.00")
    _sale(june_trade, "s2", "2025-12-10", "500.00")  # exercise 2026: not unpaid on 30 June
    assert open_items.closing_span(june_trade, 2026) == ("2025-07-01", "2026-06-30")
    assert [d.document_id for d in open_items.unpaid_at_closing(june_trade, 2025)] == ["s1"]

    result = open_items.book_unpaid(june_trade, 2025, username="test")
    ((_doc, entry),) = result.booked
    assert _entry_dates(june_trade, entry) == "2025-06-30"
    assert profit_and_loss(june_trade, *JUNE.bounds(2025)).result_before_tax == D("6210")

    june_trade.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE-TEST', '2025-07-15', '2025-07-15', '1210.00', 'Alpha NV', 'R1', 'b', "
        "'550', 1)"
    )
    june_trade.commit()
    settled = auto_book_bank_to_account(june_trade, year=2026, username="test").settled
    assert [(s.document_id, s.account_code) for s in settled] == [("s1", "400")]
    # Paid in July, it stays in the exercise that sold it, once.
    assert profit_and_loss(june_trade, *JUNE.bounds(2026)).result_before_tax == D("0")
    assert open_items.inconsistencies(june_trade) == []


def test_booking_the_unpaid_invoices_checks_the_exercise_not_the_calendar_year(june_trade):
    from komptine import open_items

    _close_2025(june_trade)  # exercise 2025: to 30 June 2025
    _sale(june_trade, "s1", "2026-03-10", "800.00")
    # Exercise 2026 starts in calendar 2025, which holds the closed exercise's last months.
    result = open_items.book_unpaid(june_trade, 2026, username="test")
    assert [_entry_dates(june_trade, e) for _d, e in result.booked] == ["2026-06-30"]
    with pytest.raises(YearClosedError):
        open_items.book_unpaid(june_trade, 2025, username="test")


def test_the_stock_is_booked_on_30_june(june_trade):
    from komptine import year_end

    _book(june_trade, "2025-03-01", "604", "550", "2000")
    assert year_end.stock_question_due(june_trade, 2025)
    answer = year_end.set_stock(
        june_trade, 2025, counts={"goods": D("700")}, basis="count of 30 June", username="test"
    )
    assert _entry_dates(june_trade, answer.entry_id) == "2025-06-30"
    assert profit_and_loss(june_trade, *JUNE.bounds(2025)).result_before_tax == D("3700")


def test_a_taxed_write_down_starts_the_reserve_of_the_exercise_from_zero(june_trade):
    from komptine import open_items, year_end
    from komptine.biztax import compute_tax_return

    _sale(june_trade, "old", "2025-02-10", "3000.00", due="2025-03-10")
    open_items.book_unpaid(june_trade, 2025, username="test")
    assert [i.document_id for i in year_end.receivables_to_review(june_trade, 2025)] == ["old"]

    done = year_end.set_write_down(
        june_trade,
        "old",
        2025,
        amount=D("1000"),
        reason="no answer from the customer",
        tax_treatment="taxed",
        tax_basis="no event particular to this receivable",
        username="test",
    )
    assert _entry_dates(june_trade, done.entry_id) == "2025-06-30"
    fiscal = compute_tax_return(june_trade, 2025).fiscal_tax
    assert (fiscal.taxed_write_downs_start, fiscal.taxed_write_downs_end) == (
        D("0.00"),
        D("1000.00"),
    )
    assert fiscal.taxable_base == fiscal.pretax_result + D("1000.00")
    assert [w.document_id for w in year_end.write_downs_standing(june_trade, "2025-06-30")] == [
        "old"
    ]
    assert year_end.write_downs_standing(june_trade, "2025-06-29") == ()


def test_the_doctor_names_the_closing_date_of_the_exercise(june_trade):
    from komptine.doctor import _year_end_answers

    _book(june_trade, "2025-03-01", "604", "550", "2000")
    texts = " ".join(f.message for f in _year_end_answers(june_trade, 2025))
    assert "30 June 2025" in texts and "31 December" not in texts


def test_a_year_end_answer_holds_the_closing_date(june_trade):
    from komptine import year_end

    year_end.set_provisions(june_trade, 2025, items=None, basis="none pending", username="test")
    with pytest.raises(ValidationError, match="stock or provisions answered"):
        set_company(
            june_trade, {"financial_year_end": "12-31"}, username="test", basis="new statutes"
        )


# --- VAT decisions and locks beside a closing date of 30 June -----------------------------


def test_a_vat_rate_is_locked_through_the_closing_date_not_31_december(june_trade):
    """Exercise 2025 closed: a deduction rate may start on 1 July 2025, not before."""
    from komptine.accounts import set_vat_deductibility

    add_account(june_trade, "6154", "Abonnements", "expense")
    _close_2025(june_trade)

    def decide(day):
        set_vat_deductibility(
            june_trade, "6154", D("0.5"), effective_from=day, basis="half use", username="test"
        )

    with pytest.raises(ValidationError, match="locked through 2025-06-30"):
        decide("2025-06-30")
    decide("2025-07-01")


def test_a_document_is_in_a_locked_period_by_its_exercise(june_trade):
    from komptine.documents import _locked_period_check

    _close_2025(june_trade)
    is_locked = _locked_period_check(june_trade)
    assert is_locked("2025-06-30") and is_locked("2024-07-01")
    assert not is_locked("2025-07-01") and not is_locked("2024-06-30")


# --- the hold on locked years, and whole annuities ------------------------------------------


def _paid_sale(conn, doc_id, sold, paid):
    """A sale of 1,210.00 dated ``sold``, matched to its payment of ``paid``, not booked."""
    _sale(conn, doc_id, sold, "1210.00")
    tx = conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE-TEST', ?, ?, '1210.00', 'Alpha NV', ?, 'b', '550', 1)",
        (paid, paid, "R-" + doc_id),
    ).lastrowid
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '1210.00')",
        (tx, doc_id),
    )
    conn.commit()
    return tx


def test_the_years_a_write_reaches_are_exercises(june_trade):
    from komptine.locked_years import years_read_through

    tx = _paid_sale(june_trade, "s1", "2025-06-10", "2025-08-01")
    entry = create_journal_entry(
        june_trade,
        "2025-08-01",
        "FIN",
        "Alpha NV",
        [
            JournalEntryLine(account_code="550", debit=D("1210"), credit=D("0")),
            JournalEntryLine(account_code="703", debit=D("0"), credit=D("1210")),
        ],
        bank_transaction_id=tx,
    )
    # One calendar year, two exercises.
    assert years_read_through(june_trade, entry_ids=[entry]) == {2025, 2026}
    assert years_read_through(june_trade, document_ids=["s1"]) == {2025, 2026}


def test_a_filed_exercise_answers_for_its_document_paid_in_the_next_one(june_trade):
    from komptine.journal import (
        _filed_years_its_documents_answer_for,
        _years_a_new_entry_reaches,
    )

    tx = _paid_sale(june_trade, "s1", "2025-06-10", "2025-08-01")
    june_trade.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2025, '2025-12-01', 'test')"
    )
    # Matched without the filed-year override: the filed exercise answers for nothing.
    assert _filed_years_its_documents_answer_for(june_trade, "2025-08-01", tx) == frozenset()
    june_trade.execute(
        "INSERT INTO audit_log (username, action, entity_type, entity_id, changes) "
        "VALUES ('test', 'filed_year_override', 'bank_transaction', ?, ?)",
        (str(tx), '{"document_id": {"old": null, "new": "s1"}, "reason": "late invoice"}'),
    )
    assert _filed_years_its_documents_answer_for(june_trade, "2025-08-01", tx) == {2025}
    # Paid before 30 June, the document is of the entry's own exercise.
    assert _filed_years_its_documents_answer_for(june_trade, "2025-06-20", tx) == frozenset()
    assert _years_a_new_entry_reaches(june_trade, "2025-08-01", None) == {2026}


def test_grid_83_leaves_out_the_documents_of_a_closed_exercise_only(june_trade):
    from komptine.fixed_assets import _outside_grid_83

    _close_2025(june_trade)
    before = _paid_sale(june_trade, "p1", "2025-06-10", "2025-06-20")
    after = _paid_sale(june_trade, "p2", "2025-07-10", "2025-07-20")
    for doc_id in ("p1", "p2"):
        june_trade.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES (?, '21', '1000.00', '210.00', '82')",
            (doc_id,),
        )
    june_trade.commit()
    assert _outside_grid_83(june_trade, before).lines == []
    assert [line[0] for line in _outside_grid_83(june_trade, after).lines] == ["p2"]


def test_the_first_annuity_is_limited_in_the_exercise_the_activity_starts():
    from komptine.fixed_assets import starting_year_limits_first_annuity as limited

    assert limited("2025-09-15", "2026-03-01", JUNE)
    assert not limited("2025-07-15", "2026-03-01", JUNE)  # the first month is counted whole
    assert not limited("2025-03-01", "2025-09-01", JUNE)  # started an exercise earlier
    assert limited("2025-03-01", "2025-09-01", CALENDAR)
    assert not limited("2025-01-20", "2025-09-01", CALENDAR)
    assert not limited(None, "2025-09-01", CALENDAR)
