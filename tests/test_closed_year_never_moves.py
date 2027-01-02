"""A closed or BNB-filed year reads as its snapshot after any write (``locked_years``).

Each test builds real books, really closes 2024, then tries one write that carries no
date in 2024 and yet reaches its figures: through the entry of a later payment, through
the shares of an entry booked on several accounts, through a setting or a tax decision
the provision is computed from, through the balances an earlier year carries into it,
through the invoice-basis return, which reads a document for its date alone. The judge
is the integrity check of the year: the write is refused and the year still reads as
its snapshot, or the write moves nothing and goes through.
"""

from __future__ import annotations

import datetime
import json
import re
import sqlite3
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from komptine import biztax, fixed_assets, vehicles
from komptine.accounts import add_account
from komptine.api import create_app
from komptine.bank import update_bank_transaction
from komptine.db import init_db
from komptine.documents import (
    DocumentVatLine,
    ParseAndCreateError,
    check_stated_document,
    clear_duplicate_mark,
    create_document_file,
    create_document_from_parsed,
    create_internal_document,
    detect_duplicates,
    import_documents_csv,
    mark_duplicate,
    set_not_invoice_or_assimilated,
    void_document,
)
from komptine.entities import (
    auto_link_document_entity,
    backfill_entity_links,
    delete_entity,
    link_documents_to_entities,
    merge_entities,
)
from komptine.exceptions import KomptineError, ValidationError, YearClosedError
from komptine.implied_vat import set_implied_vat
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    delete_journal_entry,
    update_journal_entry,
)
from komptine.matching import (
    add_rule,
    book_bank_transaction,
    delete_allocation,
    manual_match,
    remove_rule,
    update_rule,
)
from komptine.positions import create_position, void_position
from komptine.reports import profit_and_loss
from komptine.vat import compute_vat_return
from komptine.vat_filing import (
    add_regularisation,
    delete_regularisation,
    enable_vat_filing,
    end_vat_filing,
    filing_mode,
)
from komptine.year_close import (
    close_year,
    create_integrity_waiver,
    integrity_check,
    locked_years,
    mark_bnb_filed,
    reopen_year,
    withdraw_bnb_filing,
    year_lock,
)
from tests.synthetic import fake_iban

WHO = "agent"
BASIS = "decision of the general meeting"
IBAN = fake_iban(1)
CLOSED = "would change closed year 2024"


# --- the books ---------------------------------------------------------------------------


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Books in a file database, reached by a connection and by the API."""
    db_file = tmp_path / "books.db"

    def connect():
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        return conn

    conn = connect()
    init_db(conn)
    for code, label, kind in (
        ("550", "Bank", "asset"),
        ("6110", "Maintenance", "expense"),
        ("6120", "Supplies", "expense"),
        ("6130", "Restaurant", "expense"),
        ("6141", "Car costs", "expense"),
        ("7000", "Sales", "income"),
    ):
        if conn.execute("SELECT 1 FROM accounts WHERE code = ?", (code,)).fetchone() is None:
            add_account(conn, code, label, kind)
    conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, 'EUR', '550')",
        (IBAN,),
    )
    for name in ("Beta SRL", "Payroll SA", "Gamma SRL"):  # entities 1, 2 and 3
        conn.execute("INSERT INTO entities (name, entity_type) VALUES (?, 'supplier')", (name,))
    conn.commit()
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    for module in ("komptine.db", "komptine.api", "komptine.dashboard"):
        monkeypatch.setattr(f"{module}.get_connection", connect)
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        yield conn, client, connect
    conn.close()


def document(conn, doc_id, day, gross, *, rate="21", grid="82", kind="purchase_invoice"):
    gross = Decimal(gross)
    net = (gross / (1 + Decimal(rate) / 100)).quantize(Decimal("0.01"))
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) VALUES (?, ?, ?, 'Beta SRL', ?, ?, ?, ?, ?, 'f.pdf', 1)",
        (
            doc_id,
            "hash-" + doc_id,
            kind,
            doc_id.upper(),
            day,
            str(net),
            str(gross - net),
            str(gross),
        ),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES (?, ?, ?, ?, ?)",
        (doc_id, rate, str(net), str(gross - net), grid),
    )
    conn.commit()


def movement(conn, day, amount, *, entity=1):
    cursor = conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, 'Beta SRL', ?, 'batch', '550', ?)",
        (IBAN, day, day, amount, f"REF-{day}-{amount}", entity),
    )
    conn.commit()
    return cursor.lastrowid


def paid(conn, doc_id, doc_day, pay_day, gross="121.00", account="6120"):
    """A purchase invoice matched to its payment and booked; returns the payment."""
    document(conn, doc_id, doc_day, gross)
    payment = movement(conn, pay_day, "-" + gross)
    manual_match(conn, payment, doc_id, username=WHO)
    book_bank_transaction(conn, payment, account)
    conn.commit()
    return payment


def entry(conn, day, lines, *, journal="OD", tx_id=None):
    """``lines``: (account, debit, credit)."""
    entry_id = create_journal_entry(
        conn,
        day,
        journal,
        "Beta SRL",
        [JournalEntryLine(a, Decimal(d), Decimal(c)) for a, d, c in lines],
        bank_transaction_id=tx_id,
    )
    conn.commit()
    return entry_id


def link(conn, entry_id, doc_id, amount, vat_date):
    conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, ?, ?, ?)",
        (entry_id, doc_id, amount, vat_date),
    )
    conn.commit()


def profitable_2024(conn):
    """A 2024 with a profit to tax, a restaurant bill, a car cost and supplies."""
    document(conn, "s1", "2024-03-01", "121000.00", grid="03", kind="sale_invoice")
    receipt = movement(conn, "2024-03-10", "121000.00")
    manual_match(conn, receipt, "s1", username=WHO)
    book_bank_transaction(conn, receipt, "7000")
    paid(conn, "r1", "2024-06-01", "2024-06-10", gross="1210.00", account="6130")
    paid(conn, "c1", "2024-05-01", "2024-05-10", gross="6050.00", account="6141")
    return paid(conn, "p1", "2024-04-01", "2024-04-10")


def close(conn, year=2024):
    close_year(conn, year, closed_by=WHO, force_warnings=True)
    assert integrity_check(conn, year)["is_clean"]


def refused(conn, action, *, says=CLOSED, year=2024):
    """The write is refused, names why, and the year still reads as its snapshot."""
    with pytest.raises(KomptineError, match=says):
        action()
    conn.rollback()
    assert integrity_check(conn, year)["is_clean"]


def goes_through(conn, action, *, year=2024):
    """The write moves nothing in the year: it is kept, and the year reads as before."""
    action()
    conn.commit()
    assert integrity_check(conn, year)["is_clean"]


def answer_refused(conn, response, *, says=CLOSED, year=2024):
    assert response.status_code == 400, response.text
    assert says in response.json()["detail"]
    conn.commit()  # end this connection's read, to see what the route left
    assert integrity_check(conn, year)["is_clean"]


def answer_ok(conn, response, *, year=2024):
    assert response.status_code < 300, response.text
    conn.commit()
    assert integrity_check(conn, year)["is_clean"]


# --- documents and links read through the entry of another year --------------------------


def split_payment(conn, *, with_notice):
    """A 2025 payment booked on a deductible and a half-deductible account.

    It pays a 2024 invoice, whose VAT 2024 read with the entry's shares, and when
    ``with_notice`` a 2025 notice without VAT that takes its part of those shares.
    """
    document(conn, "y1", "2024-12-21", "121.00")
    document(conn, "x1", "2025-01-05", "100.00", rate="0")
    payment = movement(conn, "2025-01-11", "-242.00")
    manual_match(conn, payment, "y1", username=WHO)
    if with_notice:
        manual_match(conn, payment, "x1", username=WHO)
    entry(
        conn,
        "2025-01-11",
        [("6120", "100.00", "0"), ("6130", "142.00", "0"), ("550", "0", "242.00")],
        journal="ACH",
        tx_id=payment,
    )
    close(conn)
    return payment


def test_one_more_document_on_a_split_payment_is_refused(world):
    conn, _, _ = world
    payment = split_payment(conn, with_notice=False)

    refused(
        conn,
        lambda: manual_match(conn, payment, "x1", username=WHO),
        says="Matching this document to the payment " + CLOSED,
    )
    assert conn.execute("SELECT 1 FROM allocations WHERE document_id = 'x1'").fetchone() is None


def test_the_refusal_names_a_figure_and_the_way_out(world):
    conn, _, _ = world
    payment = split_payment(conn, with_notice=False)

    with pytest.raises(KomptineError) as refusal:
        manual_match(conn, payment, "x1", username=WHO)

    text = str(refusal.value)
    assert "of the VAT return 2024 Q4 would read" in text
    assert "where its snapshot has" in text
    assert text.endswith("A superuser reopens year 2024 first.")


def test_a_document_that_moves_no_share_goes_through(world):
    """One account, one rate: a second document changes nothing the closed year reads."""
    conn, _, _ = world
    document(conn, "y1", "2024-12-21", "121.00")
    document(conn, "x1", "2025-01-05", "100.00", rate="0")
    payment = movement(conn, "2025-01-11", "-221.00")
    manual_match(conn, payment, "y1", username=WHO)
    book_bank_transaction(conn, payment, "6120")
    close(conn)

    goes_through(conn, lambda: manual_match(conn, payment, "x1", username=WHO))
    assert conn.execute("SELECT 1 FROM allocations WHERE document_id = 'x1'").fetchone()


def test_unlinking_the_other_document_of_a_split_payment_is_refused(world):
    conn, _, _ = world
    split_payment(conn, with_notice=True)
    allocation = conn.execute("SELECT id FROM allocations WHERE document_id = 'x1'").fetchone()

    refused(
        conn,
        lambda: delete_allocation(conn, allocation["id"], username=WHO, reason="wrong notice"),
        says="Unlinking this document from the payment " + CLOSED,
    )
    assert conn.execute("SELECT 1 FROM allocations WHERE document_id = 'x1'").fetchone()


def test_voiding_the_other_document_of_a_split_payment_is_refused(world):
    conn, _, connect = world
    split_payment(conn, with_notice=True)

    refused(
        conn,
        lambda: void_document(conn, "x1", reason="wrong notice", username=WHO),
        says="Voiding this document " + CLOSED,
    )
    # The void commits by itself: nothing of it reached the database.
    other = connect()
    try:
        assert other.execute("SELECT is_void FROM documents WHERE id = 'x1'").fetchone()[0] == 0
    finally:
        other.close()


def test_changing_the_amount_of_the_other_document_is_refused(world):
    conn, client, _ = world
    split_payment(conn, with_notice=True)
    lines = [{"vat_rate": "0", "base_amount": "90.00", "vat_amount": "0.00", "vat_grid_code": "82"}]

    answer_refused(conn, client.put("/documents/x1/vat-lines", json={"vat_lines": lines}))
    amount = conn.execute("SELECT amount_incl_vat FROM documents WHERE id = 'x1'").fetchone()[0]
    assert amount == "100.00"


def linked_by_hand(conn, *, entry_day, vat_date, doc_day):
    """A document linked to a hand entry, its VAT recognised at ``vat_date``."""
    document(conn, "d1", doc_day, "121.00")
    entry_id = entry(conn, entry_day, [("6120", "121.00", "0"), ("550", "0", "121.00")])
    link(conn, entry_id, "d1", "121.00", vat_date)
    close(conn)
    return entry_id


def test_rewriting_an_open_year_entry_linked_into_the_closed_year_is_refused(world):
    conn, _, _ = world
    entry_id = linked_by_hand(
        conn, entry_day="2025-01-10", vat_date="2024-12-20", doc_day="2024-12-20"
    )

    def on_the_restaurant_account():
        update_journal_entry(
            conn,
            entry_id,
            "2025-01-10",
            "OD",
            "Beta SRL",
            [
                JournalEntryLine("6130", Decimal("121.00"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("121.00")),
            ],
        )

    refused(conn, on_the_restaurant_account, says="Changing this journal entry " + CLOSED)


def test_deleting_an_open_year_entry_linked_into_the_closed_year_is_refused(world):
    conn, _, _ = world
    entry_id = linked_by_hand(
        conn, entry_day="2025-01-10", vat_date="2024-12-20", doc_day="2024-12-20"
    )

    refused(
        conn,
        lambda: delete_journal_entry(conn, entry_id, "booked twice", deleted_by=WHO),
        says="Deleting this journal entry " + CLOSED,
    )
    assert conn.execute("SELECT 1 FROM journal_entries WHERE id = ?", (entry_id,)).fetchone()


def test_voiding_an_open_year_document_linked_into_the_closed_year_is_refused(world):
    conn, _, _ = world
    linked_by_hand(conn, entry_day="2024-12-31", vat_date="2024-12-31", doc_day="2025-01-05")

    refused(
        conn,
        lambda: void_document(conn, "d1", reason="wrong invoice", username=WHO),
        says="Voiding this document " + CLOSED,
    )


def test_replacing_the_vat_lines_of_such_a_document_is_refused(world):
    conn, client, _ = world
    linked_by_hand(conn, entry_day="2024-12-31", vat_date="2024-12-31", doc_day="2025-01-05")
    lines = [
        {"vat_rate": "0", "base_amount": "121.00", "vat_amount": "0.00", "vat_grid_code": "82"}
    ]

    answer_refused(conn, client.put("/documents/d1/vat-lines", json={"vat_lines": lines}))
    assert conn.execute("SELECT vat_amount FROM documents WHERE id = 'd1'").fetchone()[0] == "21.00"


def test_a_change_the_closed_year_does_not_read_goes_through(world):
    """The link's VAT date is what 2024 reads, not the date of the document."""
    conn, client, _ = world
    linked_by_hand(conn, entry_day="2024-12-31", vat_date="2024-12-31", doc_day="2025-01-05")

    answer_ok(conn, client.patch("/documents/d1", json={"document_date": "2025-02-01"}))
    day = conn.execute("SELECT document_date FROM documents WHERE id = 'd1'").fetchone()[0]
    assert day == "2025-02-01"


def test_one_more_link_on_an_entry_booked_on_two_accounts_is_refused(world):
    conn, client, _ = world
    document(conn, "y1", "2024-12-21", "121.00")
    document(conn, "x1", "2025-01-05", "100.00", rate="0")
    entry_id = entry(
        conn,
        "2025-01-11",
        [("6120", "100.00", "0"), ("6130", "142.00", "0"), ("550", "0", "242.00")],
    )
    link(conn, entry_id, "y1", "121.00", "2024-12-21")
    close(conn)

    answer_refused(
        conn,
        client.post(
            f"/journal/entries/{entry_id}/link-document",
            json={"document_id": "x1", "vat_date": "2025-01-05"},
        ),
    )
    assert conn.execute("SELECT COUNT(*) FROM entry_document_links").fetchone()[0] == 1


def test_implied_vat_on_a_movement_booked_in_the_closed_year_is_refused(world):
    """Implied VAT is recognised at the date of the movement's entry, not of the movement."""
    conn, _, _ = world
    source = paid(conn, "s9", "2025-02-01", "2025-02-10")
    target = movement(conn, "2025-01-03", "-121.00")
    entry(
        conn,
        "2024-12-31",
        [("6120", "121.00", "0"), ("550", "0", "121.00")],
        journal="ACH",
        tx_id=target,
    )
    close(conn)

    refused(conn, lambda: set_implied_vat(conn, target, source), says="Fiscal year 2024 is closed")


# --- settings and registers the provision of every year reads ----------------------------


def test_the_income_deduction_of_an_account_is_refused(world):
    from komptine.accounts import set_income_deductibility

    conn, _, _ = world
    profitable_2024(conn)
    close(conn)

    refused(
        conn,
        lambda: set_income_deductibility(conn, "6130", Decimal("1"), "all deductible"),
        says="Changing this account's income deduction " + CLOSED,
    )
    assert conn.execute("SELECT 1 FROM account_income_deductibility").fetchone() is None
    # An account with no charge in the closed year: nothing of 2024 reads its rate.
    goes_through(conn, lambda: set_income_deductibility(conn, "6110", Decimal("0.5"), None))


@pytest.mark.parametrize(
    ("key", "value"),
    [("is_sme", "true"), ("payroll_entity_id", "1"), ("pnl_year_groups", "[[2024, 2025]]")],
)
def test_a_setting_the_figures_read_is_refused(world, key, value):
    conn, client, _ = world
    profitable_2024(conn)
    close(conn)

    answer_refused(
        conn,
        client.put(f"/company-info/{key}", json={"value": value}),
        says=f"Setting {key} {CLOSED}",
    )
    assert conn.execute("SELECT 1 FROM company_info WHERE key = ?", (key,)).fetchone() is None


def test_a_setting_no_figure_reads_goes_through(world):
    conn, client, _ = world
    profitable_2024(conn)
    close(conn)

    answer_ok(conn, client.put("/company-info/is_sme", json={"value": "false"}))
    answer_ok(conn, client.put("/company-info/a_note_of_the_office", json={"value": "seen"}))


def car(conn, *, co2=120, mapped=True):
    vehicle = vehicles.add_vehicle(
        conn, description="Car", fuel_type="diesel", acquisition_date="2023-02-01", co2_gkm=co2
    )
    vehicle_id = vehicle if isinstance(vehicle, str) else vehicle.id
    if mapped:
        vehicles.add_expense_account(conn, vehicle_id, "6141")
    conn.commit()
    return vehicle_id


def test_the_vehicle_register_is_refused_where_it_moves_the_closed_year(world):
    conn, _, _ = world
    profitable_2024(conn)
    vehicle_id = car(conn)
    close(conn)
    says = "Changing the vehicle register " + CLOSED

    refused(conn, lambda: vehicles.update_vehicle(conn, vehicle_id, co2_gkm=200), says=says)
    refused(conn, lambda: vehicles.remove_expense_account(conn, vehicle_id, "6141"), says=says)
    refused(conn, lambda: vehicles.delete_vehicle(conn, vehicle_id, username=WHO), says=says)
    row = conn.execute("SELECT co2_gkm FROM vehicles WHERE id = ?", (vehicle_id,)).fetchone()
    assert row["co2_gkm"] == 120


def test_a_car_registered_after_the_close_cannot_take_the_closed_year_costs(world):
    conn, _, _ = world
    profitable_2024(conn)
    close(conn)

    vehicle_id = car(conn, co2=200, mapped=False)  # a car with no account moves nothing
    assert integrity_check(conn, 2024)["is_clean"]
    refused(
        conn,
        lambda: vehicles.add_expense_account(conn, vehicle_id, "6141"),
        says="Changing the vehicle register " + CLOSED,
    )


def payroll_party(conn, entity_id=2):
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('payroll_entity_id', ?)",
        (str(entity_id),),
    )
    conn.commit()


def test_merging_a_supplier_into_the_payroll_party_is_refused(world):
    conn, _, _ = world
    profitable_2024(conn)
    payroll_party(conn)
    close(conn)

    refused(conn, lambda: merge_entities(conn, 2, 1), says="Merging these parties " + CLOSED)
    assert conn.execute("SELECT 1 FROM entities WHERE id = 1").fetchone()
    # Two parties that are not the payroll one: their lines read the same after the merge.
    goes_through(conn, lambda: merge_entities(conn, 1, 3))


def test_deleting_the_payroll_party_is_refused(world):
    conn, _, _ = world
    payment = profitable_2024(conn)
    conn.execute("UPDATE bank_transactions SET entity_id = 2 WHERE id = ?", (payment,))
    payroll_party(conn)
    close(conn)

    refused(conn, lambda: delete_entity(conn, 2), says="Deleting this party " + CLOSED)
    assert conn.execute("SELECT 1 FROM entities WHERE id = 2").fetchone()


def test_giving_a_later_payment_of_a_closed_invoice_to_the_payroll_party_is_refused(world):
    conn, _, _ = world
    profitable_2024(conn)
    payroll_party(conn)
    late = paid(conn, "late", "2024-12-20", "2025-01-05")
    close(conn)

    refused(
        conn,
        lambda: update_bank_transaction(conn, late, {"entity_id": 2}, username=WHO),
        says="Changing this bank line's party " + CLOSED,
    )
    row = conn.execute("SELECT entity_id FROM bank_transactions WHERE id = ?", (late,)).fetchone()
    assert row["entity_id"] == 1


# --- tax decisions ------------------------------------------------------------------------


def test_tax_decisions_that_change_the_provision_of_a_closed_year_are_refused(world):
    conn, _, _ = world
    profitable_2024(conn)
    close(conn)
    says = "Recording this tax decision " + CLOSED

    refused(conn, lambda: biztax.save_sme_rate(conn, 2024, applies=True, basis=BASIS), says=says)
    refused(
        conn, lambda: biztax.save_liberalites(conn, 2024, amount="5000", basis=BASIS), says=says
    )
    refused(
        conn,
        lambda: biztax.save_car_benefit(
            conn, 2024, atn_amount="3000", employer_pays_fuel=True, basis=BASIS, username=WHO
        ),
        says=says,
    )
    assert conn.execute("SELECT 1 FROM biztax_filing_data WHERE year = 2024").fetchone() is None


def test_tax_decisions_that_leave_the_provision_alone_go_through(world):
    conn, _, _ = world
    profitable_2024(conn)
    close(conn)

    goes_through(conn, lambda: biztax.save_sme_rate(conn, 2024, applies=False, basis=BASIS))
    goes_through(conn, lambda: biztax.save_small_company(conn, 2024, applies=True, basis=BASIS))
    goes_through(
        conn, lambda: biztax.save_enrolled_tax(conn, 2024, amount="1000", reference="AER 1")
    )
    assert conn.execute("SELECT COUNT(*) FROM biztax_filing_data").fetchone()[0] == 3


def provision_of_the_snapshot(conn, year=2024):
    """The corporate tax charge (670) the year's snapshot holds."""
    row = conn.execute(
        "SELECT pnl_json FROM year_snapshots WHERE year = ? AND superseded_at IS NULL", (year,)
    ).fetchone()

    def find(node):
        if isinstance(node, dict):
            if node.get("account_code") == "670":
                return node["amount"]
            node = list(node.values())
        if isinstance(node, list):
            for child in node:
                found = find(child)
                if found is not None:
                    return found
        return None

    return find(json.loads(row["pnl_json"]))


def test_a_deposited_year_keeps_its_provision_and_says_how_to_record_it(world):
    conn, _, _ = world
    profitable_2024(conn)
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)

    with pytest.raises(KomptineError) as refusal:
        biztax.save_sme_rate(conn, 2024, applies=True, basis=BASIS)
    conn.rollback()

    text = str(refusal.value)
    assert "would change BNB-filed year 2024" in text
    assert "komptine biztax set-filed-provision" in text
    assert integrity_check(conn, 2024)["is_clean"]


def test_once_its_provision_is_recorded_a_deposited_year_takes_the_decision(world):
    """The exercise keeps the provision of its deposit; the difference goes to a later one."""
    conn, _, _ = world
    profitable_2024(conn)
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)
    deposited = provision_of_the_snapshot(conn)
    assert Decimal(deposited) > 0

    goes_through(
        conn, lambda: biztax.save_filed_provision(conn, 2024, amount=deposited, basis=BASIS)
    )
    goes_through(conn, lambda: biztax.save_sme_rate(conn, 2024, applies=True, basis=BASIS))


def test_the_deposited_provision_moves_its_own_year_and_no_other_closed_one(world):
    """It states what the deposit carried, where the snapshot holds what was computed."""
    conn, _, _ = world
    profitable_2024(conn)
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)
    close(conn, 2025)

    # The difference with the deposit would land in 2025, the first exercise not filed.
    refused(
        conn,
        lambda: biztax.save_filed_provision(conn, 2024, amount="1000.00", basis=BASIS),
        says="Recording this tax decision would change closed year 2025",
        year=2025,
    )
    assert integrity_check(conn, 2024)["is_clean"]


def test_the_deposited_provision_is_recorded_when_the_next_exercise_is_open(world):
    conn, _, _ = world
    profitable_2024(conn)
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)

    biztax.save_filed_provision(conn, 2024, amount="1000.00", basis=BASIS)
    conn.commit()

    moved = {d["account_or_grid"] for d in integrity_check(conn, 2024)["diffs"]}
    assert "670" in moved  # the accounts now read the deposit, not the computation


# --- the asset register -------------------------------------------------------------------


def asset_of_2024(conn, **extra):
    profitable_2024(conn)
    for code, label in (("2400", "Equipment"), ("2409", "Depreciation taken")):
        if conn.execute("SELECT 1 FROM accounts WHERE code = ?", (code,)).fetchone() is None:
            add_account(conn, code, label, "asset")
    if conn.execute("SELECT 1 FROM accounts WHERE code = '6302'").fetchone() is None:
        add_account(conn, "6302", "Depreciation", "expense")
    asset = fixed_assets.add_asset(
        conn, "Server", "2400", "6302", "2409", "2024-02-01", "12000.00", 5, **extra
    )
    conn.commit()
    close(conn)
    return asset


ASSET = "Changing what this asset gives in tax " + CLOSED


def test_the_investment_deduction_category_of_a_closed_year_asset_is_refused(world):
    conn, _, _ = world
    asset = asset_of_2024(conn)

    refused(
        conn,
        lambda: fixed_assets.set_deduction_category(
            conn, asset, "digital", username=WHO, reason="it is software"
        ),
        says=ASSET,
    )


def test_taking_an_asset_out_of_the_deduction_is_refused(world):
    conn, _, _ = world
    asset = asset_of_2024(conn, deduction_category="standard")

    refused(
        conn,
        lambda: fixed_assets.set_deduction_category(
            conn, asset, "none", username=WHO, reason="not eligible"
        ),
        says=ASSET,
    )
    refused(
        conn,
        lambda: fixed_assets.set_deduction_verdict(
            conn, asset, verdict="exclu", kept_fraction="0", basis=BASIS, username=WHO
        ),
        says=ASSET,
    )
    # The attestation changes no amount of 2024: it is recorded.
    goes_through(
        conn,
        lambda: fixed_assets.set_deduction_attestation(
            conn, asset, "attestation 2024/1", username=WHO, reason="received"
        ),
    )


def test_saying_a_closed_year_asset_is_a_registered_car_is_refused(world):
    conn, _, _ = world
    asset = asset_of_2024(conn)
    vehicle_id = car(conn, co2=200, mapped=False)

    refused(
        conn,
        lambda: vehicles.set_asset_vehicle(
            conn, asset, vehicle_id, username=WHO, reason="it is the car"
        ),
        says="Changing the vehicle register " + CLOSED,
    )


def test_an_asset_registered_later_cannot_bring_depreciation_into_the_closed_year(world):
    conn, _, _ = world
    asset_of_2024(conn)

    refused(
        conn,
        lambda: fixed_assets.add_asset(
            conn,
            "Old press",
            "2400",
            "6302",
            "2409",
            "2025-01-10",
            "5000.00",
            5,
            prior_accumulated_depreciation="1000",
            prior_accumulated_through_year=2023,
        ),
        says="Registering this asset " + CLOSED,
    )
    assert conn.execute("SELECT COUNT(*) FROM fixed_assets").fetchone()[0] == 1


# --- recording the deposit -------------------------------------------------------------------


def ruled_2024(conn):
    """2024 with sales, realised gains and losses (752/652) and an appropriation (133/792)."""
    for code, label, kind in (
        ("133", "Available reserves", "equity"),
        ("792", "Withdrawal from reserves", "income"),
        ("752", "Gains on current assets", "income"),
        ("652", "Losses on current assets", "expense"),
    ):
        if conn.execute("SELECT 1 FROM accounts WHERE code = ?", (code,)).fetchone() is None:
            add_account(conn, code, label, kind)
    conn.commit()
    entry(conn, "2024-03-01", [("550", "1720.00", "0"), ("7000", "0", "1720.00")])
    entry(conn, "2024-05-01", [("550", "300.00", "0"), ("752", "0", "300.00")])
    entry(conn, "2024-06-01", [("652", "100.00", "0"), ("550", "0", "100.00")])
    entry(conn, "2024-12-31", [("133", "140.00", "0"), ("792", "0", "140.00")])


def result_2024(conn):
    pnl = profit_and_loss(conn, "2024-01-01", "2024-12-31")
    return pnl.result_before_tax, pnl.total_income


def test_recording_the_deposit_moves_no_figure_of_the_year_deposited(world):
    """Closed with today's rules, deposited with them: the filing changes nothing."""
    conn, _, _ = world
    ruled_2024(conn)
    before = result_2024(conn)
    close(conn)

    mark_bnb_filed(conn, 2024, WHO)
    assert integrity_check(conn, 2024)["is_clean"]
    assert result_2024(conn) == before == (Decimal("1920.00"), Decimal("2020.00"))


def frozen_before_the_rules(conn, closed_at, *, appropriation=False, gross=False):
    """The snapshot as a version that did not record its rules would have left it.

    ``appropriation``: its P&L already kept 69/79 apart (``appropriation_rows``); ``gross``:
    it already showed 752 and 652 side by side. Otherwise the older forms.
    """
    row = conn.execute("SELECT pnl_json FROM year_snapshots WHERE year = 2024").fetchone()
    pnl = json.loads(row["pnl_json"])
    if not appropriation:
        pnl.pop("appropriation_rows", None)
    if not gross:
        realised = [r for r in pnl["rows"] if r["account_code"] in ("752", "652")]
        net = sum(
            (
                Decimal(str(r["amount"])) * (1 if r["account_code"] == "752" else -1)
                for r in realised
            ),
            Decimal("0"),
        )
        pnl["rows"] = [r for r in pnl["rows"] if r["account_code"] not in ("752", "652")]
        pnl["rows"].append({"account_code": "752", "account_label": "net", "amount": str(net)})
    conn.execute(
        "UPDATE year_snapshots SET closed_at = ?, metadata_json = ?, pnl_json = ? "
        "WHERE year = 2024",
        (
            closed_at,
            json.dumps({"bs_presentation": "filed", "mixed_credit_notes": True}),
            json.dumps(pnl),
        ),
    )
    conn.commit()


def test_a_year_frozen_before_the_rules_keeps_their_old_form_once_deposited(world):
    """792 stays in the result and 752/652 are netted, as such a year was deposited."""
    conn, _, _ = world
    ruled_2024(conn)
    close(conn)
    frozen_before_the_rules(conn, "2026-10-01T09:00:00+00:00")

    mark_bnb_filed(conn, 2024, WHO)
    # 1,720 + 300 - 100 + 140: the withdrawal in the result; income 1,720 + 200 net + 140.
    assert result_2024(conn) == (Decimal("2060.00"), Decimal("2060.00"))


def test_a_snapshot_without_its_rules_is_read_by_what_it_holds(world):
    """Its P&L kept 69/79 apart and netted 752/652: that is how the year keeps reading."""
    conn, _, _ = world
    ruled_2024(conn)
    close(conn)
    frozen_before_the_rules(conn, "2026-12-24T19:00:00+00:00", appropriation=True)

    mark_bnb_filed(conn, 2024, WHO)
    assert result_2024(conn) == (Decimal("1920.00"), Decimal("1920.00"))


def test_a_reversal_on_652_in_an_older_snapshot_reads_as_the_gross_form(world):
    """-90 on 652 alone: the net form would have shown +90 on 752, so the snapshot is gross."""
    from komptine.year_close import old_form_years

    conn, _, _ = world
    for code, label, kind in (("652", "Losses on current assets", "expense"),):
        if conn.execute("SELECT 1 FROM accounts WHERE code = ?", (code,)).fetchone() is None:
            add_account(conn, code, label, kind)
    entry(conn, "2024-03-01", [("550", "1000.00", "0"), ("7000", "0", "1000.00")])
    entry(conn, "2024-06-01", [("550", "90.00", "0"), ("652", "0", "90.00")])
    before = result_2024(conn)
    close(conn)
    frozen_before_the_rules(conn, "2026-12-24T19:00:00+00:00", appropriation=True, gross=True)

    mark_bnb_filed(conn, 2024, WHO)
    assert 2024 not in old_form_years(conn, "realised_gains_gross")
    assert result_2024(conn) == before
    assert integrity_check(conn, 2024)["is_clean"]


@pytest.mark.parametrize(
    "closed_at, deposited",
    [
        # Closed once 752/652 showed gross, before snapshots recorded their rules.
        ("2026-12-28T10:00:00+00:00", {"752": Decimal("300.00"), "652": Decimal("100.00")}),
        # Closed before: the exercise was deposited netted.
        ("2026-12-20T10:00:00+00:00", {"752": Decimal("200.00")}),
    ],
    ids=["after-the-rule", "before-the-rule"],
)
def test_a_long_exercise_reads_its_realised_lines_as_its_deposit(world, closed_at, deposited):
    """2023 and 2024 are one exercise: 300.00 on 752 in 2023, 100.00 on 652 in 2024. Each
    year's snapshot holds one line, which both forms read the same, so neither told the form:
    both were taken for the net one, and recording the deposit turned the exercise's 300.00 /
    100.00 into 200.00 / 0.00, integrity clean. The exercise is read as one deposit: by the
    time its snapshots were closed, where none of them can tell."""
    from komptine.year_close import old_form_years

    conn, _, _ = world
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2023, 2024]]')"
    )
    for code, label, kind in (
        ("752", "Gains on current assets", "income"),
        ("652", "Losses on current assets", "expense"),
    ):
        add_account(conn, code, label, kind)
    conn.commit()
    entry(conn, "2023-03-01", [("550", "1000.00", "0"), ("7000", "0", "1000.00")])
    entry(conn, "2023-05-01", [("550", "300.00", "0"), ("752", "0", "300.00")])
    entry(conn, "2024-06-01", [("652", "100.00", "0"), ("550", "0", "100.00")])

    def realised():
        pnl = profit_and_loss(conn, "2023-01-01", "2024-12-31")
        return {r.account_code: r.amount for r in pnl.rows if r.account_code in ("752", "652")}

    assert realised() == {"752": Decimal("300.00"), "652": Decimal("100.00")}
    for year in (2023, 2024):
        close(conn, year)
        conn.execute(
            "UPDATE year_snapshots SET closed_at = ?, metadata_json = ? WHERE year = ?",
            (closed_at, json.dumps({"bs_presentation": "filed", "mixed_credit_notes": True}), year),
        )
    conn.commit()

    mark_bnb_filed(conn, 2024, WHO)
    assert realised() == deposited
    assert (2023 in old_form_years(conn, "realised_gains_gross")) == ("652" not in deposited)
    assert integrity_check(conn, 2023)["is_clean"] and integrity_check(conn, 2024)["is_clean"]


def test_a_netted_year_keeps_its_form_beside_a_later_gross_one(world):
    """2023 and 2024 are one exercise. 2023 had 300.00 on 752 and 100.00 on 652, and its
    older snapshot netted them (200.00 on 752); 2024 was closed with its rules recorded, the
    gross form. Its P&L alone shows one line, but its frozen trial balance shows both
    accounts moving: 2023 is read as netted, never from 2024, and stays as frozen."""
    from komptine.year_close import old_form_years

    conn, _, _ = world
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2023, 2024]]')"
    )
    for code, label, kind in (
        ("752", "Gains on current assets", "income"),
        ("652", "Losses on current assets", "expense"),
    ):
        add_account(conn, code, label, kind)
    conn.commit()
    entry(conn, "2023-03-01", [("550", "1000.00", "0"), ("7000", "0", "1000.00")])
    entry(conn, "2023-05-01", [("550", "300.00", "0"), ("752", "0", "300.00")])
    entry(conn, "2023-06-01", [("652", "100.00", "0"), ("550", "0", "100.00")])
    entry(conn, "2024-03-01", [("550", "500.00", "0"), ("7000", "0", "500.00")])
    close(conn, 2023)
    pnl = json.loads(
        conn.execute("SELECT pnl_json FROM year_snapshots WHERE year = 2023").fetchone()[0]
    )
    pnl["rows"] = [r for r in pnl["rows"] if r["account_code"] not in ("752", "652")]
    pnl["rows"].append({"account_code": "752", "account_label": "net", "amount": "200.00"})
    pnl["total_income"], pnl["total_expenses"] = "1200.00", "0.00"  # the net form's totals
    conn.execute(
        "UPDATE year_snapshots SET closed_at = ?, metadata_json = ?, pnl_json = ?"
        " WHERE year = 2023",
        (
            "2026-10-01T09:00:00+00:00",
            json.dumps({"bs_presentation": "filed", "mixed_credit_notes": True}),
            json.dumps(pnl),
        ),
    )
    conn.commit()
    close(conn, 2024)

    mark_bnb_filed(conn, 2024, WHO)
    assert 2023 in old_form_years(conn, "realised_gains_gross")
    assert 2024 not in old_form_years(conn, "realised_gains_gross")
    realised = profit_and_loss(conn, "2023-01-01", "2023-12-31").rows
    assert {r.account_code: r.amount for r in realised if r.account_code in ("752", "652")} == {
        "752": Decimal("200.00")
    }
    for year in (2023, 2024):
        assert integrity_check(conn, year)["diffs"] == [], year


@pytest.mark.parametrize(
    "lines, netted, totals",
    [
        # 90 credited on 652, a loss reversed: netted, a gain of 90 on 752.
        ([("550", "90.00", "0"), ("652", "0", "90.00")], {"752": "90.00"}, ("1090.00", "0.00")),
        # 90 debited on 752, a gain reversed: netted, a loss of 90 on 652.
        ([("752", "90.00", "0"), ("550", "0", "90.00")], {"652": "90.00"}, ("1000.00", "90.00")),
    ],
    ids=["652-reversed", "752-reversed"],
)
def test_a_reversal_netted_onto_the_other_account_keeps_its_form(world, lines, netted, totals):
    """2023 and 2024 are one exercise. One reversal of 90 on one account, which the older
    2023 snapshot showed netted on the other; 2024 recorded the gross form. Its frozen trial
    balance gives each account's amount, which its P&L shows moved: 2023 is read as netted,
    never from 2024, and stays as frozen."""
    from komptine.year_close import old_form_years

    conn, _, _ = world
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2023, 2024]]')"
    )
    for code, label, kind in (
        ("752", "Gains on current assets", "income"),
        ("652", "Losses on current assets", "expense"),
    ):
        add_account(conn, code, label, kind)
    conn.commit()
    entry(conn, "2023-03-01", [("550", "1000.00", "0"), ("7000", "0", "1000.00")])
    entry(conn, "2023-06-01", lines)
    entry(conn, "2024-03-01", [("550", "500.00", "0"), ("7000", "0", "500.00")])
    close(conn, 2023)
    pnl = json.loads(
        conn.execute("SELECT pnl_json FROM year_snapshots WHERE year = 2023").fetchone()[0]
    )
    pnl["rows"] = [r for r in pnl["rows"] if r["account_code"] not in ("752", "652")]
    pnl["rows"] += [
        {"account_code": code, "account_label": "net", "amount": amount}
        for code, amount in netted.items()
    ]
    pnl["total_income"], pnl["total_expenses"] = totals
    conn.execute(
        "UPDATE year_snapshots SET closed_at = ?, metadata_json = ?, pnl_json = ?"
        " WHERE year = 2023",
        (
            "2026-10-01T09:00:00+00:00",
            json.dumps({"bs_presentation": "filed", "mixed_credit_notes": True}),
            json.dumps(pnl),
        ),
    )
    conn.commit()
    close(conn, 2024)

    mark_bnb_filed(conn, 2024, WHO)
    assert 2023 in old_form_years(conn, "realised_gains_gross")
    realised = profit_and_loss(conn, "2023-01-01", "2023-12-31").rows
    assert {r.account_code: r.amount for r in realised if r.account_code in ("752", "652")} == {
        code: Decimal(amount) for code, amount in netted.items()
    }
    for year in (2023, 2024):
        assert integrity_check(conn, year)["diffs"] == [], year


def _older_snapshot(conn, year, closed_at, *, netted=None, totals=None, drop_tb=()):
    """Rewrite ``year``'s snapshot as a version that recorded no rules left it."""
    row = conn.execute(
        "SELECT pnl_json, trial_balance_json FROM year_snapshots WHERE year = ?", (year,)
    ).fetchone()
    pnl, tb = json.loads(row[0]), json.loads(row[1])
    if netted is not None:
        pnl["rows"] = [r for r in pnl["rows"] if r["account_code"] not in ("752", "652")]
        pnl["rows"] += [
            {"account_code": code, "account_label": "net", "amount": amount}
            for code, amount in netted.items()
        ]
        pnl["total_income"], pnl["total_expenses"] = totals
    tb = [r for r in tb if r["account_code"] not in drop_tb]
    conn.execute(
        "UPDATE year_snapshots SET closed_at = ?, metadata_json = ?, pnl_json = ?,"
        " trial_balance_json = ? WHERE year = ?",
        (
            closed_at,
            json.dumps({"bs_presentation": "filed", "mixed_credit_notes": True}),
            json.dumps(pnl),
            json.dumps(tb),
            year,
        ),
    )
    conn.commit()


def _realised_accounts(conn):
    for code, label, kind in (
        ("752", "Gains on current assets", "income"),
        ("652", "Losses on current assets", "expense"),
    ):
        add_account(conn, code, label, kind)
    conn.commit()


def test_a_year_closed_before_the_gross_rule_cannot_hold_it(world):
    """2023 and 2024 are one exercise. 2023, closed in October 2026, netted 300.00 on 752
    and 100.00 on 652 to 200.00, and its frozen trial balance has no line for them (the
    older snapshots left out the lines the positions derive); 2024 recorded the gross form.
    Nothing in 2023's snapshot tells, but before 24 December 2026 every P&L was netted: 2023
    keeps the net form, never 2024's."""
    from komptine.year_close import old_form_years

    conn, _, _ = world
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2023, 2024]]')"
    )
    _realised_accounts(conn)
    entry(conn, "2023-03-01", [("550", "1000.00", "0"), ("7000", "0", "1000.00")])
    entry(conn, "2023-05-01", [("550", "300.00", "0"), ("752", "0", "300.00")])
    entry(conn, "2023-06-01", [("652", "100.00", "0"), ("550", "0", "100.00")])
    entry(conn, "2024-03-01", [("550", "500.00", "0"), ("7000", "0", "500.00")])
    close(conn, 2023)
    _older_snapshot(
        conn,
        2023,
        "2026-10-01T09:00:00+00:00",
        netted={"752": "200.00"},
        totals=("1200.00", "0.00"),
        drop_tb=("752", "652"),
    )
    close(conn, 2024)

    mark_bnb_filed(conn, 2024, WHO)
    assert 2023 in old_form_years(conn, "realised_gains_gross")
    realised = profit_and_loss(conn, "2023-01-01", "2023-12-31").rows
    assert {r.account_code: r.amount for r in realised if r.account_code in ("752", "652")} == {
        "752": Decimal("200.00")
    }
    # The books here book 752/652 themselves: the trial balance the fixture cut differs, but
    # the P&L, which the form moves, reads as frozen.
    diffs = integrity_check(conn, 2023)["diffs"]
    assert [d for d in diffs if d["section"] == "pnl"] == []


def test_two_filed_years_closed_gross_are_not_netted_together(world):
    """2024 (300.00 on 752) and 2025 (100.00 on 652), two exercises of a year, closed
    between 24 December 2026 and the day snapshots recorded their rules: computed gross,
    each with one line, which both forms read the same. Taken for the net form, a P&L over
    both years netted them to 200.00 on 752 once deposited."""
    from komptine.year_close import old_form_years

    conn, _, _ = world
    _realised_accounts(conn)
    entry(conn, "2024-03-01", [("550", "1000.00", "0"), ("7000", "0", "1000.00")])
    entry(conn, "2024-05-01", [("550", "300.00", "0"), ("752", "0", "300.00")])
    entry(conn, "2025-06-01", [("652", "100.00", "0"), ("550", "0", "100.00")])
    for year in (2024, 2025):
        close(conn, year)
        _older_snapshot(conn, year, "2026-12-28T10:00:00+00:00")
    for year in (2024, 2025):
        mark_bnb_filed(conn, year, WHO)

    assert not {2024, 2025} & old_form_years(conn, "realised_gains_gross")
    pnl = profit_and_loss(conn, "2024-01-01", "2025-12-31")
    assert {r.account_code: r.amount for r in pnl.rows if r.account_code in ("752", "652")} == {
        "752": Decimal("300.00"),
        "652": Decimal("100.00"),
    }


def test_a_snapshot_without_its_rules_is_read_by_the_second_a_rule_took_effect(world):
    """#12 reached master at 17:40:22 UTC on 24 December 2026: a close at noon was without it."""
    from komptine.year_close import old_form_years

    conn, _, _ = world
    ruled_2024(conn)
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)

    frozen_before_the_rules(conn, "2026-12-24T12:00:00+00:00", appropriation=True, gross=True)
    assert 2024 in old_form_years(conn, "non_recurring_legal_chart")
    frozen_before_the_rules(conn, "2026-12-24T17:40:22+00:00", appropriation=True, gross=True)
    assert 2024 not in old_form_years(conn, "non_recurring_legal_chart")
    # A rule the snapshot's own P&L shows is read there, whatever the hour.
    assert 2024 not in old_form_years(conn, "realised_gains_gross")
    frozen_before_the_rules(conn, "2026-12-24T18:00:00+00:00", appropriation=True)
    assert 2024 in old_form_years(conn, "realised_gains_gross")


# --- what a year carries into the next ----------------------------------------------------


def late_invoice_of_the_filed_year(conn):
    """2024 deposited, 2025 closed, and an invoice of 2024 paid in 2026."""
    profitable_2024(conn)
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)
    close(conn, 2025)
    document(conn, "late", "2024-12-15", "121.00")
    return movement(conn, "2026-01-15", "-121.00")


NEXT = "would change closed year 2025"


def test_a_filed_year_correction_is_refused_where_it_moves_the_next_closed_year(world):
    """The override answers for the document's own year, not for the years that carry it."""
    conn, _, _ = world
    payment = late_invoice_of_the_filed_year(conn)
    book_bank_transaction(conn, payment, "6120")
    conn.commit()

    refused(
        conn,
        lambda: manual_match(
            conn, payment, "late", allow_filed_year=True, username=WHO, reason="late invoice"
        ),
        says="Matching this document to the payment " + NEXT,
        year=2025,
    )
    assert integrity_check(conn, 2024)["is_clean"]


def test_booking_the_payment_of_a_filed_year_correction_is_refused_there_too(world):
    """Matched first, the document moves nothing; the entry of its payment would."""
    conn, _, _ = world
    payment = late_invoice_of_the_filed_year(conn)
    manual_match(conn, payment, "late", allow_filed_year=True, username=WHO, reason="late invoice")
    conn.commit()
    assert integrity_check(conn, 2025)["is_clean"]

    refused(
        conn,
        lambda: book_bank_transaction(conn, payment, "6120"),
        says="Posting this entry " + NEXT,
        year=2025,
    )
    assert integrity_check(conn, 2024)["is_clean"]


def test_a_filed_year_correction_goes_through_while_no_later_year_is_locked(world):
    conn, _, _ = world
    profitable_2024(conn)
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)
    document(conn, "late", "2024-12-15", "121.00")
    payment = movement(conn, "2025-01-15", "-121.00")

    manual_match(conn, payment, "late", allow_filed_year=True, username=WHO, reason="late invoice")
    book_bank_transaction(conn, payment, "6120")
    conn.commit()

    moved = {d["account_or_grid"] for d in integrity_check(conn, 2024)["diffs"]}
    assert "grid_59" in moved  # the superuser's decision: the deposited year now deducts it


def an_override_of_2024_then_a_filed_2025(conn, client):
    """The override corrects filed 2024; then 2024 is withdrawn, the invoice redated into
    2025, and 2025 closed and filed. Returns the payment, still unbooked."""
    profitable_2024(conn)
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)
    document(conn, "late", "2024-12-15", "121.00")
    payment = movement(conn, "2026-01-15", "-121.00")
    manual_match(conn, payment, "late", allow_filed_year=True, username=WHO, reason="late invoice")
    conn.commit()
    withdraw_bnb_filing(conn, 2024, WHO)
    reopen_year(conn, 2024, reopened_by=WHO, reason="the invoice is of December 2025")
    conn.commit()
    moved = client.patch("/documents/late", json={"document_date": "2025-12-15"})
    assert moved.status_code == 200, moved.text
    conn.commit()
    close(conn, 2025)
    mark_bnb_filed(conn, 2025, WHO)
    return payment


def test_an_override_answers_for_its_own_filing_only(world):
    """Granted for filed 2024, it does not answer for filed 2025."""
    conn, client, _ = world
    payment = an_override_of_2024_then_a_filed_2025(conn, client)

    refused(
        conn,
        lambda: book_bank_transaction(conn, payment, "6120"),
        says="BNB-filed year 2025 reads that document's VAT",
        year=2025,
    )


def test_an_override_recorded_before_its_filing_was_named_answers_for_none_after(world):
    """An override row without its filing answers only for a filing recorded before it."""
    conn, client, _ = world
    payment = an_override_of_2024_then_a_filed_2025(conn, client)
    (row,) = conn.execute("SELECT id, changes FROM audit_log WHERE action = 'filed_year_override'")
    older = {
        k: v for k, v in json.loads(row["changes"]).items() if k not in ("filed_year", "filing")
    }
    # Recorded, as such a row was, before today's filing of 2025.
    conn.execute(
        "UPDATE audit_log SET changes = ?, created_at = '2026-06-01 10:00:00' WHERE id = ?",
        (json.dumps(older), row["id"]),
    )
    conn.commit()

    refused(
        conn,
        lambda: book_bank_transaction(conn, payment, "6120"),
        says="BNB-filed year 2025 reads that document's VAT",
        year=2025,
    )


def an_older_override_of_filed_2024(conn, created_at):
    """2024 filed, a late invoice matched by the override, its row in the older form."""
    profitable_2024(conn)
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)
    document(conn, "late", "2024-12-15", "121.00")
    payment = movement(conn, "2025-01-15", "-121.00")
    manual_match(conn, payment, "late", allow_filed_year=True, username=WHO, reason="late invoice")
    (row,) = conn.execute("SELECT id, changes FROM audit_log WHERE action = 'filed_year_override'")
    older = {
        k: v for k, v in json.loads(row["changes"]).items() if k not in ("filed_year", "filing")
    }
    filed_at = conn.execute("SELECT bnb_filed_at FROM annual_filings WHERE year = 2024").fetchone()
    conn.execute(
        "UPDATE audit_log SET changes = ?, created_at = ? WHERE id = ?",
        (json.dumps(older), created_at(str(filed_at[0])), row["id"]),
    )
    conn.commit()
    return payment


def test_an_older_override_of_the_filing_s_own_second_answers_for_nothing(world):
    """Recorded to the second: in the filing's own second, which came first is unknown."""
    conn, _, _ = world
    payment = an_older_override_of_filed_2024(conn, lambda filed: filed[:19].replace("T", " "))

    refused(
        conn,
        lambda: book_bank_transaction(conn, payment, "6120"),
        says="BNB-filed year 2024 reads that document's VAT",
    )


def test_an_older_override_of_a_later_second_answers_for_its_filing(world):
    conn, _, _ = world

    def a_minute_later(filed: str) -> str:
        moment = datetime.datetime.fromisoformat(filed) + datetime.timedelta(minutes=1)
        return moment.strftime("%Y-%m-%d %H:%M:%S")

    payment = an_older_override_of_filed_2024(conn, a_minute_later)
    book_bank_transaction(conn, payment, "6120")
    conn.commit()
    moved = {d["account_or_grid"] for d in integrity_check(conn, 2024)["diffs"]}
    assert "grid_59" in moved  # the superuser's decision: the deposited year now deducts it


def test_a_payment_matched_before_the_filing_is_not_booked_into_the_filed_year(world):
    """No override was asked for: 2024 was open when the invoice met its payment."""
    conn, _, _ = world
    profitable_2024(conn)
    document(conn, "late", "2024-12-15", "121.00")
    payment = movement(conn, "2025-01-15", "-121.00")
    manual_match(conn, payment, "late", username=WHO)
    conn.commit()
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)

    with pytest.raises(KomptineError, match="BNB-filed year 2024 reads that document's VAT"):
        book_bank_transaction(conn, payment, "6120")
    conn.rollback()
    assert integrity_check(conn, 2024)["is_clean"]
    assert (
        conn.execute(
            "SELECT 1 FROM journal_entries WHERE bank_transaction_id = ?", (payment,)
        ).fetchone()
        is None
    )


def test_the_override_of_one_document_does_not_answer_for_another(world):
    """Two invoices of the filed year on one payment: only the one the override matched."""
    conn, _, _ = world
    profitable_2024(conn)
    document(conn, "early", "2024-12-10", "121.00")
    document(conn, "late", "2024-12-15", "121.00")
    payment = movement(conn, "2025-01-15", "-242.00")
    manual_match(conn, payment, "early", username=WHO)
    conn.commit()
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)
    manual_match(conn, payment, "late", allow_filed_year=True, username=WHO, reason="late invoice")
    conn.commit()

    with pytest.raises(KomptineError, match="pays document early"):
        book_bank_transaction(conn, payment, "6120")
    conn.rollback()
    assert integrity_check(conn, 2024)["is_clean"]


def test_an_entry_dated_before_the_closed_year_is_refused(world):
    """2023 was never closed here, and every balance of 2024 starts from it."""
    conn, _, _ = world
    profitable_2024(conn)
    close(conn)

    refused(
        conn,
        lambda: entry(conn, "2023-12-15", [("6120", "100.00", "0"), ("550", "0", "100.00")]),
        says="Posting this entry " + CLOSED,
    )
    assert conn.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0] == 4


def test_a_document_of_an_earlier_open_year_is_refused_where_it_moves_the_closed_one(world):
    """Its VAT lands in 2023, and stays a claim on the State through closed 2024.

    2023 is a year of the books here: one dated before the books is counted with its
    payment (the next test).
    """
    conn, _, _ = world
    paid(conn, "p23", "2023-06-01", "2023-06-10")
    profitable_2024(conn)
    close(conn)
    document(conn, "old", "2023-12-15", "121.00")
    payment = movement(conn, "2025-01-15", "-121.00")
    book_bank_transaction(conn, payment, "6120")
    conn.commit()

    refused(conn, lambda: manual_match(conn, payment, "old", username=WHO))
    assert (
        conn.execute("SELECT COUNT(*) FROM allocations WHERE document_id = 'old'").fetchone()[0]
        == 0
    )


def test_a_document_dated_before_the_books_leaves_the_closed_year_alone(world):
    """Its VAT is counted with its payment of 2025: closed 2024 reads nothing of it."""
    conn, _, _ = world
    profitable_2024(conn)
    close(conn)
    document(conn, "old", "2023-12-15", "121.00")
    payment = movement(conn, "2025-01-15", "-121.00")
    book_bank_transaction(conn, payment, "6120")
    conn.commit()

    goes_through(conn, lambda: manual_match(conn, payment, "old", username=WHO))
    assert (
        conn.execute("SELECT COUNT(*) FROM allocations WHERE document_id = 'old'").fetchone()[0]
        == 1
    )


def a_closed_year_after_an_open_one(conn):
    """2025 closed, 2024 never closed here: 2024's balances still open 2025."""
    paid(conn, "p24", "2024-06-01", "2024-06-10")
    paid(conn, "p25", "2025-04-01", "2025-04-10")
    close(conn, 2025)


def test_an_entry_moved_into_an_earlier_open_year_is_refused(world):
    """Both dates are open; the closed year between them is read through 2024's balances."""
    conn, _, _ = world
    a_closed_year_after_an_open_one(conn)
    entry_id = entry(conn, "2026-03-01", [("6120", "100.00", "0"), ("550", "0", "100.00")])

    refused(
        conn,
        lambda: update_journal_entry(
            conn,
            entry_id,
            "2024-03-01",
            "OD",
            "Beta SRL",
            [
                JournalEntryLine("6120", Decimal("100.00"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("100.00")),
            ],
        ),
        says="Changing this journal entry " + NEXT,
        year=2025,
    )
    day = conn.execute("SELECT entry_date FROM journal_entries WHERE id = ?", (entry_id,))
    assert day.fetchone()[0] == "2026-03-01"


def test_an_entry_moved_within_the_open_years_goes_through(world):
    conn, _, _ = world
    a_closed_year_after_an_open_one(conn)
    entry_id = entry(conn, "2026-03-01", [("6120", "100.00", "0"), ("550", "0", "100.00")])

    goes_through(
        conn,
        lambda: update_journal_entry(
            conn,
            entry_id,
            "2027-03-01",
            "OD",
            "Beta SRL",
            [
                JournalEntryLine("6120", Decimal("100.00"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("100.00")),
            ],
        ),
        year=2025,
    )


def test_a_document_moved_into_an_earlier_open_year_is_refused(world):
    """Its VAT and the net of its payment's entry would land in 2024, and carry into 2025."""
    conn, client, _ = world
    a_closed_year_after_an_open_one(conn)
    paid(conn, "p26", "2026-02-01", "2026-02-10")

    answer_refused(
        conn,
        client.patch("/documents/p26", json={"document_date": "2024-12-15"}),
        says="Changing document p26 " + NEXT,
        year=2025,
    )
    day = conn.execute("SELECT document_date FROM documents WHERE id = 'p26'").fetchone()[0]
    assert day == "2026-02-01"


# --- what was there before the first closed year -----------------------------------------


def asset_brought_in_with_the_opening(conn):
    """A press of 2022 in the opening balances of 2024, with what was depreciated before."""
    profitable_2024(conn)
    for code, label in (("2400", "Equipment"), ("2409", "Depreciation taken")):
        add_account(conn, code, label, "asset")
    add_account(conn, "6302", "Depreciation", "expense")
    entry(
        conn,
        "2024-01-01",
        [("2400", "12000.00", "0"), ("2409", "0", "4400.00"), ("550", "0", "7600.00")],
        journal="OUV",
    )
    asset = fixed_assets.add_asset(
        conn,
        "Old press",
        "2400",
        "6302",
        "2409",
        "2022-03-01",
        "12000.00",
        5,
        prior_accumulated_depreciation="4400",
        prior_accumulated_through_year=2023,
    )
    conn.commit()
    close(conn)
    return asset


def test_an_asset_of_the_opening_balances_keeps_its_depreciation(world):
    """Acquired in a year never closed here, it depreciates in the closed one."""
    conn, _, _ = world
    asset = asset_brought_in_with_the_opening(conn)

    refused(
        conn,
        lambda: fixed_assets.update_asset(conn, asset, useful_life_years=10),
        says="Changing this asset " + CLOSED,
    )
    refused(conn, lambda: fixed_assets.void_asset(conn, asset), says="Voiding this asset " + CLOSED)
    goes_through(conn, lambda: fixed_assets.update_asset(conn, asset, label="Hydraulic press"))


def test_an_asset_of_the_open_year_is_changed_without_a_question(world):
    from komptine.locked_years import hold

    conn, _, _ = world
    asset_of_2024(conn)
    asset = fixed_assets.add_asset(
        conn, "Laptop", "2400", "6302", "2409", "2025-03-01", "1500.00", 3
    )
    conn.commit()

    fixed_assets.update_asset(conn, asset, useful_life_years=4)
    with hold(conn, "Writing", fixed_assets._years_an_asset_reaches(conn, asset, {})) as inner:
        assert inner is conn
    assert integrity_check(conn, 2024)["is_clean"]


def test_a_position_opened_before_the_closed_year_keeps_valuing_it(world):
    conn, _, _ = world
    profitable_2024(conn)
    add_account(conn, "5101", "Token wallet", "asset")
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('non_monetary_currencies', ?)",
        (json.dumps(["BTC"]),),
    )
    for day, rate in (("2023-12-31", "22000"), ("2024-12-31", "20000")):
        conn.execute(
            "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate, source) "
            "VALUES ('BTC', 'EUR', ?, ?, 'test')",
            (day, rate),
        )
    bought = create_journal_entry(
        conn,
        "2023-06-01",
        "OD",
        "Two tokens bought",
        [
            JournalEntryLine(
                "5101",
                Decimal("2"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("2"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("50000")),
        ],
    )
    position = create_position(
        conn,
        "5101",
        "BTC",
        "2023-06-01",
        Decimal("2"),
        Decimal("25000"),
        "impairment_only",
        journal_entry_id=bought,
    )
    conn.commit()
    close(conn)

    refused(
        conn,
        lambda: void_position(conn, position),
        says="Voiding this position would leave closed year 2024 with figures that cannot",
    )
    assert (
        conn.execute("SELECT is_void FROM positions WHERE id = ?", (position,)).fetchone()[0] == 0
    )


# --- a long first exercise, deposited once -------------------------------------------------


def test_every_year_of_a_deposited_long_exercise_reads_as_filed(world):
    """2023 and 2024 are one exercise: the deposit of 2024 is the deposit of both."""
    conn, _, _ = world
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2023, 2024]]')"
    )
    conn.commit()
    paid(conn, "a23", "2023-10-01", "2023-10-10")
    profitable_2024(conn)
    close_year(conn, 2023, closed_by=WHO, force_warnings=True)
    close_year(conn, 2024, closed_by=WHO, force_warnings=True)
    mark_bnb_filed(conn, 2024, WHO)
    conn.commit()

    assert year_lock(conn, 2023) == "BNB-filed"
    assert locked_years(conn) == {2023: "BNB-filed", 2024: "BNB-filed"}
    # A year of the deposit cannot be reopened: the refusal says what can be done.
    refused(
        conn,
        lambda: entry(conn, "2022-12-15", [("6120", "100.00", "0"), ("550", "0", "100.00")]),
        says="would change BNB-filed year 2023: .* Withdraw the BNB filing first",
        year=2023,
    )
    # And a sanctioned correction of a closed year does not open it.
    conn.execute("INSERT INTO closed_year_correction_active (token) VALUES ('t')")
    assert locked_years(conn) == {2023: "BNB-filed", 2024: "BNB-filed"}
    conn.rollback()


def a_long_exercise_deposited_on_its_last_year(conn):
    """2023 and 2024 are one exercise, the books start in 2024, and only 2024 is closed.

    The deposit is recorded under 2024, whose snapshot holds the exercise's result and
    balance sheet but only 2024's VAT quarters; 2023 has no snapshot of its own.
    """
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2023, 2024]]')"
    )
    conn.commit()
    profitable_2024(conn)
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)
    conn.commit()


def test_an_invoice_of_a_deposited_long_exercise_s_first_year_is_not_matched(world):
    """Its VAT reads in the fourth quarter of 2023, a year of the deposit."""
    conn, _, _ = world
    a_long_exercise_deposited_on_its_last_year(conn)
    document(conn, "dec", "2023-12-15", "121.00")
    payment = movement(conn, "2025-01-10", "-121.00")
    book_bank_transaction(conn, payment, "6120")
    conn.commit()

    refused(
        conn,
        lambda: manual_match(conn, payment, "dec", username=WHO),
        says="in BNB-filed year 2023",
    )
    assert compute_vat_return(conn, 2023, 4).grids["59"] == 0


def test_a_document_moved_into_a_deposited_long_exercise_s_first_year_is_refused(world):
    """No snapshot of 2023 holds its quarters: they must read the same after the write."""
    conn, client, _ = world
    a_long_exercise_deposited_on_its_last_year(conn)
    paid(conn, "jan", "2025-01-05", "2025-01-10")

    answer_refused(
        conn,
        client.patch("/documents/jan", json={"document_date": "2023-12-15"}),
        says="would change BNB-filed year 2023: grid 59 of the VAT return 2023 Q4",
    )
    day = conn.execute("SELECT document_date FROM documents WHERE id = 'jan'").fetchone()[0]
    assert day == "2025-01-05"


def test_a_reclassification_in_a_deposited_long_exercise_s_first_year_is_refused(world):
    """The deposit's turnover holds 2023's sales: moving them from 700 to 740 changes it."""
    conn, _, _ = world
    add_account(conn, "7400", "Other operating income", "income")
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2023, 2024]]')"
    )
    conn.commit()
    document(conn, "s23", "2023-06-01", "121.00", grid="03", kind="sale_invoice")
    receipt = movement(conn, "2023-06-10", "121.00")
    manual_match(conn, receipt, "s23", username=WHO)
    book_bank_transaction(conn, receipt, "7000")
    profitable_2024(conn)
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)
    conn.commit()

    refused(
        conn,
        lambda: entry(conn, "2023-12-31", [("7000", "100.00", "0"), ("7400", "0", "100.00")]),
        says="would change BNB-filed year 2023",
    )


def an_unreadable_vat_setting(conn):
    """A VAT filing start no release can read: no VAT quarter can be computed."""
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('vat_filing', 'quarter'), "
        "('vat_filing_start', 'Q5 2024')"
    )
    conn.commit()


def test_a_reclassification_is_refused_while_the_vat_cannot_be_computed(world):
    """2023's quarters cannot be read: its accounts still can, and still hold."""
    conn, _, _ = world
    add_account(conn, "7400", "Other operating income", "income")
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2023, 2024]]')"
    )
    conn.commit()
    document(conn, "s23", "2023-06-01", "121.00", grid="03", kind="sale_invoice")
    receipt = movement(conn, "2023-06-10", "121.00")
    manual_match(conn, receipt, "s23", username=WHO)
    book_bank_transaction(conn, receipt, "7000")
    profitable_2024(conn)
    close(conn)
    mark_bnb_filed(conn, 2024, WHO)
    conn.commit()
    an_unreadable_vat_setting(conn)

    with pytest.raises(KomptineError, match="would change BNB-filed year 2023"):
        entry(conn, "2023-12-31", [("7000", "100.00", "0"), ("7400", "0", "100.00")])
    conn.rollback()
    assert (
        conn.execute("SELECT 1 FROM journal_entry_lines WHERE account_code = '7400'").fetchone()
        is None
    )


def test_a_closed_year_is_judged_by_its_accounts_while_the_vat_cannot_be_computed(world):
    """2024's integrity check cannot run: its accounts still hold."""
    conn, client, _ = world
    linked_by_hand(conn, entry_day="2024-12-31", vat_date="2024-12-31", doc_day="2025-01-05")
    an_unreadable_vat_setting(conn)
    lines = [
        {"vat_rate": "0", "base_amount": "121.00", "vat_amount": "0.00", "vat_grid_code": "82"}
    ]

    response = client.put("/documents/d1/vat-lines", json={"vat_lines": lines})
    assert response.status_code == 400, response.text
    assert CLOSED in response.json()["detail"]
    conn.commit()
    assert conn.execute("SELECT vat_amount FROM documents WHERE id = 'd1'").fetchone()[0] == "21.00"


def test_komptine_s_vat_filing_may_not_end_within_a_deposited_long_exercise(world):
    """2023 has no snapshot, but it was deposited with 2024: its quarters keep their engine."""
    conn, _, _ = world
    conn.execute("INSERT INTO company_info (key, value) VALUES ('vat_regime', 'quarterly')")
    enable_vat_filing(conn, start="2023-Q1", basis="komptine files", username=WHO)
    end_vat_filing(conn, from_quarter="2024-Q1", basis="an accountant files", username=WHO)
    conn.commit()
    a_long_exercise_deposited_on_its_last_year(conn)

    with pytest.raises(ValidationError, match="2023 is closed"):
        end_vat_filing(conn, from_quarter="2023-Q4", basis="earlier", username=WHO)
    conn.rollback()
    assert filing_mode(conn).end == (2024, 1)


@pytest.mark.parametrize("groups", ["[]", "[[2022, 2023, 2024]]"])
def test_a_deposited_long_exercise_keeps_its_years(world, groups):
    """Taking 2023 out of the deposit, or adding 2022, changes the deposited accounts."""
    conn, client, _ = world
    document(conn, "s23", "2023-06-01", "363.00", grid="03", kind="sale_invoice")
    receipt = movement(conn, "2023-06-10", "363.00")
    manual_match(conn, receipt, "s23", username=WHO)
    book_bank_transaction(conn, receipt, "7000")
    conn.commit()
    a_long_exercise_deposited_on_its_last_year(conn)

    answer_refused(
        conn,
        client.put("/company-info/pnl_year_groups", json={"value": groups}),
        says="would change the years of the exercise deposited under 2024 (2023-2024)",
    )
    value = conn.execute("SELECT value FROM company_info WHERE key = 'pnl_year_groups'")
    assert value.fetchone()[0] == "[[2023, 2024]]"


def a_long_exercise_deposited_elsewhere(conn):
    """The same exercise, its deposit recorded under 2024 with no snapshot here."""
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2023, 2024]]')"
    )
    profitable_2024(conn)
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2024, '2025-06-30', ?)",
        (WHO,),
    )
    conn.commit()


def a_long_exercise_deposited_with_an_unreadable_vat_setting(conn):
    """Closed and deposited here, then a VAT filing start no release can read."""
    a_long_exercise_deposited_on_its_last_year(conn)
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('vat_filing', 'quarter'), "
        "('vat_filing_start', 'Q5 2024')"
    )
    conn.commit()


@pytest.mark.parametrize(
    "deposit",
    [a_long_exercise_deposited_elsewhere, a_long_exercise_deposited_with_an_unreadable_vat_setting],
)
def test_a_deposit_keeps_its_years_where_no_figure_can_be_judged(world, deposit):
    """No snapshot to compare, or no VAT quarter to compute: the membership still holds."""
    conn, client, _ = world
    deposit(conn)

    response = client.put("/company-info/pnl_year_groups", json={"value": "[]"})
    assert response.status_code == 400, response.text
    assert (
        "would change the years of the exercise deposited under 2024 (2023-2024)"
        in (response.json()["detail"])
    )
    conn.commit()  # end this connection's read, to see what the route left
    value = conn.execute("SELECT value FROM company_info WHERE key = 'pnl_year_groups'")
    assert value.fetchone()[0] == "[[2023, 2024]]"


@pytest.mark.parametrize(
    "deposit", [a_long_exercise_deposited_on_its_last_year, a_long_exercise_deposited_elsewhere]
)
def test_a_link_into_a_deposited_long_exercise_s_first_year_is_refused(world, deposit):
    """A vat_date in 2023 is in the deposit: the route answers 409, as for 2024."""
    conn, client, _ = world
    deposit(conn)
    document(conn, "dec", "2023-12-15", "121.00")
    entry_id = entry(conn, "2025-03-01", [("6120", "121.00", "0"), ("550", "0", "121.00")])

    response = client.post(
        f"/journal/entries/{entry_id}/link-document",
        json={"document_id": "dec", "vat_date": "2023-12-15"},
    )
    assert response.status_code == 409, response.text
    assert "BNB-filed year 2023" in response.text
    assert compute_vat_return(conn, 2023, 4).grids["59"] == 0


def test_the_duplicate_scan_leaves_a_deposited_long_exercise_s_first_year(world):
    """2023 has no snapshot and no VAT return of its own: it is locked by the deposit."""
    from komptine.documents import _locked_period_check

    conn, _, _ = world
    a_long_exercise_deposited_elsewhere(conn)
    locked = _locked_period_check(conn)
    assert locked("2023-06-01")
    assert locked("2024-06-01")
    assert not locked("2025-06-01")


# --- the invoice basis: a document is read for its date alone ------------------------------

QUARTER = "would change closed year 2024: grid"


def invoice_basis(conn):
    """Komptine prepares the returns from 2024, and one invoice of November is not paid."""
    conn.execute("INSERT INTO company_info (key, value) VALUES ('vat_regime', 'quarterly')")
    enable_vat_filing(conn, start="2024-Q1", basis="komptine files", username=WHO)
    own = conn.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Alpha NV', 'other')"
    ).lastrowid
    conn.execute("INSERT INTO company_info (key, value) VALUES ('own_entity_id', ?)", (str(own),))
    profitable_2024(conn)
    document(conn, "unpaid", "2024-11-05", "121.00")
    document(conn, "copy", "2024-11-06", "121.00")
    conn.execute("UPDATE documents SET addressee_entity_id = ?", (own,))
    rule = add_rule(conn, entity_id=1, account_code="6120")
    conn.commit()
    return own, rule.id


def test_what_an_unpaid_invoice_is_cannot_change_in_a_closed_quarter(world):
    conn, _, _ = world
    invoice_basis(conn)
    mark_duplicate(conn, "copy", "unpaid", username=WHO, reason="the same scan")
    conn.commit()
    close(conn)

    refused(
        conn,
        lambda: set_not_invoice_or_assimilated(
            conn, "unpaid", value=True, username=WHO, reason="a quote"
        ),
        says="Changing what this document is " + QUARTER,
    )
    refused(
        conn,
        lambda: clear_duplicate_mark(conn, "copy", username=WHO, reason="two invoices"),
        says="Clearing this document's duplicate mark " + QUARTER,
    )


def test_marking_an_unpaid_invoice_as_a_duplicate_is_refused(world):
    conn, _, _ = world
    invoice_basis(conn)
    close(conn)

    refused(
        conn,
        lambda: mark_duplicate(conn, "copy", "unpaid", username=WHO, reason="the same scan"),
        says="Marking this document as a duplicate " + QUARTER,
    )


def test_the_rule_an_unpaid_invoice_is_deducted_by_cannot_change(world):
    conn, _, _ = world
    _, rule = invoice_basis(conn)
    close(conn)

    refused(
        conn,
        lambda: update_rule(conn, rule, "6130"),
        says="Changing this booking rule " + QUARTER,
    )
    refused(conn, lambda: remove_rule(conn, rule), says="Changing this booking rule " + QUARTER)
    # A rule for a supplier with no invoice in the closed year moves nothing.
    goes_through(conn, lambda: add_rule(conn, entity_id=3, account_code="6130"))


def test_a_regularisation_of_a_closed_quarter_is_refused(world):
    conn, _, _ = world
    invoice_basis(conn)
    kept = add_regularisation(
        conn, 2024, 3, grid="62", amount=Decimal("10.00"), basis="a credit note", username=WHO
    )
    conn.commit()
    close(conn)

    refused(
        conn,
        lambda: add_regularisation(
            conn, 2024, 4, grid="61", amount=Decimal("50.00"), basis="forgotten", username=WHO
        ),
        says="Regularising this quarter " + QUARTER,
    )
    refused(
        conn,
        lambda: delete_regularisation(conn, kept.id, reason="a mistake", username=WHO),
        says="Removing this regularisation " + QUARTER,
    )


def test_a_document_recorded_into_a_closed_quarter_is_refused(world):
    conn, client, connect = world
    own, _ = invoice_basis(conn)
    close(conn)

    refused(
        conn,
        lambda: create_internal_document(
            conn,
            document_type="sale_invoice",
            supplier_or_customer="Walk-in",
            document_number="T-1",
            document_date="2024-11-10",
            vat_lines=[
                DocumentVatLine(
                    vat_rate=Decimal("21"),
                    base_amount=Decimal("100"),
                    vat_amount=Decimal("21"),
                    vat_grid_code="03",
                )
            ],
            description="a ticket sold at the door",
            source_tag="ticket",
            addressee_entity_id=own,
        ),
        says="Recording this document " + QUARTER,
    )

    # A scan read late, from the supplier whose rule says how its invoices are deducted.
    scan = "0123456789abcdef0123456789abcdef"
    create_document_file(conn, scan, "scan.pdf", "application/pdf", 100)
    conn.execute(
        "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (1, 'Beta SRL', 'manual')"
    )
    conn.commit()
    parsed = {
        "document_type": "purchase_invoice",
        "supplier_or_customer": "Beta SRL",
        "document_number": "B-77",
        "document_date": "2024-11-12",
        "amount_incl_vat": "121.00",
        "vat_lines": [
            {
                "vat_rate": "0.21",
                "base_amount": "100.00",
                "vat_amount": "21.00",
                "vat_grid_code": "82",
            }
        ],
    }
    with pytest.raises(ParseAndCreateError) as refusal:  # what a batch reports for the file
        create_document_from_parsed(
            connect, scan, parsed, "scan.pdf", use_llm_fallback=False, addressee_entity_id=own
        )
    assert refusal.value.status_code == 400
    assert re.match("Recording this document " + QUARTER, refusal.value.detail)
    conn.commit()
    assert conn.execute("SELECT 1 FROM documents WHERE document_number = 'B-77'").fetchone() is None
    assert integrity_check(conn, 2024)["is_clean"]


def test_a_document_that_states_its_date_was_already_refused_by_that_date(world, tmp_path):
    """Three writers need no hold: their own date rule keeps a closed year's documents."""
    conn, _, _ = world
    invoice_basis(conn)
    document(conn, "twin", "2024-11-05", "121.00")  # as ``unpaid``: same day, same amount
    conn.execute("UPDATE documents SET addressee_entity_id = 4 WHERE id = 'twin'")
    conn.commit()

    def original_of_the_twin():
        return conn.execute("SELECT duplicate_of FROM documents WHERE id = 'twin'").fetchone()[0]

    detect_duplicates(conn)
    assert original_of_the_twin() == "unpaid"  # the year is open: the rule marks it
    clear_duplicate_mark(conn, "twin", username=WHO, reason="two invoices")
    conn.commit()
    close(conn)
    lines = [
        {"vat_rate": "21", "base_amount": "100.00", "vat_amount": "21.00", "vat_grid_code": "82"}
    ]

    # POST /documents and ``doc record`` both ask this before they write.
    with pytest.raises(YearClosedError):
        check_stated_document(
            conn, document_date="2024-11-10", amount_incl_vat="121.00", vat_lines=lines
        )

    from tests.test_documents import SAMPLE_PURCHASE, _register_file_hashes, _write_documents_csv

    row = {**SAMPLE_PURCHASE, "IssueDate": "10/11/2024"}
    _register_file_hashes(conn, [row])
    conn.commit()
    listing = _write_documents_csv([row])
    try:
        with pytest.raises(YearClosedError):
            import_documents_csv(conn, listing)
    finally:
        listing.unlink()
    conn.rollback()
    # And what they record has no addressee yet: the return counts it once the
    # held ``PATCH`` gives it one, whatever its date.
    row = {**row, "IssueDate": "10/02/2025"}
    listing = _write_documents_csv([row])
    try:
        assert import_documents_csv(conn, listing).inserted == 1
    finally:
        listing.unlink()
    conn.commit()
    addressee = conn.execute(
        "SELECT addressee_entity_id FROM documents WHERE id = ?", (row["file_hash"],)
    ).fetchone()[0]
    assert addressee is None

    detect_duplicates(conn)
    conn.commit()
    assert original_of_the_twin() is None
    assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 8
    assert integrity_check(conn, 2024)["is_clean"]


def test_a_counterparty_found_for_an_unpaid_invoice_is_refused(world):
    """Its counterparty's rule says how it is deducted: found later, the quarter would move."""
    conn, _, _ = world
    own, _ = invoice_basis(conn)
    delta = conn.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Delta SRL', 'supplier')"
    ).lastrowid
    conn.execute(
        "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (?, 'Delta SRL', 'manual')",
        (delta,),
    )
    document(conn, "unknown", "2024-11-20", "242.00")
    conn.execute(
        "UPDATE documents SET entity_id = NULL, supplier_or_customer = 'Delta SRL', "
        "addressee_entity_id = ? WHERE id = 'unknown'",
        (own,),
    )
    add_rule(conn, entity_id=delta, account_code="6130")
    conn.commit()
    close(conn)

    refused(
        conn,
        lambda: backfill_entity_links(conn),
        says="Giving these records their counterparty " + QUARTER,
    )
    refused(
        conn,
        lambda: link_documents_to_entities(conn, ["unknown"]),
        says="Giving these documents their counterparty " + QUARTER,
    )
    refused(
        conn,
        lambda: auto_link_document_entity(conn, "unknown"),
        says="Giving this document its counterparty " + QUARTER,
    )
    assert (
        conn.execute("SELECT entity_id FROM documents WHERE id = 'unknown'").fetchone()[0] is None
    )


def test_without_the_invoice_basis_an_unpaid_invoice_is_read_by_no_figure(world):
    """The payment-linked return counts a document once it is paid and booked."""
    conn, _, _ = world
    profitable_2024(conn)
    document(conn, "unpaid", "2024-11-05", "121.00")
    document(conn, "copy", "2024-11-06", "121.00")
    rule = add_rule(conn, entity_id=1, account_code="6120")
    conn.commit()
    close(conn)

    goes_through(
        conn,
        lambda: set_not_invoice_or_assimilated(
            conn, "unpaid", value=True, username=WHO, reason="a quote"
        ),
    )
    goes_through(
        conn, lambda: mark_duplicate(conn, "copy", "unpaid", username=WHO, reason="the same scan")
    )
    goes_through(conn, lambda: update_rule(conn, rule.id, "6130"))


# --- the judge itself ---------------------------------------------------------------------


def test_with_no_locked_year_a_hold_is_the_connection_itself(world):
    from komptine.locked_years import hold

    conn, _, _ = world
    profitable_2024(conn)

    with hold(conn, "Writing") as inner:
        assert inner is conn


def test_a_hold_watches_the_locked_years_from_the_one_it_is_given(world):
    """A year's balances open the next: a write that reaches 2023 reaches closed 2024."""
    from komptine.locked_years import hold

    conn, _, _ = world
    profitable_2024(conn)
    close(conn)

    with hold(conn, "Writing", [2025]) as inner:
        assert inner is conn
    with hold(conn, "Writing", []) as inner:
        assert inner is conn
    with hold(conn, "Writing", lambda: [2024]) as inner:
        assert inner is not conn
    with hold(conn, "Writing", [2023, 2026]) as inner:
        assert inner is not conn


def test_a_hold_leaves_out_the_year_its_caller_answers_for_and_no_later_one(world):
    from komptine.locked_years import hold

    conn, _, _ = world
    profitable_2024(conn)
    close(conn)

    with hold(conn, "Writing", [2024], exempt=[2024]) as inner:
        assert inner is conn
    close(conn, 2025)
    with hold(conn, "Writing", [2024], exempt=lambda: [2024]) as inner:
        assert inner is not conn  # 2025 carries what 2024 holds


def test_a_held_block_that_fails_leaves_nothing_behind(world):
    """The write is undone and no transaction stays open, whoever closes the connection."""
    from komptine.locked_years import hold

    conn, _, _ = world
    profitable_2024(conn)
    close(conn)

    with pytest.raises(RuntimeError), hold(conn, "Writing", [2024]) as inner:
        inner.execute("INSERT INTO company_info (key, value) VALUES ('motto', 'x')")
        raise RuntimeError("the block fails after its write")

    assert not conn.in_transaction
    assert conn.execute("SELECT 1 FROM company_info WHERE key = 'motto'").fetchone() is None


def test_a_held_write_stays_the_callers_to_commit(world):
    """Judged and kept, not committed: releasing the savepoint here could commit it."""
    from komptine.locked_years import hold

    conn, _, connect = world
    profitable_2024(conn)
    close(conn)

    with hold(conn, "Writing", [2024]) as inner:
        inner.execute("INSERT INTO company_info (key, value) VALUES ('motto', 'x')")

    other = connect()
    assert other.execute("SELECT 1 FROM company_info WHERE key = 'motto'").fetchone() is None
    other.close()
    conn.rollback()
    assert conn.execute("SELECT 1 FROM company_info WHERE key = 'motto'").fetchone() is None


def test_a_waiver_kept_for_the_record_does_not_let_its_difference_come_back(world):
    """The integrity check lists it with the figures of its day, and nothing differs now."""
    conn, client, _ = world
    profitable_2024(conn)
    close(conn)
    conn.execute("INSERT INTO company_info (key, value) VALUES ('is_sme', 'true')")
    conn.commit()
    for d in integrity_check(conn, 2024)["diffs"]:
        create_integrity_waiver(
            conn,
            2024,
            d["section"],
            d["account_or_grid"],
            str(d["snapshot_value"]),
            str(d["computed_value"]),
            str(d["delta"]),
            "manual",
            "accepted for now",
            WHO,
        )
    conn.execute("DELETE FROM company_info WHERE key = 'is_sme'")
    conn.commit()
    listed = integrity_check(conn, 2024)
    assert listed["is_clean"] and listed["waived_diffs"]
    assert not any(d["live"] for d in listed["waived_diffs"])

    answer_refused(conn, client.put("/company-info/is_sme", json={"value": "true"}))
    assert conn.execute("SELECT 1 FROM company_info WHERE key = 'is_sme'").fetchone() is None


def test_a_write_that_brings_the_year_back_to_its_snapshot_goes_through(world):
    """A difference that was there before is not this write's: removing it is welcome."""
    conn, client, _ = world
    profitable_2024(conn)
    close(conn)
    conn.execute("INSERT INTO company_info (key, value) VALUES ('is_sme', 'true')")
    conn.commit()
    assert not integrity_check(conn, 2024)["is_clean"]

    # A write that neither adds to the difference nor changes it is not held up by it.
    biztax.save_small_company(conn, 2024, applies=True, basis=BASIS)
    conn.commit()
    # And the write that removes it goes through.
    answer_ok(conn, client.put("/company-info/is_sme", json={"value": "false"}))


def test_a_deposited_year_never_closed_here_is_not_judged(world):
    """No snapshot, nothing to compare: the decision is recorded as before."""
    conn, _, _ = world
    profitable_2024(conn)
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2024, '2025-06-30', ?)",
        (WHO,),
    )
    conn.commit()

    biztax.save_sme_rate(conn, 2024, applies=True, basis=BASIS)
    conn.commit()

    assert conn.execute("SELECT 1 FROM biztax_filing_data WHERE year = 2024").fetchone()


def test_years_read_through_an_entry(world):
    from komptine.locked_years import years_read_through

    conn, _, _ = world
    payment = paid(conn, "late", "2024-12-20", "2025-01-05")
    entry_id = conn.execute(
        "SELECT id FROM journal_entries WHERE bank_transaction_id = ?", (payment,)
    ).fetchone()["id"]
    document(conn, "d1", "2026-02-01", "121.00")
    by_hand = entry(conn, "2025-03-01", [("6120", "121.00", "0"), ("550", "0", "121.00")])
    link(conn, by_hand, "d1", "121.00", "2023-12-31")

    assert years_read_through(conn, bank_tx_ids=[payment]) == {2024, 2025}
    assert years_read_through(conn, entry_ids=[entry_id]) == {2024, 2025}
    assert years_read_through(conn, document_ids=["late"]) == {2024, 2025}
    assert years_read_through(conn, entry_ids=[by_hand]) == {2023, 2025}
    assert years_read_through(conn, document_ids=["d1"]) == {2023, 2025, 2026}
    assert years_read_through(conn) == frozenset()
