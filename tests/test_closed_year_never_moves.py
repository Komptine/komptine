"""A closed or BNB-filed year reads as its snapshot after any write (``locked_years``).

Each test builds real books, really closes 2024, then tries one write that carries no
date in 2024 and yet reaches its figures: through the entry of a later payment, through
the shares of an entry booked on several accounts, through a setting or a tax decision
the provision is computed from. The judge is the integrity check of the year: the write
is refused and the year still reads as its snapshot, or the write moves nothing and goes
through.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from komptine import biztax, fixed_assets, vehicles
from komptine.accounts import add_account
from komptine.api import create_app
from komptine.bank import update_bank_transaction
from komptine.db import init_db
from komptine.documents import void_document
from komptine.entities import delete_entity, merge_entities
from komptine.exceptions import KomptineError
from komptine.implied_vat import set_implied_vat
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    delete_journal_entry,
    update_journal_entry,
)
from komptine.matching import book_bank_transaction, delete_allocation, manual_match
from komptine.year_close import close_year, integrity_check, mark_bnb_filed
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


# --- the judge itself ---------------------------------------------------------------------


def test_with_no_locked_year_a_hold_is_the_connection_itself(world):
    from komptine.locked_years import hold

    conn, _, _ = world
    profitable_2024(conn)

    with hold(conn, "Writing") as inner:
        assert inner is conn


def test_a_hold_watches_only_the_years_it_is_given(world):
    from komptine.locked_years import hold

    conn, _, _ = world
    profitable_2024(conn)
    close(conn)

    with hold(conn, "Writing", [2025]) as inner:
        assert inner is conn
    with hold(conn, "Writing", lambda: [2024]) as inner:
        assert inner is not conn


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
