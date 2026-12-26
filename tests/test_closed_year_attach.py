"""Attaching supporting documents to a CLOSED year (allow_closed_year).

Pièces justificatives may arrive after a year is closed and BNB-filed; the
override lets them be attached WITHOUT reopening, but only when the document
is VAT-neutral (`vat.document_is_vat_neutral`) so the closed snapshot cannot
move by construction. Same gate for reviving a voided document (`unvoid`).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.documents import unvoid_document
from komptine.exceptions import ValidationError, YearClosedError
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.matching import manual_match
from komptine.vat import compute_vat_return, document_is_vat_neutral
from komptine.year_close import close_year


def _add_doc(conn, doc_id, entity_id, *, number, vat_lines, void=0, amount="100.00"):
    """Insert a purchase document + its VAT lines. vat_lines = [(grid, base, vat)]."""
    total_vat = sum(Decimal(v) for _, _, v in vat_lines) if vat_lines else Decimal("0")
    total_base = sum(Decimal(b) for _, b, _ in vat_lines) if vat_lines else Decimal(amount)
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id, is_void) "
        "VALUES (?, ?, 'purchase_invoice', 'Acme SPRL', ?, '2025-03-01', ?, ?, ?, ?, ?, ?)",
        (
            doc_id,
            f"hash_{doc_id}",
            number,
            str(total_base),
            str(total_vat),
            str(total_base + total_vat),
            f"{doc_id}.pdf",
            entity_id,
            void,
        ),
    )
    for grid, base, vat in vat_lines:
        conn.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES (?, 0, ?, ?, ?)",
            (doc_id, base, vat, grid),
        )


@pytest.fixture()
def closed_db(db_conn):
    """A 2025 bank TX (booked) + docs of each VAT flavour, year 2025 CLOSED."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Acme SPRL', 'supplier')")
    entity_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, bank_ref, "
        "import_batch, account_code, entity_id) "
        "VALUES ('BE123', '2025-03-10', '2025-03-10', '-100.00', 'Acme SPRL', 'REFC1', "
        "'b1', '550', ?)",
        (entity_id,),
    )
    tx_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    create_journal_entry(
        db_conn,
        "2025-03-10",
        "ACH",
        "Bank: Acme SPRL",
        [
            JournalEntryLine("6110", Decimal("100"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("100")),
        ],
        bank_transaction_id=tx_id,
    )

    # VAT-neutral: OTHER grid, vat 0
    _add_doc(
        db_conn, "doc_neutral", entity_id, number="N-1", vat_lines=[("OTHER", "100.00", "0.00")]
    )
    # NOT neutral: real purchase grid (base feeds grid 82 of the computed return)
    _add_doc(db_conn, "doc_grid82", entity_id, number="N-2", vat_lines=[("82", "100.00", "0.00")])
    # NOT neutral: carries actual VAT
    _add_doc(db_conn, "doc_vat", entity_id, number="N-3", vat_lines=[("81", "100.00", "21.00")])
    # Neutral + voided before the close (for unvoid tests)
    _add_doc(
        db_conn,
        "doc_voided_neutral",
        entity_id,
        number="N-4",
        vat_lines=[("OTHER", "100.00", "0.00")],
        void=1,
    )
    _add_doc(
        db_conn,
        "doc_voided_82",
        entity_id,
        number="N-5",
        vat_lines=[("82", "100.00", "0.00")],
        void=1,
    )

    db_conn.commit()
    close_year(db_conn, 2025, closed_by="test")
    return db_conn, tx_id


class TestVatNeutralPredicate:
    def test_flavours(self, closed_db):
        conn, _ = closed_db
        assert document_is_vat_neutral(conn, "doc_neutral") is True
        assert document_is_vat_neutral(conn, "doc_grid82") is False
        assert document_is_vat_neutral(conn, "doc_vat") is False
        assert document_is_vat_neutral(conn, "no_lines_at_all") is True  # nothing expands


class TestClosedYearAttach:
    def test_blocked_by_default(self, closed_db):
        conn, tx_id = closed_db
        with pytest.raises(YearClosedError):
            manual_match(conn, tx_id, "doc_neutral")

    def test_allowed_with_flag_neutral_doc(self, closed_db):
        conn, tx_id = closed_db
        allocated, _ = manual_match(
            conn, tx_id, "doc_neutral", allow_closed_year=True, username="tester"
        )
        assert allocated == Decimal("100.00")
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM allocations WHERE bank_transaction_id = ?", (tx_id,)
        ).fetchone()
        assert row["n"] == 1
        audit = conn.execute(
            "SELECT username, action FROM audit_log WHERE action = 'closed_year_attach'"
        ).fetchone()
        assert audit is not None and audit["username"] == "tester"

    def test_requires_username(self, closed_db):
        conn, tx_id = closed_db
        with pytest.raises(ValidationError, match="username"):
            manual_match(conn, tx_id, "doc_neutral", allow_closed_year=True)

    def test_refuses_real_grid_even_at_zero_vat(self, closed_db):
        conn, tx_id = closed_db
        with pytest.raises(ValidationError, match="VAT-neutral"):
            manual_match(conn, tx_id, "doc_grid82", allow_closed_year=True, username="tester")

    def test_refuses_vat_bearing_document(self, closed_db):
        conn, tx_id = closed_db
        with pytest.raises(ValidationError, match="VAT-neutral"):
            manual_match(conn, tx_id, "doc_vat", allow_closed_year=True, username="tester")


def _split_books(db_conn, *, with_invoice: bool):
    """A 2025 payment of 242.00 booked on two accounts, 100.00 deductible and 142.00
    not (restaurant), matched to an invoice of 121.00 with 21.00 of VAT. Year closed."""
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "6130", "Restaurant", "expense")
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Acme SPRL', 'supplier')")
    entity_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, bank_ref, "
        "import_batch, account_code, entity_id) "
        "VALUES ('BE123', '2025-03-10', '2025-03-10', '-242.00', 'Acme SPRL', 'REFS1', "
        "'b1', '550', ?)",
        (entity_id,),
    )
    tx_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    create_journal_entry(
        db_conn,
        "2025-03-10",
        "ACH",
        "Bank: Acme SPRL",
        [
            JournalEntryLine("6110", Decimal("100"), Decimal("0")),
            JournalEntryLine("6130", Decimal("142"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("242")),
        ],
        bank_transaction_id=tx_id,
    )
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES ('invoice', 'hash_invoice', 'purchase_invoice', 'Acme SPRL', 'F-1', "
        "'2025-03-01', '100.00', '21.00', '121.00', 'invoice.pdf', ?)",
        (entity_id,),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('invoice', '21', '100.00', '21.00', '82')"
    )
    if with_invoice:
        manual_match(db_conn, tx_id, "invoice", username="clerk")
    # Two notices without VAT: one of a line's amount, one of no line's amount.
    _add_doc(
        db_conn, "notice_100", entity_id, number="A-1", vat_lines=[("OTHER", "100.00", "0.00")]
    )
    _add_doc(
        db_conn, "notice_121", entity_id, number="A-2", vat_lines=[("OTHER", "121.00", "0.00")]
    )
    db_conn.commit()
    close_year(db_conn, 2025, closed_by="test", force_warnings=True)
    return db_conn, tx_id


@pytest.fixture()
def split_db(db_conn):
    return _split_books(db_conn, with_invoice=True)


def _deductible(conn):
    return compute_vat_return(conn, 2025, 1).grids["59"]


class TestClosedYearAttachOnSplitEntry:
    """The split of a payment booked on several accounts is read from amounts: a
    document equal to a line takes that line. One without VAT then moves the VAT of
    the document beside it."""

    def test_refuses_a_document_that_takes_a_line_from_the_invoice(self, split_db):
        conn, tx_id = split_db
        before = _deductible(conn)
        assert before == Decimal("8.68")  # 21.00 x 100 / 242

        with pytest.raises(ValidationError) as refused:
            manual_match(conn, tx_id, "notice_100", allow_closed_year=True, username="alice")

        message = str(refused.value)
        assert "booked on several accounts" in message and "closed year 2025" in message
        assert "reopens year 2025 first" in message
        assert _deductible(conn) == before  # it would have been 0.00
        assert conn.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 1
        attached = "SELECT COUNT(*) FROM audit_log WHERE action = 'closed_year_attach'"
        assert conn.execute(attached).fetchone()[0] == 0

    def test_allows_a_document_that_takes_no_line(self, split_db):
        conn, tx_id = split_db
        before = _deductible(conn)

        allocated, _ = manual_match(
            conn, tx_id, "notice_121", allow_closed_year=True, username="alice"
        )

        assert allocated == Decimal("121.00")
        assert _deductible(conn) == before == Decimal("8.68")

    def test_allows_any_document_on_a_split_entry_that_carries_none(self, db_conn):
        # The invoice never matched: nothing beside the notice to move.
        conn, tx_id = _split_books(db_conn, with_invoice=False)

        allocated, _ = manual_match(
            conn, tx_id, "notice_100", allow_closed_year=True, username="alice"
        )

        assert allocated == Decimal("100.00")
        assert _deductible(conn) == Decimal("0")


class TestUnvoidClosedYear:
    def test_blocked_by_default(self, closed_db):
        conn, _ = closed_db
        with pytest.raises(YearClosedError):
            unvoid_document(conn, "doc_voided_neutral", reason="test unvoid", username="tester")

    def test_allowed_with_flag_neutral_doc(self, closed_db):
        conn, _ = closed_db
        assert unvoid_document(
            conn,
            "doc_voided_neutral",
            reason="test unvoid",
            username="tester",
            allow_closed_year=True,
        )
        row = conn.execute(
            "SELECT is_void FROM documents WHERE id = 'doc_voided_neutral'"
        ).fetchone()
        assert row["is_void"] == 0
        audit = conn.execute(
            "SELECT username FROM audit_log WHERE action = 'unvoid' AND entity_id = ?",
            ("doc_voided_neutral",),
        ).fetchone()
        assert audit is not None and audit["username"] == "tester"

    def test_refuses_non_neutral(self, closed_db):
        conn, _ = closed_db
        with pytest.raises(ValidationError, match="VAT-neutral"):
            unvoid_document(
                conn,
                "doc_voided_82",
                reason="test unvoid",
                username="tester",
                allow_closed_year=True,
            )

    def test_not_voided_raises(self, closed_db):
        conn, _ = closed_db
        with pytest.raises(ValidationError, match="not voided"):
            unvoid_document(
                conn, "doc_neutral", reason="test unvoid", username="tester", allow_closed_year=True
            )


class TestOpenYearUnchanged:
    def test_open_year_unvoid_needs_no_flag(self, db_conn):
        db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('E', 'supplier')")
        eid = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        _add_doc(
            db_conn, "doc_open", eid, number="O-1", vat_lines=[("81", "50.00", "10.50")], void=1
        )
        db_conn.commit()
        assert unvoid_document(db_conn, "doc_open", reason="test unvoid", username="tester")
        assert (
            db_conn.execute("SELECT is_void FROM documents WHERE id='doc_open'").fetchone()[
                "is_void"
            ]
            == 0
        )
