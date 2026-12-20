"""A bank line without a counterparty name (a bank's own fee) never blocks a year's auto-book:
entity linking reads its communication, auto-book lists it while it has no party, and
`komptine bank set-entity` gives it one. The N/A flag is set to a stated value, never flipped.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.entities import add_alias, backfill_entity_links, create_entity, ensure_own_entity
from komptine.exceptions import ValidationError, YearClosedError
from komptine.matching import add_rule, auto_book_bank_to_account
from tests.synthetic import fake_iban
from tests.test_agent_cli import _run, cli_conn  # noqa: F401  (the CLI fixture)

BANK = fake_iban(1)


def _line(conn, ref, *, name=None, comm=None, entity=None, amount="-4.50", day="2025-01-31",
          iban=None, batch="b1"):  # fmt: skip
    return conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, counterparty_account, free_comm, bank_ref, import_batch, "
        "account_code, entity_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '550', ?)",
        (BANK, day, day, amount, name, iban, comm, ref, batch, entity),
    ).lastrowid


def _entity_of(conn, tx_id):
    return conn.execute(
        "SELECT entity_id FROM bank_transactions WHERE id = ?", (tx_id,)
    ).fetchone()["entity_id"]


@pytest.fixture
def books(db_conn):
    for code, label, kind in (
        ("550", "Banque", "asset"),
        ("580", "Virements internes", "asset"),
        ("6190", "Téléphone", "expense"),
        ("6570", "Frais bancaires", "expense"),
    ):
        add_account(db_conn, code, label, kind)
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, 'EUR', '550')",
        (BANK,),
    )
    db_conn.commit()
    return db_conn


# --- auto-book ------------------------------------------------------------------------------


def test_a_fee_line_without_a_party_is_listed_not_a_refusal(books):
    telecom = create_entity(books, "Alpha Telecom")
    add_rule(books, telecom.id, "6190")
    paid = _line(books, "R1", name="Alpha Telecom", entity=telecom.id, amount="-60.50")
    fee = _line(books, "R2", comm="Frais de tenue de compte janvier")
    books.commit()

    result = auto_book_bank_to_account(books, year=2025)

    assert [b.bank_tx_id for b in result.booked] == [paid]
    (skipped,) = result.no_party
    assert skipped.bank_tx_id == fee
    assert skipped.amount == Decimal("-4.50")
    assert skipped.communication == "Frais de tenue de compte janvier"
    assert result.no_text == 0
    booked = books.execute(
        "SELECT bank_transaction_id FROM journal_entries ORDER BY bank_transaction_id"
    ).fetchall()
    assert [r["bank_transaction_id"] for r in booked] == [paid]


def test_a_line_without_any_text_is_listed_and_counted(books):
    blank = _line(books, "R1")
    books.commit()
    result = auto_book_bank_to_account(books, dry_run=True)
    assert [line.bank_tx_id for line in result.no_party] == [blank]
    assert result.no_text == 1


def test_a_named_line_no_entity_carries_still_refuses_the_run(books):
    _line(books, "R1", name="Gamma BV", amount="-80.00")
    books.commit()
    with pytest.raises(ValidationError, match="unmapped counterparties") as excinfo:
        auto_book_bank_to_account(books, dry_run=True)
    assert "komptine bank set-entity" in str(excinfo.value)


def test_rule_text_books_a_line_only_once_it_has_a_party(books):
    """A rule entity's alias in the communication books a line whose party has no rule of
    its own (the text fallback), never a line without a party."""
    bank = create_entity(books, "Banque Exemple")
    add_alias(books, bank.id, "Frais de tenue", "manual")
    add_rule(books, bank.id, "6570")
    other = create_entity(books, "Alpha NV")
    orphan = _line(books, "R1", comm="Frais de tenue de compte")
    mapped = _line(books, "R2", comm="Frais de tenue de compte", entity=other.id)
    books.commit()

    result = auto_book_bank_to_account(books, dry_run=True)

    assert [(b.bank_tx_id, b.match_source) for b in result.booked] == [(mapped, "text_rule")]
    assert [line.bank_tx_id for line in result.no_party] == [orphan]


# --- linking by communication ---------------------------------------------------------------


def test_backfill_links_a_fee_line_by_the_alias_its_communication_holds(books):
    bank = create_entity(books, "Banque Exemple")
    add_alias(books, bank.id, "Frais de tenue", "manual")
    add_rule(books, bank.id, "6570")
    fee = _line(books, "R1", comm="FRAIS DE TENUE DE COMPTE 01/2025")
    books.commit()

    assert backfill_entity_links(books) == 1
    assert _entity_of(books, fee) == bank.id
    result = auto_book_bank_to_account(books, year=2025)
    assert [(b.bank_tx_id, b.account_code) for b in result.booked] == [(fee, "6570")]


@pytest.mark.parametrize(
    ("comm", "linked"),
    [
        ("Domiciliation Alpha Énergie 2025-01", True),  # case and accents fold
        ("DOMICILIATION ALPHA ÉNERGIE", True),
        ("Alpha Énergiekosten", False),  # inside a longer word
        ("Beta Énergie", False),
    ],
)
def test_the_alias_must_stand_as_a_whole_word(books, comm, linked):
    supplier = create_entity(books, "Alpha Énergie SA")
    add_alias(books, supplier.id, "alpha énergie", "manual")
    tx = _line(books, "R1", comm=comm)
    books.commit()
    backfill_entity_links(books)
    assert (_entity_of(books, tx) == supplier.id) is linked


def test_two_parties_in_one_communication_leave_the_line_unlinked(books):
    alpha = create_entity(books, "Alpha NV")
    add_alias(books, alpha.id, "Alpha", "manual")
    beta = create_entity(books, "Beta BV")
    add_alias(books, beta.id, "Beta", "manual")
    tx = _line(books, "R1", comm="Remboursement Alpha pour Beta")
    books.commit()
    assert backfill_entity_links(books) == 0
    assert _entity_of(books, tx) is None


def test_the_company_s_own_name_in_a_communication_links_nothing(books):
    own = ensure_own_entity(books, "Delta SRL")
    add_alias(books, own, "Delta SRL", "manual")
    tx = _line(books, "R1", comm="Frais de gestion Delta SRL")
    books.commit()
    backfill_entity_links(books)
    assert _entity_of(books, tx) is None  # never an internal transfer by a communication


def test_a_named_line_is_never_linked_by_its_communication(books):
    alpha = create_entity(books, "Alpha NV")
    add_alias(books, alpha.id, "Alpha", "manual")
    tx = _line(books, "R1", name="Gamma BV", comm="Facture Alpha 12")
    books.commit()
    backfill_entity_links(books)
    assert _entity_of(books, tx) is None


def test_the_import_links_its_own_batch_by_communication(books):
    from komptine.entities import link_bank_transactions_to_entities

    bank = create_entity(books, "Banque Exemple")
    add_alias(books, bank.id, "Frais de tenue", "manual")
    this_batch = _line(books, "R1", comm="Frais de tenue de compte", batch="new")
    other_batch = _line(books, "R2", comm="Frais de tenue de compte", batch="old")
    books.commit()
    assert link_bank_transactions_to_entities(books, "new") == 1
    assert _entity_of(books, this_batch) == bank.id
    assert _entity_of(books, other_batch) is None


# --- giving a line its party --------------------------------------------------------------


def test_update_bank_transaction_sets_the_party_and_learns_its_iban(books):
    from komptine.bank import update_bank_transaction

    bank = create_entity(books, "Banque Exemple")
    iban = fake_iban(7)
    tx = _line(books, "R1", comm="Frais", iban=iban)
    books.commit()

    line = update_bank_transaction(books, tx, {"entity_id": bank.id}, username="agent")
    books.commit()

    assert line.entity_id == bank.id
    learnt = books.execute("SELECT iban FROM entity_ibans WHERE entity_id = ?", (bank.id,))
    assert [r["iban"] for r in learnt] == [iban]
    (row,) = books.execute(
        "SELECT username, changes FROM audit_log WHERE entity_type = 'bank_transaction'"
    ).fetchall()
    assert row["username"] == "agent"
    assert json.loads(row["changes"]) == {"entity_id": {"old": None, "new": bank.id}}


@pytest.mark.parametrize(
    ("updates", "username", "message"),
    [
        ({"entity_id": 999}, "agent", "Entity 999 not found"),
        ({}, "agent", "No fields to update"),
        ({"amount": "1.00"}, "agent", "cannot be updated"),
        ({"entity_id": None}, " ", "username"),
    ],
)
def test_update_bank_transaction_refuses(books, updates, username, message):
    from komptine.bank import update_bank_transaction

    tx = _line(books, "R1", comm="Frais")
    books.commit()
    with pytest.raises(ValidationError, match=message):
        update_bank_transaction(books, tx, updates, username=username)


def test_update_bank_transaction_refuses_a_closed_year(books):
    from komptine.bank import update_bank_transaction

    bank = create_entity(books, "Banque Exemple")
    tx = _line(books, "R1", comm="Frais", day="2024-12-31")
    books.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json) VALUES (2024, 'now', '{}', '{}', '[]', '[]')"
    )
    books.commit()
    with pytest.raises(YearClosedError):
        update_bank_transaction(books, tx, {"entity_id": bank.id}, username="agent")


# --- the CLI ------------------------------------------------------------------------------


@pytest.fixture
def cli_books(cli_conn):  # noqa: F811
    conn = cli_conn()
    try:
        add_account(conn, "550", "Banque", "asset")
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, 'EUR', '550')",
            (BANK,),
        )
        bank = create_entity(conn, "Banque Exemple")
        fee = _line(conn, "R1", comm="Frais de tenue de compte")
        conn.commit()
    finally:
        conn.close()
    return cli_conn, bank.id, fee


def test_bank_set_entity(cli_books):
    cli_conn_, bank_id, fee = cli_books
    out = _run("bank", "set-entity", str(fee), str(bank_id), "--username", "agent").output
    assert f"TX #{fee}" in out and f"party #{bank_id} Banque Exemple" in out
    assert f"#{bank_id} Banque Exemple" in _run("bank", "show", str(fee)).output
    nobody = _run("bank", "set-entity", str(fee), "999", "--username", "agent", ok=False)
    assert nobody.exit_code != 0 and "Entity 999 not found" in nobody.output
    assert "Traceback" not in nobody.output
    unknown = _run("bank", "set-entity", "999", str(bank_id), "--username", "agent", ok=False)
    assert unknown.exit_code != 0 and "Bank transaction 999 not found" in unknown.output


def test_bank_set_doc_not_required_sets_and_clears_with_its_reason(cli_books):
    cli_conn_, _bank_id, fee = cli_books
    args = ("bank", "set-doc-not-required", str(fee), "--username", "agent")
    first = _run(*args, "--reason", "bank fee: the statement is the piece").output
    assert "needs no document: bank fee: the statement is the piece" in first
    again = _run(*args, "--reason", "same again").output
    assert "already needs no document — no change" in again
    cleared = _run(*args, "--clear", "--reason", "the bank sent an invoice").output
    assert "needs its document again" in cleared
    blank = _run(*args, "--reason", "  ", ok=False)
    assert blank.exit_code != 0 and "reason" in blank.output
    conn = cli_conn_()
    try:
        flag = conn.execute(
            "SELECT doc_not_required FROM bank_transactions WHERE id = ?", (fee,)
        ).fetchone()[0]
        audits = conn.execute(
            "SELECT username, changes FROM audit_log WHERE entity_type = 'bank_transaction'"
        ).fetchall()
    finally:
        conn.close()
    assert flag == 0
    reasons = [json.loads(a["changes"])["reason"]["new"] for a in audits]
    assert reasons == ["bank fee: the statement is the piece", "the bank sent an invoice"]
    assert {a["username"] for a in audits} == {"agent"}


def test_auto_book_lists_the_lines_without_a_party(cli_books):
    _cli_conn, _bank_id, fee = cli_books
    out = _run("journal", "auto-book-bank-to-account", "--dry-run", "--year", "2025").output
    assert f"NO PARTY TX #{fee}" in out and "Frais de tenue de compte" in out
    assert "no party=1" in out and "komptine bank set-entity" in out
