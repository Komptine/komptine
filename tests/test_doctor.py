"""komptine doctor: each playbook step's status from the books, and the step to work on now.

Synthetic company (``tests.test_vat_filing.Books``); the IBAN is the public ISO 13616
example the privacy guard admits.
"""

from __future__ import annotations

import datetime
import json
import sqlite3
from decimal import Decimal

import pytest
from click.testing import CliRunner

from komptine.accounts import add_account
from komptine.audit import run_audit
from komptine.biztax import save_linked_companies, save_small_company, save_sme_rate
from komptine.cli import main
from komptine.db import init_db
from komptine.doctor import (
    _AUDIT_STEP,
    _AUDIT_TODO,
    books_fingerprint,
    busiest_open_year,
    clear_done,
    default_year,
    diagnose,
    diagnosis_text,
    done_step,
    mark_done,
)
from komptine.exceptions import ValidationError
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.tax_advice import NoBooksError, publish_advice
from komptine.vat import import_submission
from komptine.vat_filing import enable_vat_filing
from tests.synthetic import fake_vat
from tests.test_vat_filing import Books

IBAN = "BE68539007547034"
COMPANY_VAT = "BE0123456749"
AFTER_2025 = datetime.date(2026, 3, 1)


@pytest.fixture
def books(db_conn):
    b = Books(db_conn)
    for key, value in (("name", "Exemple SRL"), ("legal_form", "app"), ("vat_number", COMPANY_VAT)):
        db_conn.execute(
            "INSERT OR REPLACE INTO company_info (key, value) VALUES (?, ?)", (key, value)
        )
    db_conn.commit()
    return b


def _diagnose(conn, year: int, *, today: datetime.date):
    return diagnose(conn, year, today=today, linked_conn=None)


def _steps(diagnosis) -> dict:
    return {s.step: s for s in diagnosis.steps}


def _messages(step, level=None) -> list[str]:
    return [f.message for f in step.findings if level is None or f.level == level]


def _register_bank(conn) -> None:
    conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code, label)"
        " VALUES (?, 'EUR', '550', 'Banque')",
        (IBAN,),
    )


def _tx(conn, tx_id: int, day: str, amount: str, *, book_to: str | None = None) -> None:
    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, currency, tx_date, booking_date,"
        " amount, counterparty_name, account_code, import_batch)"
        " VALUES (?, ?, 'EUR', ?, ?, ?, 'X', '550', 't')",
        (tx_id, IBAN, day, day, amount),
    )
    if book_to is not None:
        value = abs(Decimal(amount))
        bank, other = (
            JournalEntryLine("550", value, Decimal("0")),
            JournalEntryLine(book_to, Decimal("0"), value),
        )
        if Decimal(amount) < 0:
            bank, other = (
                JournalEntryLine("550", Decimal("0"), value),
                JournalEntryLine(book_to, value, Decimal("0")),
            )
        create_journal_entry(conn, day, "FIN", "t", [other, bank], bank_transaction_id=tx_id)


def _entry(conn, day: str, journal: str, *lines: tuple[str, str, str]) -> int:
    return create_journal_entry(
        conn,
        day,
        journal,
        "t",
        [JournalEntryLine(code, Decimal(d), Decimal(c)) for code, d, c in lines],
    )


def _opening(conn, day: str) -> None:
    add_account(conn, "1109", "Apport disponible", "equity")
    _entry(conn, day, "OUV", ("550", "1000", "0"), ("1109", "0", "1000"))


def _close(conn, year: int) -> None:
    conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json,"
        " trial_balance_json, vat_snapshots_json) VALUES (?, '2026-04-01', ?, '{}', '{}', '{}')",
        (year, json.dumps({"assets": [], "liabilities_equity": []})),
    )


# ---------------------------------------------------------------------------
# Steps 01–02
# ---------------------------------------------------------------------------


def test_a_new_company_starts_with_its_opening_balance(books):
    diagnosis = _diagnose(books.conn, 2025, today=AFTER_2025)
    steps = _steps(diagnosis)
    assert steps["01"].status == "check"  # address and contact, constitution date
    assert steps["02"].status == "todo"
    assert "no opening entry (journal OUV) on 2025-01-01" in _messages(steps["02"])[0]
    assert steps["03"].status == "todo"
    # Nothing read or booked yet is work to do, never a step done.
    assert steps["04"].status == "todo"
    assert "no invoice or receipt dated 2025 yet" in _messages(steps["04"], "todo")
    assert steps["05"].status == "todo"
    assert "no bank movement of 2025 to match and book yet" in _messages(steps["05"], "todo")
    assert diagnosis.next == "02"
    assert [s.step for s in diagnosis.steps] == [f"{n:02d}" for n in range(1, 11)]


def test_a_company_constituted_in_the_year_has_no_previous_year(books):
    books.conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('constitution_date', '2025-03-01')"
    )
    steps = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))
    assert steps["02"].status == "not_applicable"
    assert not any("constitution date" in m for m in _messages(steps["01"]))


def test_the_opening_entry_is_checked(books):
    add_account(books.conn, "1109", "Apport disponible", "equity")
    add_account(books.conn, "499", "Compte d'attente", "liability")
    create_journal_entry(
        books.conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("2400", Decimal("1000"), Decimal("0")),
            JournalEntryLine("550", Decimal("500"), Decimal("0")),
            JournalEntryLine("1109", Decimal("0"), Decimal("1200")),
            JournalEntryLine("499", Decimal("0"), Decimal("300")),
        ],
    )
    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["02"]
    todo = _messages(step, "todo")
    assert any("leaves -300 on 499" in m or "leaves -300.00 on 499" in m for m in todo), todo
    assert any("the register is empty" in m for m in todo)
    assert any("no comparatives for 2024" in m for m in _messages(step, "check"))


def test_a_stray_entry_of_last_december_is_not_last_years_books(books):
    """The first statement of 2025 starts mid-December: its 2024 lines get booked, but
    komptine does not keep 2024 — the opening checks still apply."""
    _register_bank(books.conn)
    _tx(books.conn, 1, "2024-12-30", "-12.00", book_to="6100")
    _tx(books.conn, 2, "2025-01-10", "-100.00", book_to="6100")

    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["02"]

    assert step.status == "todo"
    todo = _messages(step, "todo")
    assert todo[0].startswith(
        "1 journal entry dated before 2025-01-01 (the first on 2024-12-30), but Komptine does"
        " not keep 2024 from an opening of its own"
    )
    assert "count twice once the opening of 2025 is loaded" in todo[0]
    assert "no opening entry (journal OUV) on 2025-01-01" in todo[1]


def test_a_constitution_last_year_does_not_make_its_stray_entries_its_books(books):
    """Constituted in March 2024, kept elsewhere that year, 2025 opened from its filed
    accounts: the December lines of the first 2025 statement are no books of 2024 komptine
    keeps, and 2024 is not pending."""
    books.conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('constitution_date', '2024-03-01')"
    )
    _register_bank(books.conn)
    _opening(books.conn, "2025-01-01")
    _tx(books.conn, 1, "2024-12-30", "-12.00", book_to="6100")
    _tx(books.conn, 2, "2025-01-10", "-100.00", book_to="6100")
    _tx(books.conn, 3, "2025-02-10", "-100.00", book_to="6100")

    diagnosis = _diagnose(books.conn, 2025, today=AFTER_2025)

    step = _steps(diagnosis)["02"]
    assert step.status == "todo"
    assert _messages(step, "todo")[0].startswith("1 journal entry dated before 2025-01-01")
    assert diagnosis.earlier_pending is None
    assert default_year(books.conn, AFTER_2025) == 2025


@pytest.mark.parametrize("first_entry", ["2024-06-03", "2024-07-01", "2024-11-18"])
def test_the_year_of_the_constitution_is_kept_whatever_the_delay_before_its_first_entry(
    books, first_entry
):
    """A first booking more than 31 days after the deed does not make the year « not
    kept »: step 02 does not ask to remove its entries, and its year end comes."""
    books.conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('constitution_date', '2024-05-10')"
    )
    add_account(books.conn, "100", "Capital", "equity")
    _entry(books.conn, first_entry, "OD", ("550", "18600", "0"), ("100", "0", "18600"))
    _entry(books.conn, "2024-12-01", "OD", ("550", "5000", "0"), ("700", "0", "5000"))
    _entry(books.conn, "2025-03-01", "OD", ("550", "7000", "0"), ("700", "0", "7000"))

    diagnosis = _diagnose(books.conn, 2025, today=AFTER_2025)

    step = _steps(diagnosis)["02"]
    assert step.status == "todo"
    assert _messages(step) == [
        "the books continue from 2024 in Komptine, whose year end is not finished: finish 2024"
        " first — 2025 opens on its closing balances, so no opening entry is loaded for it"
    ]
    assert diagnosis.earlier_pending == 2024
    assert default_year(books.conn, AFTER_2025) == 2024


def test_the_books_continue_from_a_year_closed_in_komptine(books):
    _opening(books.conn, "2024-01-01")
    _close(books.conn, 2024)

    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["02"]

    assert step.status == "done"
    assert _messages(step) == ["the books continue from 2024, closed in Komptine"]


def test_the_books_continue_from_an_open_year_kept_in_komptine(books):
    """No opening entry is asked for over the books of a year komptine keeps; that year's
    year end comes first, then its closing is still open to change."""
    _opening(books.conn, "2024-01-01")
    _entry(books.conn, "2024-06-30", "OD", ("6100", "10", "0"), ("550", "0", "10"))

    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["02"]
    assert step.status == "todo"
    assert _messages(step) == [
        "the books continue from 2024 in Komptine, whose year end is not finished: finish 2024"
        " first — 2025 opens on its closing balances, so no opening entry is loaded for it"
    ]

    mark_done(books.conn, 2024, "09", note="sent", username="agent", today=AFTER_2025)
    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["02"]
    assert step.status == "check"
    assert "which is not closed" in _messages(step, "check")[0]


# ---------------------------------------------------------------------------
# Steps 03–05
# ---------------------------------------------------------------------------


def test_bank_months_and_bookings(books):
    _register_bank(books.conn)
    _tx(books.conn, 1, "2025-01-10", "-100.00", book_to="6100")  # needs a document
    _tx(books.conn, 2, "2025-02-10", "-50.00")  # not booked
    steps = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))

    bank = steps["03"]
    assert bank.status == "check"
    assert (
        f"550 {IBAN}: no movement in Mar, Apr, May, Jun, Jul, Aug, Sep, Oct, Nov, Dec 2025"
        in (_messages(bank, "check")[0])
    )
    assert "550: -100.00 in Komptine on 2025-12-31" in _messages(bank, "info")[0]

    bookings = steps["05"]
    todo = _messages(bookings, "todo")
    assert any("1 bank transactions have no journal entry" in m for m in todo), todo
    assert any("1 booked movement(s) of 2025 need a document" in m for m in todo), todo


def _statement(conn, key: str, opening: str, closing: str, movements: int = 0) -> None:
    conn.execute(
        "INSERT INTO bank_statements (bank_account, currency, statement_key, number,"
        " opening_date, opening_balance, closing_date, closing_balance, movements,"
        " import_batch) VALUES (?, 'EUR', ?, ?, ?, '0.00', ?, '0.00', ?, 't')",
        (IBAN, key, key, opening, closing, movements),
    )


def test_a_statement_without_movements_is_a_quiet_month(books):
    """An empty statement is not reported as a month without statement."""
    _register_bank(books.conn)
    assert f"550 {IBAN}: no movement imported for 2025" in _messages(
        _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["03"], "todo"
    )
    _statement(books.conn, "s1", "2025-01-01", "2025-01-31")  # a statement file's, empty
    bank = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["03"]
    assert bank.status == "check"  # the statements are in: not « nothing imported »
    _tx(books.conn, 1, "2025-02-10", "-100.00")
    # CODA: the April statement opens on the date of February's balance, March was quiet.
    _statement(books.conn, "s2", "2025-02-28", "2025-04-30", movements=1)
    _tx(books.conn, 2, "2025-04-10", "-50.00")
    bank = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["03"]
    assert bank.status == "check"
    assert (
        f"550 {IBAN}: no movement in May, Jun, Jul, Aug, Sep, Oct, Nov, Dec 2025"
        in (_messages(bank, "check")[0])
    )


def test_a_statement_s_opening_day_belongs_to_the_one_before(books):
    """A January statement opening on 31 December does not say December was quiet."""
    _register_bank(books.conn)
    for month in range(1, 12):
        _tx(books.conn, month, f"2025-{month:02d}-10", "-1.00")
    _statement(books.conn, "s1", "2025-12-31", "2026-01-31", movements=1)
    bank = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["03"]
    assert f"550 {IBAN}: no movement in Dec 2025" in _messages(bank, "check")[0]


def test_documents_step(books):
    books.doc("purchase_invoice", [("0.21", "100.00", "21.00", "82")], entity=books.supplier)
    off = books.doc("purchase_invoice", [("0.21", "100.00", "21.00", "82")], entity=books.supplier)
    books.conn.execute("UPDATE documents SET amount_incl_vat = '130.00' WHERE id = ?", (off,))
    books.doc("sale_invoice", [("0.21", "10.00", "2.10", "03")], addressee=None)
    no_lines = books.doc("purchase_invoice", [], entity=books.supplier)
    books.conn.execute("UPDATE documents SET vat_amount = '21.00' WHERE id = ?", (no_lines,))
    books.conn.execute(
        "INSERT INTO document_files (id, filename, file_size) VALUES ('f00d', 'scan.pdf', 10)"
    )
    books.conn.execute("UPDATE documents SET document_date = '2025-08-15'")

    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["04"]
    assert step.status == "todo"
    todo = _messages(step, "todo")
    assert any("1 stored file(s) not read" in m for m in todo), todo
    assert any("1 document(s) wait for their addressee" in m for m in todo), todo
    assert any("Documents with VAT but no VAT lines" in m for m in todo), todo
    assert any(f"(e.g. {off})" in m for m in _messages(step, "check"))
    assert not any("failed a billed API reading" in m for m in todo), todo


def test_documents_step_names_the_files_whose_billed_reading_failed(books):
    """doc ingest --read never reads them again unasked: doctor says how to read them."""
    books.conn.execute(
        "INSERT INTO document_files (id, filename, file_size) VALUES ('f00d', 'scan.pdf', 10)"
    )
    books.conn.execute(
        "INSERT INTO document_read_failures (file_id, model, calls, input_tokens,"
        " output_tokens, cache_write_tokens, cache_read_tokens, cost_usd, cost_known, error,"
        " import_batch) VALUES ('f00d', 'm', 1, 10, 10, 0, 0, '0.01', 1, 'refused', 'b1')"
    )

    found = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["04"].findings
    failed = [f for f in found if "1 of them failed a billed API reading" in f.message]
    assert len(failed) == 1, [f.message for f in found]
    assert "--retry-failed" in failed[0].command


def _audit(monkeypatch, *failures: tuple[str, str, str]) -> None:
    """``run_audit`` failing exactly these checks: (key, scope, severity)."""
    from komptine.audit import AuditCheck, AuditResult

    checks = []
    for key, scope, severity in failures:
        check = AuditCheck(key, False, severity, f"{key} fails", scope=scope)
        check.key = key
        checks.append(check)
    monkeypatch.setattr("komptine.audit.run_audit", lambda conn, year: AuditResult(checks=checks))


def test_an_audit_error_holds_the_next_step(books, monkeypatch):
    """Never « nothing left » or « up to date » over an audit error."""
    conn = books.conn
    conn.execute("INSERT INTO company_info (key, value) VALUES ('constitution_date', '2025-01-05')")
    add_account(conn, "6200", "Rémunérations", "expense")
    _register_bank(conn)
    for month in range(1, 6):  # every month so far; class 62 needs no document
        _tx(conn, month, f"2025-{month:02d}-10", "-10.00", book_to="6200")
    books.doc("purchase_invoice", [("0.21", "10.00", "2.10", "82")], on="2025-02-01")
    _audit(monkeypatch, ("allocation_sign_mismatches", "global", "warning"))
    in_june = _diagnose(conn, 2025, today=datetime.date(2025, 6, 1))
    assert in_june.next is None  # a warning holds nothing back
    assert "Up to date" in diagnosis_text(in_june)

    _audit(monkeypatch, ("balanced_entries", "annual", "error"))
    in_june = _diagnose(conn, 2025, today=datetime.date(2025, 6, 1))
    assert _steps(in_june)["05"].status == "todo"
    assert _messages(_steps(in_june)["05"], "todo") == [
        "audit error: balanced_entries — balanced_entries fails"
    ]
    assert in_june.next == "05"
    assert "Next: 05 Match and book" in diagnosis_text(in_june)


def test_an_audit_error_of_the_accounts_holds_next_before_the_year_end(books, monkeypatch):
    """Before 31 December the year-end step waits — except over an audit error."""
    _audit(monkeypatch, ("fixed_asset_coverage", "annual", "warning"))
    assert _steps(_diagnose(books.conn, 2025, today=datetime.date(2025, 6, 1)))["07"].status == (
        "not_yet"
    )

    _audit(monkeypatch, ("balance_sheet_equation", "global", "error"))
    step = _steps(_diagnose(books.conn, 2025, today=datetime.date(2025, 6, 1)))["07"]
    assert step.status == "todo"
    assert _messages(step, "todo") == [
        "audit error: balance_sheet_equation — balance_sheet_equation fails"
    ]


# ---------------------------------------------------------------------------
# Steps 06–09
# ---------------------------------------------------------------------------


def test_the_judgment_steps_are_marked_by_the_agent(books):
    _entry(books.conn, "2025-03-01", "OD", ("6100", "10", "0"), ("550", "0", "10"))
    assert _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["06"].status == "manual"
    mark_done(
        books.conn, 2025, "06", note="findings in decisions.md", username="agent", today=AFTER_2025
    )
    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["06"]
    assert step.status == "done"
    assert "findings in decisions.md" in _messages(step)[0]
    audit = books.conn.execute(
        "SELECT action, entity_id, changes FROM audit_log WHERE entity_type = 'playbook_step'"
    ).fetchone()
    assert (audit["action"], audit["entity_id"]) == ("create", "2025:06")
    assert json.loads(audit["changes"])["books"] == {
        "old": None,
        "new": books_fingerprint(books.conn, 2025, "06"),
    }

    clear_done(books.conn, 2025, "06", reason="review not finished", username="agent")
    assert _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["06"].status == "manual"
    with pytest.raises(ValidationError, match="read from the books"):
        mark_done(books.conn, 2025, "05", note="x", username="agent", today=AFTER_2025)
    with pytest.raises(ValidationError, match="say what was done"):
        mark_done(books.conn, 2025, "09", note=" ", username="agent", today=AFTER_2025)
    with pytest.raises(ValidationError, match="not marked done"):
        clear_done(books.conn, 2025, "09", reason="x", username="agent")


def test_a_mark_is_refused_before_the_exercise_ends_and_outside_the_books(books):
    """A review of a year not over, or of no books, is no review."""
    _entry(books.conn, "2025-03-01", "OD", ("6100", "10", "0"), ("550", "0", "10"))
    for year, today in ((2025, datetime.date(2025, 12, 31)), (2099, AFTER_2025)):
        with pytest.raises(ValidationError, match=f"the exercise {year} is not over"):
            mark_done(books.conn, year, "06", note="ok", username="agent", today=today)
    with pytest.raises(NoBooksError, match="no journal entry in the exercise 2019"):
        mark_done(books.conn, 2019, "09", note="ok", username="agent", today=AFTER_2025)
    assert books.conn.execute("SELECT COUNT(*) AS n FROM playbook_steps").fetchone()["n"] == 0


def test_withdrawing_a_mark_needs_a_username(books):
    """No audit row without a name."""
    _entry(books.conn, "2025-03-01", "OD", ("6100", "10", "0"), ("550", "0", "10"))
    mark_done(books.conn, 2025, "06", note="ok", username="agent", today=AFTER_2025)
    with pytest.raises(ValidationError, match="a username is required"):
        clear_done(books.conn, 2025, "06", reason="redo", username=" ")
    assert done_step(books.conn, 2025, "06") is not None
    assert not books.conn.execute(
        "SELECT 1 FROM audit_log WHERE entity_type = 'playbook_step' AND action = 'delete'"
    ).fetchone()


def test_a_mark_goes_stale_when_the_books_change(books):
    """Any change to the year's books reopens the review, whatever wrote
    it — an audited writer or raw SQL."""
    _register_bank(books.conn)
    _tx(books.conn, 1, "2025-01-10", "-100.00", book_to="6100")
    mark_done(books.conn, 2025, "06", note="0 findings", username="agent", today=AFTER_2025)
    assert _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["06"].status == "done"

    _tx(books.conn, 2, "2025-11-03", "-999.00", book_to="6100")
    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["06"]
    assert step.status == "manual"
    [message] = _messages(step, "todo")
    assert message.startswith("the books changed since it was marked done on ")
    assert message.endswith("(0 findings): review what changed, then mark it done again")

    mark_done(books.conn, 2025, "06", note="2 movements more", username="agent", today=AFTER_2025)
    assert _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["06"].status == "done"
    books.conn.execute("UPDATE journal_entry_lines SET account_code = '6130' WHERE id = 1")
    assert _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["06"].status == "manual"


def test_next_years_work_leaves_the_mark_alone(books):
    _register_bank(books.conn)
    _tx(books.conn, 1, "2025-01-10", "-100.00", book_to="6100")
    mark_done(books.conn, 2025, "09", note="sent", username="agent", today=AFTER_2025)

    _tx(books.conn, 2, "2026-01-05", "-30.00", book_to="6100")
    books.doc("purchase_invoice", [("0.21", "10.00", "2.10", "82")], on="2026-01-04")

    assert _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["09"].status == "done"


def test_a_later_years_disposal_leaves_the_earlier_marks_alone(books):
    """Disposing in 2026 of an asset bought in 2024 changes neither the 2024 nor the 2025
    digest: both handovers stay done and komptine doctor does not go back to 2024. A
    disposal within the year counts."""
    from komptine.fixed_assets import add_asset, update_asset

    conn = books.conn
    _opening(conn, "2024-01-01")
    _entry(conn, "2024-03-01", "OD", ("2400", "5000", "0"), ("550", "0", "5000"))
    _entry(conn, "2025-06-01", "OD", ("6100", "10", "0"), ("550", "0", "10"))
    asset = add_asset(conn, "Mobilier", "2400", "6302", "2409", "2024-03-01", "5000", 5)
    for year in (2024, 2025):
        mark_done(conn, year, "09", note="sent", username="agent", today=AFTER_2025)
    before = {year: books_fingerprint(conn, year, "09") for year in (2024, 2025)}

    update_asset(conn, asset, disposal_date="2026-04-15")
    assert {year: books_fingerprint(conn, year, "09") for year in (2024, 2025)} == before
    later = datetime.date(2026, 5, 1)
    assert _steps(_diagnose(conn, 2025, today=later))["09"].status == "done"
    assert default_year(conn, later) == 2025

    update_asset(conn, asset, disposal_date="2025-09-30")
    assert books_fingerprint(conn, 2024, "09") == before[2024]
    assert books_fingerprint(conn, 2025, "09") != before[2025]


def test_a_mark_covers_the_years_tax_data(books):
    """The tax inputs that the return and the tax advice read beside the books are in the
    digest, so a tax changed after the handover reopens it. Another year's tax data
    leaves the mark alone."""
    from komptine.biztax import save_constitution_date
    from komptine.fixed_assets import (
        add_asset,
        set_deduction_category,
        set_deduction_verdict,
        set_disposal_proceeds,
        update_asset,
    )
    from komptine.vehicles import add_expense_account, add_vehicle, update_vehicle

    conn = books.conn
    entry = _entry(conn, "2025-03-01", "OD", ("6100", "10", "0"), ("550", "0", "10"))
    asset = add_asset(conn, "Mobilier", "2400", "6302", "2409", "2025-02-01", "5000", 5)
    car = add_vehicle(
        conn, description="Voiture", fuel_type="diesel", acquisition_date="2024-01-15", co2_gkm=120
    )
    expires_2025 = books.doc(
        "purchase_invoice", [("0.21", "100.00", "21.00", "82")], on="2022-05-01"
    )
    expires_2026 = books.doc(
        "purchase_invoice", [("0.21", "100.00", "21.00", "82")], on="2023-05-01"
    )

    def sql(statement: str, *params) -> None:
        conn.execute(statement, params)

    def write_off_vat(expiry_year: int) -> None:
        sql(
            "INSERT INTO vat_write_offs (expiry_year, amount, deductible_amount, dna_amount,"
            " document_count, breakdown_json, entry_id, basis, created_by)"
            " VALUES (?, '21.00', '0.00', '21.00', 1, '[]', ?, 'b', 't')",
            expiry_year,
            entry,
        )

    def write_off_tax(assessed: int, booked: int) -> None:
        sql(
            "INSERT INTO tax_write_offs (year, aer_reference, enrolled_amount, computed_total,"
            " amount, entry_id, booked_year, basis, created_by)"
            " VALUES (?, 'AER', '100.00', '90.00', '10.00', ?, ?, 'b', 't')",
            assessed,
            entry,
            booked,
        )

    other_years = [
        lambda: sql(
            "INSERT INTO account_vat_deductibility_periods "
            "(account_code, effective_from, rate, basis, username) "
            "VALUES ('6100', '2026-01-01', '0.5', 'usage', 'agent')"
        ),
        lambda: save_sme_rate(conn, 2026, applies=True, basis="the 2026 decision"),
        lambda: add_vehicle(
            conn, description="Utilitaire", fuel_type="electric", acquisition_date="2026-02-01"
        ),
        lambda: update_vehicle(conn, car, disposal_date="2026-06-30"),
        lambda: update_asset(conn, asset, disposal_date="2026-03-31"),
        lambda: set_disposal_proceeds(conn, asset, "4000", basis="the deed", username="t"),
        lambda: write_off_vat(2026),
        lambda: sql(
            "INSERT INTO lost_deduction_confirmations (document_id, expiry_year, basis,"
            " confirmed_by) VALUES (?, 2026, 'b', 't')",
            expires_2026,
        ),
        lambda: sql(
            "INSERT INTO lost_vat_rate_overrides (document_id, rate, basis, decided_by)"
            " VALUES (?, '0.5', 'b', 't')",
            expires_2026,
        ),
        lambda: write_off_tax(2024, 2026),
    ]
    the_year = [
        lambda: save_sme_rate(conn, 2025, applies=True, basis="remuneration test met"),
        lambda: sql(
            "INSERT INTO account_vat_deductibility_periods "
            "(account_code, effective_from, rate, basis, username) "
            "VALUES ('6100', '2025-01-01', '0.6', 'usage', 'agent')"
        ),
        lambda: sql(
            "INSERT INTO account_vat_deductibility (account_code, rate) VALUES ('6100', '0.5')"
        ),
        lambda: sql(
            "INSERT INTO account_income_deductibility (account_code, rate) VALUES ('6100', '0.5')"
        ),
        lambda: update_vehicle(conn, car, co2_gkm=150),
        lambda: add_expense_account(conn, car, "6100"),
        lambda: update_vehicle(conn, car, disposal_date="2025-10-01"),
        lambda: set_deduction_category(conn, asset, "none", username="t", reason="repair"),
        lambda: set_deduction_verdict(
            conn, asset, verdict="exclu", kept_fraction="0", basis="let", username="t"
        ),
        lambda: update_asset(conn, asset, disposal_date="2025-11-30"),
        lambda: set_disposal_proceeds(conn, asset, "4500", basis="the deed", username="t"),
        lambda: write_off_vat(2025),
        lambda: sql(
            "INSERT INTO lost_deduction_confirmations (document_id, expiry_year, basis,"
            " confirmed_by) VALUES (?, 2025, 'b', 't')",
            expires_2025,
        ),
        lambda: sql(
            "INSERT INTO lost_vat_rate_overrides (document_id, rate, basis, decided_by)"
            " VALUES (?, '0.5', 'b', 't')",
            expires_2025,
        ),
        lambda: write_off_tax(2023, 2025),
        lambda: sql("INSERT INTO company_info (key, value) VALUES ('is_sme', 'true')"),
        lambda: save_constitution_date(conn, "2020-02-01", basis="the deed", username="t"),
    ]
    for number, change in enumerate(other_years):
        before = books_fingerprint(conn, 2025, "09")
        change()
        assert books_fingerprint(conn, 2025, "09") == before, f"another year's change {number}"
    for number, change in enumerate(the_year):
        before = books_fingerprint(conn, 2025, "09")
        change()
        assert books_fingerprint(conn, 2025, "09") != before, f"the year's change {number}"

    mark_done(conn, 2025, "09", note="sent", username="agent", today=AFTER_2025)
    save_sme_rate(conn, 2025, applies=False, basis="changed after the handover")
    [message] = _messages(_steps(_diagnose(conn, 2025, today=AFTER_2025))["09"], "todo")
    assert message.startswith("the books or the year's tax data changed since it was marked")


def test_the_year_end_decisions_leave_the_review_alone(books):
    """Step 07 records the tax decisions after the review: they do not lapse its mark, and
    doctor does not go back to 06. The handover covers them; a booking reopens the
    review."""
    from komptine.biztax import save_constitution_date
    from komptine.fixed_assets import add_asset, set_deduction_verdict
    from komptine.vehicles import add_vehicle

    conn = books.conn
    _register_bank(conn)
    _tx(conn, 1, "2025-01-10", "-100.00", book_to="6100")
    asset = add_asset(conn, "Mobilier", "2400", "6302", "2409", "2025-02-01", "5000", 5)
    for step in ("06", "09"):
        mark_done(conn, 2025, step, note="done", username="agent", today=AFTER_2025)

    save_sme_rate(conn, 2025, applies=True, basis="remuneration test met")
    save_small_company(conn, 2025, applies=True, basis="no criterion exceeded")
    add_vehicle(
        conn, description="Voiture", fuel_type="diesel", acquisition_date="2025-01-15", co2_gkm=120
    )
    set_deduction_verdict(conn, asset, verdict="ok", kept_fraction="1", basis="b", username="t")
    save_constitution_date(conn, "2020-02-01", basis="the deed", username="t")
    steps = _steps(_diagnose(conn, 2025, today=AFTER_2025))
    assert steps["06"].status == "done"
    assert steps["09"].status == "manual"
    [message] = _messages(steps["09"], "todo")
    assert message.startswith("the books or the year's tax data changed since it was marked")

    _tx(conn, 2, "2025-12-31", "-40.00", book_to="6100")  # a year-end entry is a booking
    review = _steps(_diagnose(conn, 2025, today=AFTER_2025))["06"]
    assert review.status == "manual"
    assert _messages(review, "todo")[0].startswith("the books changed since it was marked")


def test_a_review_marked_over_the_handover_s_digest_stays_done(books):
    """A review marked before it covered the books alone keeps that digest: done while it
    holds, stale once the year's tax data change, as before."""
    conn = books.conn
    _entry(conn, "2025-03-01", "OD", ("6100", "10", "0"), ("550", "0", "10"))
    conn.execute(
        "INSERT INTO playbook_steps (year, step, done_by, note, books_fingerprint)"
        " VALUES (2025, '06', 'agent', 'reviewed', ?)",
        (books_fingerprint(conn, 2025, "09"),),
    )
    assert _steps(_diagnose(conn, 2025, today=AFTER_2025))["06"].status == "done"
    save_sme_rate(conn, 2025, applies=True, basis="remuneration test met")
    assert _steps(_diagnose(conn, 2025, today=AFTER_2025))["06"].status == "manual"


def test_a_mark_from_before_the_digest_reads_as_stale(books):
    books.conn.execute(
        "INSERT INTO playbook_steps (year, step, done_by, note, done_at)"
        " VALUES (2025, '09', 'agent', 'sent', '2026-02-01 10:00:00')"
    )
    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["09"]
    assert step.status == "manual"
    assert _messages(step, "todo") == [
        "marked done on 2026-02-01 (sent), before Komptine kept what a mark covers: tell the"
        " human what changed, then mark it done again"
    ]


def test_the_year_end_steps_wait_for_the_end_of_the_year(books):
    steps = _steps(_diagnose(books.conn, 2025, today=datetime.date(2025, 6, 1)))
    assert [steps[n].status for n in ("06", "07", "08", "09")] == ["not_yet"] * 4


def test_a_long_first_exercise_is_reviewed_at_its_end(books):
    """Constituted in July 2024, first exercise to 31 December 2025: its review and
    handover come after 2025, and its tax advice is that of 2025."""
    conn = books.conn
    conn.execute("INSERT INTO company_info (key, value) VALUES ('constitution_date', '2024-07-01')")
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2024, 2025]]')"
    )
    _entry(conn, "2024-07-02", "OD", ("6100", "10", "0"), ("550", "0", "10"))
    _entry(conn, "2025-03-01", "OD", ("6100", "10", "0"), ("550", "0", "10"))
    in_2025 = datetime.date(2025, 3, 1)

    stub = _steps(_diagnose(conn, 2024, today=in_2025))
    assert (stub["06"].status, stub["08"].status, stub["09"].status) == (
        "not_yet",
        "not_applicable",
        "not_yet",
    )
    assert _messages(stub["06"]) == ["the exercise 2024–2025 is not over"]
    assert _messages(stub["08"]) == ["the tax advice of the exercise is written for 2025"]
    with pytest.raises(ValidationError, match="the exercise 2024–2025 is not over"):
        mark_done(conn, 2024, "06", note="ok", username="agent", today=in_2025)

    mark_done(conn, 2025, "06", note="ok", username="agent", today=AFTER_2025)
    assert _steps(_diagnose(conn, 2025, today=AFTER_2025))["06"].status == "done"
    _entry(conn, "2024-10-01", "OD", ("6100", "5", "0"), ("550", "0", "5"))  # same exercise
    assert _steps(_diagnose(conn, 2025, today=AFTER_2025))["06"].status == "manual"


def test_year_end_decisions_and_tax_advice(books):
    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["07"]
    todo = _messages(step, "todo")
    assert any("reduced-rate decision" in m for m in todo)
    assert any("small-company decision" in m for m in todo)
    assert any(m.startswith("annual accounts:") for m in todo)

    save_sme_rate(books.conn, 2025, applies=True, basis="remuneration test met")
    save_small_company(books.conn, 2025, applies=True, basis="below every threshold")
    publish_advice(books.conn, 2025, "# Conseil", username="agent")
    steps = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))
    assert not any("decision" in m for m in _messages(steps["07"], "todo"))
    assert steps["08"].status == "done"


# ---------------------------------------------------------------------------
# Step 10 and the next step
# ---------------------------------------------------------------------------


def test_the_vat_step(books):
    assert _steps(_diagnose(books.conn, 2026, today=AFTER_2025))["10"].status == "check"

    enable_vat_filing(books.conn, start="2026-Q3", basis="test", username="tester")
    books.doc("sale_invoice", [("0.21", "100.00", "21.00", "03")], on="2026-08-15")
    early = _diagnose(books.conn, 2026, today=datetime.date(2026, 10, 1))
    assert _steps(early)["10"].status == "todo"
    assert early.next != "10"  # due in 24 days: the playbook's order still holds

    _register_bank(books.conn)
    _tx(books.conn, 1, "2026-08-14", "-100.00")
    late = _diagnose(books.conn, 2026, today=datetime.date(2026, 10, 26))
    assert late.next == "10"
    assert "overdue since 2026-10-25" in _messages(_steps(late)["10"], "todo")[0]

    books.conn.execute("DELETE FROM company_info WHERE key = 'vat_number'")
    assert _steps(_diagnose(books.conn, 2026, today=AFTER_2025))["10"].status == "not_applicable"


def test_an_empty_past_quarter_waits_for_the_books(books):
    """A new workspace whose VAT starts in a past quarter is not sent to step 10 first."""
    enable_vat_filing(books.conn, start="2026-Q2", basis="test", username="tester")
    today = datetime.date(2026, 11, 22)
    new = _diagnose(books.conn, 2026, today=today)
    assert _steps(new)["10"].status == "todo"  # Q2 and Q3 overdue
    assert _steps(new)["03"].status == "todo"  # no bank account
    assert new.next != "10"

    _register_bank(books.conn)  # registered, nothing imported: 03 still to do
    assert _steps(_diagnose(books.conn, 2026, today=today))["03"].status == "todo"
    assert _diagnose(books.conn, 2026, today=today).next != "10"

    # An empty statement of the quarter (CODA): its return comes first.
    books.conn.execute(
        "INSERT INTO bank_statements (bank_account, currency, statement_key, number,"
        " opening_date, opening_balance, closing_date, closing_balance, movements,"
        " import_batch) VALUES (?, 'EUR', 'k1', '1', '2026-04-01', '0.00', '2026-04-30',"
        " '0.00', 0, 't')",
        (IBAN,),
    )
    assert _diagnose(books.conn, 2026, today=today).next == "10"


def test_an_urgent_return_comes_first_once_the_bank_is_set_up(books):
    enable_vat_filing(books.conn, start="2026-Q2", basis="test", username="tester")
    _register_bank(books.conn)
    _tx(books.conn, 1, "2026-01-10", "-100.00")  # 03 to examine, not to do
    today = datetime.date(2026, 11, 22)
    diagnosis = _diagnose(books.conn, 2026, today=today)
    assert _steps(diagnosis)["03"].status != "todo"
    assert diagnosis.next == "10"


def test_quarters_before_komptines_returns_are_the_accountants(books, tmp_path):
    """komptine files from 2026-Q1; 2025 was filed by the accountant."""
    enable_vat_filing(books.conn, start="2026-Q1", basis="komptine setup", username="t")

    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["10"]
    assert step.status == "check"
    assert _messages(step, "check") == [
        "2025-Q1, 2025-Q2, 2025-Q3, 2025-Q4: filed by the accountant, before Komptine's returns"
        " (from 2026-Q1), and not imported: import them to compare them with the books"
    ]

    for quarter, grids in ((1, {"71": "0.00"}), (2, {"71": "250.00"})):
        path = tmp_path / f"q{quarter}.json"
        path.write_text(
            json.dumps(
                {
                    "year": 2025,
                    "period": quarter,
                    "period_type": "quarter",
                    "submission_date": f"2025-{quarter * 3 + 1:02d}-20",
                    "grids": grids,
                }
            ),
            encoding="utf-8",
        )
        import_submission(books.conn, path)
    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["10"]
    assert _messages(step, "check") == [
        "2025-Q3, 2025-Q4: filed by the accountant, before Komptine's returns (from 2026-Q1),"
        " and not imported: import them to compare them with the books",
        "2025-Q2 as the accountant filed it differs from the books by -250.00: explain it or"
        " correct the books",
    ]
    assert "2025-Q1: filed by the accountant, agrees with the books" in _messages(step, "info")


def test_quarters_after_komptines_filing_ended_are_the_accountants(books, tmp_path):
    """After `vat end-filing`, the later quarters are filed outside komptine again, even monthly."""
    from komptine.vat_filing import end_vat_filing

    enable_vat_filing(books.conn, start="2025-Q1", basis="komptine setup", username="t")
    end_vat_filing(books.conn, from_quarter="2025-Q3", basis="accountant again", username="t")
    for month in (7, 8, 9):  # Q3 filed month by month
        path = tmp_path / f"m{month}.json"
        path.write_text(
            json.dumps(
                {
                    "year": 2025,
                    "period": month,
                    "period_type": "month",
                    "submission_date": f"2025-{month + 1:02d}-20",
                    "grids": {"71": "0.00"},
                }
            ),
            encoding="utf-8",
        )
        import_submission(books.conn, path)

    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["10"]
    assert _messages(step, "check") == [
        "2025-Q4: filed outside Komptine again, since Komptine's filing ended (from 2025-Q3), and"
        " not"
        " imported: import them to compare them with the books"
    ]
    assert (
        "2025-Q3: filed by the accountant month by month, imported: compare them with the books"
        in _messages(step, "info")
    )


def test_vat_step_follows_the_vat_regime(books):
    """Without komptine's returns, the step says who files them, or that nobody does."""
    regime = "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_regime', ?)"
    books.conn.execute(regime, ("monthly",))
    monthly = _steps(_diagnose(books.conn, 2026, today=AFTER_2025))["10"]
    assert monthly.status == "check"
    assert "monthly returns, which Komptine does not prepare" in _messages(monthly, "check")[0]
    books.conn.execute(regime, ("franchise",))
    assert _steps(_diagnose(books.conn, 2026, today=AFTER_2025))["10"].status == "not_applicable"


def test_default_year(books):
    conn = books.conn
    assert default_year(conn, datetime.date(2026, 5, 1)) == 2025
    conn.execute("INSERT INTO company_info (key, value) VALUES ('constitution_date', '2026-02-01')")
    assert default_year(conn, datetime.date(2026, 5, 1)) == 2026
    books.doc("purchase_invoice", [("0.21", "10.00", "2.10", "82")], on="2024-05-01")
    assert default_year(conn, datetime.date(2026, 5, 1)) == 2024  # the documents' year

    _register_bank(conn)
    for n, day in enumerate(("2025-01-05", "2025-06-05", "2025-12-05", "2026-01-05"), 1):
        _tx(conn, n, day, "-1.00")
    assert default_year(conn, datetime.date(2026, 5, 1)) == 2025  # not the January statement
    _close(conn, 2025)
    assert default_year(conn, datetime.date(2026, 5, 1)) == 2026


def test_the_default_year_is_the_earliest_pending_year_end(books):
    """2026 has more movements, but 2025's year end is not finished."""
    conn = books.conn
    conn.execute("INSERT INTO company_info (key, value) VALUES ('constitution_date', '2025-04-01')")
    _register_bank(conn)
    n = 0
    for year, months, per_month in ((2025, range(4, 13), 2), (2026, range(1, 10), 3)):
        for month in months:
            for k in range(per_month):
                n += 1
                _tx(conn, n, f"{year}-{month:02d}-{10 + k:02d}", "-10.00", book_to="6100")
    today = datetime.date(2026, 10, 28)

    assert default_year(conn, today) == 2025
    # The dashboard keeps opening on the year it works in: a company kept without the
    # playbook never marks a handover, and would otherwise open on an old year.
    assert busiest_open_year(conn, today) == 2026
    later = _diagnose(conn, 2026, today=today)
    assert later.earlier_pending == 2025
    assert later.next == "02"  # 2026 opens on 2025's closing balances: 2025 first
    assert "First: the year end of 2025 is not finished — komptine doctor --year 2025." in (
        diagnosis_text(later)
    )

    mark_done(conn, 2025, "09", note="sent", username="agent", today=today)
    assert default_year(conn, today) == 2026
    assert _diagnose(conn, 2026, today=today).earlier_pending is None


def test_every_mapped_audit_key_exists(books):
    keys = {check.key for check in run_audit(books.conn, 2025).checks}
    assert "" not in keys
    assert set(_AUDIT_STEP) | _AUDIT_TODO <= keys


# ---------------------------------------------------------------------------
# CLI and API
# ---------------------------------------------------------------------------


@pytest.fixture
def connect(tmp_path, monkeypatch):
    from tests.dbtemplate import apply_schema

    db_file = tmp_path / "books.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(
            str(db_file), detect_types=sqlite3.PARSE_DECLTYPES, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    Books(seed)
    seed.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('name', 'Exemple SRL')")
    _entry(seed, "2025-03-01", "OD", ("6100", "10", "0"), ("550", "0", "10"))
    seed.commit()
    seed.close()
    # komptine.db last: a module first imported by monkeypatch while komptine.db is already
    # patched would bind the fake at import, and "restore" the fake after the test.
    for target in (
        "komptine.api.get_connection",
        "komptine.dashboard.get_connection",
        "komptine.cli.get_connection",
        "komptine.db.get_connection",
    ):
        monkeypatch.setattr(target, _connect)
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    return _connect


def test_cli(connect):
    runner = CliRunner()
    text = runner.invoke(main, ["doctor", "--year", "2025"])
    assert text.exit_code == 0, text.output
    assert "komptine doctor · Exemple SRL · 2025" in text.output
    assert "Next: 01 Company and chart of accounts" in text.output  # no VAT number yet

    as_json = runner.invoke(main, ["doctor", "--year", "2025", "--json"])
    data = json.loads(as_json.output)
    assert (data["schema"], data["year"], data["next"]) == ("komptine-doctor/1", 2025, "01")
    assert data["earlier_pending"] is None
    assert len(data["steps"]) == 10

    done = runner.invoke(
        main, ["doctor", "done", "06", "--year", "2025", "--note", "ok", "--username", "agent"]
    )
    assert done.exit_code == 0, done.output
    undo = runner.invoke(
        main,
        ["doctor", "undo", "06", "--year", "2025", "--reason", "too early", "--username", "a"],
    )
    assert undo.exit_code == 0, undo.output
    refused = runner.invoke(
        main, ["doctor", "undo", "06", "--year", "2025", "--reason", "x", "--username", "a"]
    )
    assert refused.exit_code != 0 and "not marked done" in refused.output


def test_cli_refuses_a_mark_too_early_or_unsigned(connect):
    runner = CliRunner()
    future = runner.invoke(
        main, ["doctor", "done", "06", "--year", "2099", "--note", "ok", "--username", "a"]
    )
    assert future.exit_code != 0 and "the exercise 2099 is not over" in future.output
    runner.invoke(
        main, ["doctor", "done", "06", "--year", "2025", "--note", "ok", "--username", "a"]
    )
    unsigned = runner.invoke(
        main, ["doctor", "undo", "06", "--year", "2025", "--reason", "x", "--username", ""]
    )
    assert unsigned.exit_code != 0 and "a username is required" in unsigned.output
    conn = connect()
    users = [r["username"] for r in conn.execute("SELECT username FROM audit_log")]
    conn.close()
    assert "" not in users


LINKED_VAT = fake_vat(4)
LINKED = f"{LINKED_VAT[2:6]}.{LINKED_VAT[6:9]}.{LINKED_VAT[9:]}"


class _Remote(sqlite3.Connection):
    """The linked company's database, as ``intercompany.get_intercompany_connection``."""

    def _close_real(self) -> None:
        self.close()


def _linked_company() -> _Remote:
    remote = sqlite3.connect(":memory:", factory=_Remote)
    remote.row_factory = sqlite3.Row
    init_db(remote)
    for key, value in (("name", "Beta SRL"), ("vat_number", LINKED_VAT)):
        remote.execute("INSERT INTO company_info (key, value) VALUES (?, ?)", (key, value))
    for code, label, kind in (("100", "Capital", "equity"), ("550", "Banque", "asset")):
        add_account(remote, code, label, kind)
    _entry(remote, "2025-01-01", "OUV", ("550", "400", "0"), ("100", "0", "400"))
    remote.commit()
    return remote


def test_doctor_reads_the_linked_company_like_the_fill_sheet(connect, monkeypatch):
    """The CLI and the API open the linked company's database for the
    fill sheet of step 07, as every other caller of the fill sheet does."""
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    conn = connect()
    save_linked_companies(
        conn,
        2025,
        linked=True,
        enterprise_numbers=[LINKED],
        basis="same sole shareholder (synthetic)",
        username="agent",
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("INTERCOMPANY_DB_URL", "libsql://linked.example")
    monkeypatch.setattr("komptine.intercompany.get_intercompany_connection", _linked_company)

    def linked_blockers(data: dict) -> list[str]:
        year_end = next(s for s in data["steps"] if s["step"] == "07")
        return [f["message"] for f in year_end["findings"] if "1871" in f["message"]]

    cli = CliRunner().invoke(main, ["doctor", "--year", "2025", "--json"])
    assert cli.exit_code == 0, cli.output
    assert linked_blockers(json.loads(cli.output)) == []
    with TestClient(create_app()) as client:
        assert linked_blockers(client.get("/doctor?year=2025").json()) == []

    monkeypatch.delenv("INTERCOMPANY_DB_URL")  # without the connection: the blocker stands
    alone = json.loads(CliRunner().invoke(main, ["doctor", "--year", "2025", "--json"]).output)
    assert any("INTERCOMPANY_DB_URL" in m for m in linked_blockers(alone))


def test_api(connect, monkeypatch):
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    with TestClient(create_app()) as client:
        response = client.get("/doctor?year=2025")
        assert response.status_code == 200, response.text
        assert response.json()["schema"] == "komptine-doctor/1"
        monkeypatch.setattr("komptine.auth.is_fiscaliste", lambda user: True)
        assert client.get("/doctor?year=2025").status_code == 403


@pytest.mark.parametrize(
    ("missing", "todo"),
    [
        (["identification.approval_date"], False),
        (["identification.approval_date", "identification.court"], True),
    ],
)
def test_the_meeting_s_date_is_no_work_of_step_07(books, monkeypatch, missing, todo):
    """Step 07 does not stay open on the general meeting's approval date, a meeting held after
    the handover: an agent is not asked to record a date still to come."""
    from komptine.bnb import IdentificationStatus

    monkeypatch.setattr(
        "komptine.bnb.bnb_identification_status",
        lambda *_a, **_k: IdentificationStatus(2025, False, missing, True),
    )
    step = _steps(_diagnose(books.conn, 2025, today=AFTER_2025))["07"]
    accounts = [m for m in _messages(step, "todo") if m.startswith("annual accounts:")]
    assert bool(accounts) is todo
    if todo:
        assert "approval_date" not in accounts[0] and "identification.court" in accounts[0]
    info = [m for m in _messages(step, "info") if "approval date" in m]
    assert len(info) == 1 and "annual-accounts.html?year=2025" in info[0]
