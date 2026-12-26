"""Tests for entry_document_links: VAT expansion for non-bank journal entries."""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    delete_journal_entry,
    expand_entry_vat,
    get_journal_entry,
    vat_expansion_adjustments,
)
from komptine.vat import compute_vat_return


def _insert_document(
    conn,
    doc_id,
    supplier,
    doc_type,
    amount_excl,
    vat_amount,
    amount_incl,
    doc_date="2025-03-15",
    vat_lines=None,
):
    """Insert a document with VAT lines."""
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            doc_id,
            f"hash_{doc_id}",
            doc_type,
            supplier,
            f"INV-{doc_id[:8]}",
            doc_date,
            str(amount_excl),
            str(vat_amount),
            str(amount_incl),
            "test.pdf",
        ),
    )
    if vat_lines is None:
        vat_lines = [("0.21", str(amount_excl), str(vat_amount), "82")]
    for rate, base, vat, grid in vat_lines:
        conn.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES (?, ?, ?, ?, ?)",
            (doc_id, rate, base, vat, grid),
        )


def _link_document(conn, entry_id, document_id, allocated_amount, vat_date):
    """Create an entry_document_link."""
    conn.execute(
        "INSERT INTO entry_document_links "
        "(entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, ?, ?, ?)",
        (entry_id, document_id, str(allocated_amount), vat_date),
    )


@pytest.fixture
def edl_db(db_conn):
    """DB with accounts, periods, and a sample OD entry linked to a document."""
    add_account(db_conn, "411", "TVA a recuperer", "asset")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    add_account(db_conn, "451", "TVA a payer", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "700", "Ventes", "income")
    return db_conn


class TestExpandEntryVat:
    """Test expand_entry_vat() with entry_document_links."""

    def test_od_entry_with_linked_document(self, edl_db):
        """OD entry linked to a purchase invoice gets VAT expansion."""
        _insert_document(
            edl_db,
            "doc1",
            "Supplier A",
            "purchase_invoice",
            Decimal("100"),
            Decimal("21"),
            Decimal("121"),
        )

        entry_id = create_journal_entry(
            edl_db,
            "2025-03-15",
            "OD",
            "Intercompany expense",
            [
                JournalEntryLine("6110", Decimal("121"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("121")),
            ],
        )
        _link_document(edl_db, entry_id, "doc1", Decimal("121"), "2025-03-15")

        entry = get_journal_entry(edl_db, entry_id)
        expanded = expand_entry_vat(edl_db, entry)

        assert len(expanded.lines) == 3
        # 440 line preserved (class 4 = balance sheet)
        c440 = [ln for ln in expanded.lines if ln.account_code == "440"]
        assert len(c440) == 1
        assert c440[0].credit == Decimal("121")

        # 6110 line reduced to base amount
        d6110 = [ln for ln in expanded.lines if ln.account_code == "6110"]
        assert len(d6110) == 1
        assert d6110[0].debit == Decimal("100")

        # 411 VAT line added
        d411 = [ln for ln in expanded.lines if ln.account_code == "411"]
        assert len(d411) == 1
        assert d411[0].debit == Decimal("21")

    def test_no_link_returns_unchanged(self, edl_db):
        """OD entry without entry_document_links returns unchanged."""
        entry_id = create_journal_entry(
            edl_db,
            "2025-03-15",
            "OD",
            "Manual entry",
            [
                JournalEntryLine("6110", Decimal("100"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("100")),
            ],
        )
        entry = get_journal_entry(edl_db, entry_id)
        expanded = expand_entry_vat(edl_db, entry)
        assert len(expanded.lines) == 2
        assert expanded.lines[0].debit == Decimal("100")

    def test_zero_vat_returns_unchanged(self, edl_db):
        """Document with all-zero VAT amounts returns entry unchanged."""
        _insert_document(
            edl_db,
            "doc_zero",
            "Supplier B",
            "purchase_invoice",
            Decimal("100"),
            Decimal("0"),
            Decimal("100"),
            vat_lines=[("0", "100", "0", "82")],
        )

        entry_id = create_journal_entry(
            edl_db,
            "2025-03-15",
            "OD",
            "Zero VAT",
            [
                JournalEntryLine("6110", Decimal("100"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("100")),
            ],
        )
        _link_document(edl_db, entry_id, "doc_zero", Decimal("100"), "2025-03-15")

        entry = get_journal_entry(edl_db, entry_id)
        expanded = expand_entry_vat(edl_db, entry)
        assert len(expanded.lines) == 2

    def test_partial_allocation(self, edl_db):
        """Partial allocation scales VAT proportionally."""
        _insert_document(
            edl_db,
            "doc_part",
            "Supplier C",
            "purchase_invoice",
            Decimal("200"),
            Decimal("42"),
            Decimal("242"),
        )

        entry_id = create_journal_entry(
            edl_db,
            "2025-03-15",
            "OD",
            "Partial",
            [
                JournalEntryLine("6110", Decimal("121"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("121")),
            ],
        )
        _link_document(edl_db, entry_id, "doc_part", Decimal("121"), "2025-03-15")

        entry = get_journal_entry(edl_db, entry_id)
        expanded = expand_entry_vat(edl_db, entry)

        d411 = [ln for ln in expanded.lines if ln.account_code == "411"]
        assert len(d411) == 1
        # 42 * (121/242) = 21
        assert d411[0].debit == Decimal("21")


class TestVatExpansionAdjustments:
    """Test vat_expansion_adjustments() with EDL entries."""

    def test_edl_adjustments_included(self, edl_db):
        """EDL-linked entries contribute to VAT expansion adjustments."""
        _insert_document(
            edl_db,
            "doc_adj",
            "Supplier D",
            "purchase_invoice",
            Decimal("100"),
            Decimal("21"),
            Decimal("121"),
        )

        entry_id = create_journal_entry(
            edl_db,
            "2025-03-15",
            "OD",
            "EDL adjustment test",
            [
                JournalEntryLine("6110", Decimal("121"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("121")),
            ],
        )
        _link_document(edl_db, entry_id, "doc_adj", Decimal("121"), "2025-03-15")

        adj, d411, c411, pnl_d411, pnl_c411 = vat_expansion_adjustments(
            edl_db, from_date="2025-01-01", to_date="2025-12-31"
        )
        assert d411 == Decimal("21")
        assert "6110" in adj
        assert pnl_d411 == Decimal("21")


class TestComputeVatReturn:
    """Test compute_vat_return() with EDL entries."""

    def test_edl_in_vat_return(self, edl_db):
        """EDL-linked documents appear in the VAT return for the vat_date period."""
        _insert_document(
            edl_db,
            "doc_vat",
            "Supplier E",
            "purchase_invoice",
            Decimal("100"),
            Decimal("21"),
            Decimal("121"),
            doc_date="2025-01-15",
        )

        entry_id = create_journal_entry(
            edl_db,
            "2025-01-15",
            "OD",
            "Intercompany Q1",
            [
                JournalEntryLine("6110", Decimal("121"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("121")),
            ],
        )
        # vat_date in Q1 2025
        _link_document(edl_db, entry_id, "doc_vat", Decimal("121"), "2025-01-15")

        vr = compute_vat_return(edl_db, 2025, 1, "quarter")
        assert vr.grids["82"] == Decimal("100")
        assert vr.grids["59"] == Decimal("21")

    def test_vat_date_controls_period(self, edl_db):
        """VAT falls in the period of vat_date, not entry_date."""
        _insert_document(
            edl_db,
            "doc_facr",
            "Supplier F",
            "purchase_invoice",
            Decimal("200"),
            Decimal("42"),
            Decimal("242"),
            doc_date="2025-04-10",
        )

        # Entry is dated Q1, but vat_date is Q2
        entry_id = create_journal_entry(
            edl_db,
            "2025-03-01",
            "OD",
            "Facture a recevoir",
            [
                JournalEntryLine("6110", Decimal("242"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("242")),
            ],
        )
        _link_document(edl_db, entry_id, "doc_facr", Decimal("242"), "2025-04-10")

        # Q1: no VAT
        vr_q1 = compute_vat_return(edl_db, 2025, 1, "quarter")
        assert vr_q1.grids["82"] == Decimal("0")
        assert vr_q1.grids["59"] == Decimal("0")

        # Q2: VAT appears
        vr_q2 = compute_vat_return(edl_db, 2025, 2, "quarter")
        assert vr_q2.grids["82"] == Decimal("200")
        assert vr_q2.grids["59"] == Decimal("42")

    def test_standalone_411_guard(self, edl_db):
        """Standalone 411 lines on EDL-linked entries are not double-counted."""
        _insert_document(
            edl_db,
            "doc_guard",
            "Supplier G",
            "purchase_invoice",
            Decimal("100"),
            Decimal("21"),
            Decimal("121"),
        )

        # OD entry with a stored 411 line (manual VAT) AND an EDL link
        entry_id = create_journal_entry(
            edl_db,
            "2025-01-15",
            "OD",
            "Manual VAT + EDL",
            [
                JournalEntryLine("6110", Decimal("100"), Decimal("0")),
                JournalEntryLine("411", Decimal("21"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("121")),
            ],
        )
        _link_document(edl_db, entry_id, "doc_guard", Decimal("121"), "2025-01-15")

        vr = compute_vat_return(edl_db, 2025, 1, "quarter")
        # The standalone 411 query should NOT pick up this entry's 411 line
        # because the entry has an entry_document_link.
        # Only the EDL branch should contribute 21 to grid 59.
        assert vr.grids["59"] == Decimal("21")


class TestCeilingCheck:
    """Test cross-table ceiling check (allocations + entry_document_links)."""

    def test_remaining_doc_includes_edl(self, edl_db):
        """_remaining_doc_amount accounts for both allocations and EDL."""
        from komptine.matching import _remaining_doc_amount

        _insert_document(
            edl_db,
            "doc_ceil",
            "Supplier H",
            "purchase_invoice",
            Decimal("200"),
            Decimal("42"),
            Decimal("242"),
        )

        entry_id = create_journal_entry(
            edl_db,
            "2025-03-15",
            "OD",
            "Ceiling test",
            [
                JournalEntryLine("6110", Decimal("121"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("121")),
            ],
        )
        _link_document(edl_db, entry_id, "doc_ceil", Decimal("121"), "2025-03-15")

        remaining = _remaining_doc_amount(edl_db, "doc_ceil", Decimal("242"))
        assert remaining == Decimal("121")


class TestCascade:
    """Test cascade deletion of entry_document_links."""

    def test_delete_entry_cascades_edl(self, edl_db):
        """Deleting a journal entry removes its entry_document_links."""
        _insert_document(
            edl_db,
            "doc_cas",
            "Supplier I",
            "purchase_invoice",
            Decimal("100"),
            Decimal("21"),
            Decimal("121"),
        )

        entry_id = create_journal_entry(
            edl_db,
            "2025-03-15",
            "OD",
            "Cascade test",
            [
                JournalEntryLine("6110", Decimal("121"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("121")),
            ],
        )
        _link_document(edl_db, entry_id, "doc_cas", Decimal("121"), "2025-03-15")

        # Verify link exists
        row = edl_db.execute(
            "SELECT COUNT(*) as cnt FROM entry_document_links WHERE entry_id = ?",
            (entry_id,),
        ).fetchone()
        assert row["cnt"] == 1

        delete_journal_entry(edl_db, entry_id, "test cascade")

        # Link should be gone
        row = edl_db.execute(
            "SELECT COUNT(*) as cnt FROM entry_document_links WHERE entry_id = ?",
            (entry_id,),
        ).fetchone()
        assert row["cnt"] == 0

    def test_void_document_cascades_edl(self, edl_db):
        """Voiding a document removes its entry_document_links."""
        from komptine.documents import void_document

        _insert_document(
            edl_db,
            "doc_void",
            "Supplier J",
            "purchase_invoice",
            Decimal("100"),
            Decimal("21"),
            Decimal("121"),
        )

        entry_id = create_journal_entry(
            edl_db,
            "2025-03-15",
            "OD",
            "Void test",
            [
                JournalEntryLine("6110", Decimal("121"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("121")),
            ],
        )
        _link_document(edl_db, entry_id, "doc_void", Decimal("121"), "2025-03-15")

        void_document(edl_db, "doc_void", reason="test void", username="test-user")

        row = edl_db.execute(
            "SELECT COUNT(*) as cnt FROM entry_document_links WHERE document_id = ?",
            ("doc_void",),
        ).fetchone()
        assert row["cnt"] == 0

    def test_void_document_waits_for_the_entry_that_books_it_unpaid(self, edl_db):
        """An entry that holds the invoice on its trade account is deleted first: the
        void would otherwise leave a payable, and its cost, without their invoice."""
        from komptine.documents import void_document
        from komptine.exceptions import ValidationError

        _insert_document(
            edl_db,
            "doc_open",
            "Supplier J",
            "purchase_invoice",
            Decimal("100"),
            Decimal("21"),
            Decimal("121"),
        )
        entry_id = create_journal_entry(
            edl_db,
            "2025-03-15",
            "OD",
            "Invoice to pay",
            [
                JournalEntryLine("6110", Decimal("121"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("121")),
            ],
        )
        _link_document(edl_db, entry_id, "doc_open", Decimal("121"), "2025-03-15")

        with pytest.raises(ValidationError, match=f"closing entry {entry_id}"):
            void_document(edl_db, "doc_open", reason="test void", username="test-user")

        delete_journal_entry(edl_db, entry_id, "invoice cancelled")
        assert void_document(edl_db, "doc_open", reason="test void", username="test-user")


class TestMatchReport:
    """Test match_report includes EDL-linked documents."""

    def test_edl_docs_counted_as_matched(self, edl_db):
        """Documents linked via EDL are counted as matched in match_report."""
        from komptine.matching import match_report

        _insert_document(
            edl_db,
            "doc_mr",
            "Supplier K",
            "purchase_invoice",
            Decimal("100"),
            Decimal("21"),
            Decimal("121"),
        )

        entry_id = create_journal_entry(
            edl_db,
            "2025-03-15",
            "OD",
            "Match report test",
            [
                JournalEntryLine("6110", Decimal("121"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("121")),
            ],
        )
        _link_document(edl_db, entry_id, "doc_mr", Decimal("121"), "2025-03-15")

        stats = match_report(edl_db)
        assert stats.doc_matched == 1
        assert stats.doc_unmatched == 0


class TestListDocuments:
    """Test list_documents excludes EDL-linked docs from unmatched filter."""

    def test_edl_excluded_from_unmatched(self, edl_db):
        """Documents linked via EDL are excluded from unmatched_only filter."""
        from komptine.documents import list_documents

        _insert_document(
            edl_db,
            "doc_list",
            "Supplier L",
            "purchase_invoice",
            Decimal("100"),
            Decimal("21"),
            Decimal("121"),
        )

        entry_id = create_journal_entry(
            edl_db,
            "2025-03-15",
            "OD",
            "List test",
            [
                JournalEntryLine("6110", Decimal("121"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("121")),
            ],
        )
        _link_document(edl_db, entry_id, "doc_list", Decimal("121"), "2025-03-15")

        unmatched = list_documents(edl_db, unmatched_only=True)
        assert all(d.id != "doc_list" for d in unmatched)

        all_docs = list_documents(edl_db)
        assert any(d.id == "doc_list" for d in all_docs)
