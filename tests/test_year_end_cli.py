"""`komptine year-end …`, and what the doctor and the audit say about a closing date."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import pytest
from click.testing import CliRunner

from komptine import doctor, open_items, year_end
from komptine.accounts import add_account
from komptine.audit import run_audit
from komptine.matching import add_rule, auto_book_bank_to_account, manual_match
from komptine.year_close import create_accrual
from tests.test_open_items import _doc, _tx

WHO = ("--username", "agent")


def _seed(conn):
    for code, label, kind in (
        ("400", "Customers", "asset"),
        ("440", "Suppliers", "liability"),
        ("550", "Bank", "asset"),
        ("604", "Purchases of goods", "expense"),
        ("703", "Services", "income"),
    ):
        add_account(conn, code, label, kind)
    conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE-TEST', 'EUR', '550')"
    )
    conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Alpha NV', 'customer')")
    conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Beta SRL', 'supplier')")
    conn.commit()
    add_rule(conn, entity_id=1, account_code="703")
    add_rule(conn, entity_id=2, account_code="604")
    conn.commit()


@pytest.fixture
def cli_conn(tmp_path, monkeypatch):
    """A file-backed database reachable through the CLI's get_connection."""
    from tests.dbtemplate import apply_schema

    db_file = tmp_path / "cli.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    _seed(seed)
    _doc(seed, "s1", "sale_invoice", 1, "2025-05-10", "5445.00", number="2025-015")
    _doc(seed, "p1", "purchase_invoice", 2, "2025-12-20", "1210.00", number="BF-881")
    seed.close()
    monkeypatch.setattr("komptine.cli.get_connection", _connect)
    return _connect


def _run(*args: str, ok: bool = True):
    from komptine.cli import main

    result = CliRunner().invoke(main, list(args))
    if ok:
        assert result.exit_code == 0, result.output
    return result


def test_the_unpaid_invoices_from_the_list_to_their_payment(cli_conn):
    listed = _run("year-end", "unpaid", "--year", "2025").output
    assert "2025-015" in listed and "400 → 703 (rule)" in listed
    assert "2 invoice(s) unpaid on 31 December 2025" in listed

    dry = _run("year-end", "book-unpaid", "--year", "2025", "--dry-run", *WHO).output
    assert dry.count("[DRY RUN]") == 3
    booked = _run("year-end", "book-unpaid", "--year", "2025", *WHO).output
    assert "2 invoice(s) booked on 2025-12-31" in booked and "400 ↔ 703" in booked

    conn = cli_conn()
    tx = _tx(conn, "2026-01-15", "5445.00", 1)
    conn.close()
    auto = _run("journal", "auto-book-bank-to-account", "--year", "2026").output
    assert f"TX #{tx} → 400 settles 2025-015" in auto
    assert "1 settled an invoice booked unpaid" in auto

    still_open = _run("year-end", "open-items", "--settlements").output
    assert "BF-881" in still_open and "Open on 440: 1210.00" in still_open
    assert f"settlement #1  2026-01-15  5445.00  movement {tx}" in still_open

    undone = _run("year-end", "unsettle", "1", "--reason", "wrong customer", *WHO).output
    assert "s1 is open again for 5445.00" in undone
    redone = _run("year-end", "settle", str(tx), "s1", *WHO).output
    assert "5445.00 on 400" in redone

    closed = _run(
        "year-end", "settle-without-payment", "p1", "--on", "2026-02-01",
        "--reason", "set off against a credit note", *WHO,
    ).output  # fmt: skip
    assert "1210.00 closed on 2026-02-01" in closed
    assert "No invoice booked unpaid is open." in _run("year-end", "open-items").output


def test_a_command_refuses_with_a_message_not_a_traceback(cli_conn):
    refused = _run("year-end", "settle", "999", "s1", *WHO, ok=False)
    assert refused.exit_code == 1 and "not an open item" in refused.output
    both = _run("year-end", "set-stock", "--year", "2025", "--none", "--goods", "5", "--basis",
                "x", *WHO, ok=False)  # fmt: skip
    assert both.exit_code == 1 and "not both" in both.output
    neither = _run("year-end", "set-provisions", "--year", "2025", "--basis", "x", *WHO, ok=False)
    assert neither.exit_code == 1 and "--none" in neither.output


def test_the_three_answers_from_the_command_line(cli_conn, tmp_path):
    _run("year-end", "book-unpaid", "--year", "2025", *WHO)

    stock = _run(
        "year-end", "set-stock", "--year", "2025", "--goods", "800", "--basis",
        "inventory of 31 December", *WHO,
    ).output  # fmt: skip
    assert "goods 800" in stock and "entry #" in stock

    listing = tmp_path / "provisions.json"
    listing.write_text(
        json.dumps(
            [
                {
                    "kind": "other",
                    "label": "claim of a former supplier",
                    "amount": "5000",
                    "tax": "taxed",
                    "tax_basis": "general risk",
                }
            ]
        ),
        encoding="utf-8",
    )
    provisions = _run(
        "year-end", "set-provisions", "--year", "2025", "--file", str(listing), "--basis",
        "reviewed with the manager", *WHO,
    ).output  # fmt: skip
    assert "other  5000.00  taxed  claim of a former supplier" in provisions

    doubtful = _run("year-end", "doubtful", "--year", "2025").output
    assert "TO DECIDE  2025-05-10" in doubtful and "1 customer invoice(s) to decide" in doubtful
    refused = _run(
        "year-end", "write-down", "s1", "--year", "2025", "--amount", "1000", "--reason",
        "in arrears", *WHO, ok=False,
    )  # fmt: skip
    assert refused.exit_code == 1 and "tax treatment" in refused.output
    done = _run(
        "year-end", "write-down", "s1", "--year", "2025", "--amount", "1000", "--reason",
        "in arrears", "--tax", "taxed", "--tax-basis", "general risk", *WHO,
    ).output  # fmt: skip
    assert "write-down of 1000.00 on 31 December 2025 (taxed" in done
    assert (
        "DECIDED 2025  written down 1000.00  taxed"
        in _run("year-end", "doubtful", "--year", "2025").output
    )

    shown = _run("year-end", "show", "--year", "2025").output
    assert 'stock: {"counts": {"goods": "800.00"}}' in shown and "inventory of 31" in shown
    _run("year-end", "clear", "--year", "2025", "--stock", "--reason", "recount", *WHO)
    _run("year-end", "clear", "--year", "2025", "--write-down", "s1", "--reason", "x", *WHO)
    assert "stock: not recorded" in _run("year-end", "show", "--year", "2025").output


def test_the_first_answer_of_books_that_carry_a_provision_states_its_opening(cli_conn, tmp_path):
    from komptine.cli import get_connection
    from komptine.journal import JournalEntryLine, create_journal_entry

    conn = get_connection()
    for code, label, kind in (
        ("140", "Profit carried forward", "equity"),
        ("164", "Provisions for other risks", "liability"),
    ):
        add_account(conn, code, label, kind)
    create_journal_entry(
        conn,
        "2025-01-01",
        "OUV",
        "opening",
        [
            JournalEntryLine("140", Decimal("5000"), Decimal("0")),
            JournalEntryLine("164", Decimal("0"), Decimal("5000")),
        ],
    )
    conn.commit()
    conn.close()
    listing = tmp_path / "provisions.json"
    listing.write_text(
        json.dumps(
            [
                {
                    "kind": "other",
                    "label": "claim of a former supplier",
                    "amount": "5000",
                    "tax": "taxed",
                    "tax_basis": "general risk",
                }
            ]
        ),
        encoding="utf-8",
    )
    command = ("year-end", "set-provisions", "--year", "2025", "--file", str(listing),
               "--basis", "reviewed with the manager", *WHO)  # fmt: skip

    refused = _run(*command, ok=False)
    assert refused.exit_code == 1 and "--opening-taxed" in refused.output
    not_an_amount = _run(*command, "--opening-taxed", "all", "--opening-basis", "x", ok=False)
    assert not_an_amount.exit_code == 1 and "not an amount" in not_an_amount.output

    done = _run(
        *command, "--opening-taxed", "5000", "--opening-basis", "code 1009 of the last return"
    ).output
    assert "at the start of the exercise: 5000.00 in the books, of which 5000.00 taxed" in done
    assert "no entry needed" in done
    assert '"opening"' in _run("year-end", "show", "--year", "2025").output


# ---------------------------------------------------------------------------
# The doctor and the audit
# ---------------------------------------------------------------------------


@pytest.fixture
def books(db_conn):
    _seed(db_conn)
    return db_conn


def test_the_doctor_asks_the_closing_questions_until_they_are_answered(books):
    _doc(books, "s1", "sale_invoice", 1, "2025-05-10", "5445.00")
    _tx(books, "2025-06-01", "-300.00", 2)
    auto_book_bank_to_account(books, year=2025)  # a purchase of goods: the stock is asked

    assert [d.document_id for d in doctor._unpaid_at_closing(books, 2025)] == ["s1"]
    asked = [f.message for f in doctor._year_end_answers(books, 2025)]
    assert len(asked) == 2 and "stock" in asked[0] and "provisions" in asked[1]

    open_items.book_unpaid(books, 2025, username="agent")
    (doubtful,) = [
        f for f in doctor._year_end_answers(books, 2025) if "customer invoice" in f.message
    ]
    assert "komptine year-end write-down" in doubtful.command

    year_end.set_stock(books, 2025, counts=None, basis="resold at once", username="agent")
    year_end.set_provisions(books, 2025, items=None, basis="nothing pending", username="agent")
    year_end.set_write_down(
        books, "s1", 2025, amount=Decimal("0"), reason="payment plan", username="agent"
    )

    assert doctor._unpaid_at_closing(books, 2025) == []
    assert doctor._year_end_answers(books, 2025) == []


def test_the_doctor_takes_an_accrual_for_an_answer(books):
    _doc(books, "s1", "sale_invoice", 1, "2025-12-10", "5445.00")
    tx = _tx(books, "2026-01-15", "5445.00", 1)
    auto_book_bank_to_account(books, year=2026)
    manual_match(books, tx, "s1", username="agent")
    add_account(books, "491", "Accrued income", "asset")
    books.commit()
    assert [d.document_id for d in doctor._unpaid_at_closing(books, 2025)] == ["s1"]

    create_accrual(books, tx, "backward", Decimal("100"), username="agent", reason="a sale of 2025")

    assert doctor._unpaid_at_closing(books, 2025) == []


def test_a_closed_year_is_asked_nothing(books):
    _doc(books, "s1", "sale_invoice", 1, "2025-05-10", "5445.00")
    books.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (2025, '2026-02-01T00:00:00', '{}', '{}', '[]', '[]', '{}')"
    )
    books.commit()

    assert doctor._unpaid_at_closing(books, 2025) == []
    assert doctor._year_end_answers(books, 2025) == []


def test_the_audit_flags_an_invoice_counted_twice(books):
    _doc(books, "s1", "sale_invoice", 1, "2025-12-10", "5445.00")
    tx = _tx(books, "2026-01-15", "5445.00", 1)
    auto_book_bank_to_account(books, year=2026)  # booked on 703 by the rule: nothing open yet
    open_items.book_unpaid(books, 2025, username="agent")

    (check,) = [c for c in run_audit(books).checks if c.key == "open_items"]
    assert not check.passed and check.severity == "warning" and check.years == ["2026"]
    assert f"year-end settle {tx} s1" in str(check.details)
    assert doctor._AUDIT_STEP["open_items"] == "05"

    open_items.settle(books, tx, "s1", username="agent")
    (check,) = [c for c in run_audit(books).checks if c.key == "open_items"]
    assert check.passed


def test_the_mark_of_books_without_an_answer_is_unchanged(books, monkeypatch):
    books.execute(
        "INSERT INTO journal_entries (id, entry_date, journal_code, description) "
        "VALUES (1, '2025-03-01', 'OD', 't')"
    )
    books.commit()
    with_tables = doctor.books_fingerprint(books, 2025, "09")

    def before(closing, start, end):
        return tuple(
            q
            for q in doctor._tax_input_queries(closing, start, end)
            if q[0] not in doctor._COVERED_WHEN_PRESENT
        )

    monkeypatch.setitem(
        doctor._COVERS, "09", (doctor._books_queries, before, doctor._handover_queries)
    )
    assert doctor.books_fingerprint(books, 2025, "09") == with_tables

    monkeypatch.undo()
    year_end.set_provisions(books, 2025, items=None, basis="nothing pending", username="agent")
    assert doctor.books_fingerprint(books, 2025, "09") != with_tables


def test_the_doctor_asks_how_an_opening_provision_was_taxed(books):
    from komptine.journal import JournalEntryLine, create_journal_entry

    add_account(books, "140", "Profit carried forward", "equity")
    add_account(books, "164", "Provisions for other risks", "liability")
    create_journal_entry(
        books,
        "2025-01-01",
        "OUV",
        "opening",
        [
            JournalEntryLine("140", Decimal("5000"), Decimal("0")),
            JournalEntryLine("164", Decimal("0"), Decimal("5000")),
        ],
    )
    books.commit()

    (asked,) = [f for f in doctor._year_end_answers(books, 2025) if "provisions" in f.message]

    assert "provisions of 5000.00" in asked.message and "1009" in asked.message
    assert "--opening-taxed <amount> --opening-basis <text>" in asked.command


def test_a_null_in_the_provisions_file_is_refused_not_read_as_text(cli_conn, tmp_path):
    listing = tmp_path / "provisions-2025.json"
    listing.write_text(
        json.dumps(
            [
                {
                    "kind": "other",
                    "label": "claim of a former supplier",
                    "amount": "5000",
                    "tax": "taxed",
                    "tax_basis": None,
                }
            ]
        ),
        encoding="utf-8",
    )

    refused = _run(
        "year-end", "set-provisions", "--year", "2025", "--file", str(listing), "--basis",
        "reviewed with the manager", *WHO, ok=False,
    )  # fmt: skip

    assert refused.exit_code == 1 and "on what basis" in refused.output
    assert "art. 194 CIR92" in refused.output
    conn = cli_conn()
    assert conn.execute("SELECT COUNT(*) FROM year_end_answers").fetchone()[0] == 0
    conn.close()
