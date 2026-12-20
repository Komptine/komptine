"""Tests for the register-linked VAT write-off overlay.

Timebar state D (input VAT never claimed, window closed) is booked as a
definitive charge in the expiry year, split by the accessory principle: the
deductible slice on 6403, the DNA slice (capped natures + unresolved-nature
documents, by prudence) on 6404, credit netting the derived 411.
"""

from __future__ import annotations

import datetime
import json
from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.vat import (
    VAT_WRITE_OFF_DEDUCTIBLE_ACCOUNT,
    VAT_WRITE_OFF_DNA_ACCOUNT,
    VAT_WRITE_OFF_RECEIVABLE_ACCOUNT,
    delete_vat_write_off,
    load_vat_write_off,
    lost_vat_breakdown,
    post_vat_write_off,
)

ZERO = Decimal("0")
TODAY = datetime.date(2026, 7, 27)
# Chargeability 2021 → deadline 2024-12-31 → expiry year 2024, closed at TODAY.
EXPIRY = 2024


def _accounts(conn):
    add_account(conn, "100", "Capital", "equity")
    add_account(conn, "5500", "Banque", "asset")
    add_account(conn, "613", "Frais divers", "expense")
    add_account(conn, "6145", "Location voitures", "expense")
    add_account(conn, "700", "Ventes", "income")
    add_account(conn, VAT_WRITE_OFF_DEDUCTIBLE_ACCOUNT, "TVA irrécupérable", "expense")
    add_account(conn, VAT_WRITE_OFF_DNA_ACCOUNT, "TVA irrécupérable DNA", "expense")
    add_account(conn, VAT_WRITE_OFF_RECEIVABLE_ACCOUNT, "TVA à récupérer", "asset")


def _doc(conn, doc_id, *, vat, date="2021-05-10", period="2021-Q2"):
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file) "
        "VALUES (?, ?, 'purchase_invoice', 'Acme', ?, ?, '1000.00', ?, '1210.00', 'f.pdf')",
        (doc_id, "ch-" + doc_id, "N-" + doc_id, date, str(vat)),
    )
    # The deduction fact lives in the accountants' journal archive, not on the
    # document: the time-bar derives the state from here.
    conn.execute(
        "INSERT INTO accountant_journal_bookings (source, year, quarter, period, booking_no, "
        "document_number, deducted_vat, matched_document_id, match_method) "
        "VALUES ('accountant_journal', ?, 1, ?, ?, ?, ?, ?, 'document_number')",
        (int(period[:4]), period, "bk-" + doc_id, "N-" + doc_id, str(vat), doc_id),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES (?, '0.21', '1000.00', ?, '82')",
        (doc_id, str(vat)),
    )


_NEXT_TX = iter(range(900, 999))


def _book(conn, doc_id, splits):
    """Allocate ``doc_id`` to a bank tx booked over ``splits`` = [(account, amount)]."""
    tx_id = next(_NEXT_TX)
    total = sum(Decimal(a) for _, a in splits)
    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
        "currency, import_batch) VALUES (?, 'BE1', '2021-05-12', '2021-05-12', ?, 'EUR', 't')",
        (tx_id, str(-total)),
    )
    lines = [JournalEntryLine(acct, Decimal(amount), ZERO) for acct, amount in splits]
    lines.append(JournalEntryLine("5500", ZERO, total))
    create_journal_entry(
        conn, "2021-05-12", "FIN", "Bank booking", lines, bank_transaction_id=tx_id
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, ?)",
        (tx_id, doc_id, str(total)),
    )


def _pool_setup(conn):
    """Three lost documents: fully deductible, 50%-capped, and natureless."""
    _accounts(conn)
    _doc(conn, "docfull", vat="100.00")
    _book(conn, "docfull", [("613", "1210.00")])
    _doc(conn, "doccar", vat="60.00")
    _book(conn, "doccar", [("6145", "1210.00")])
    _doc(conn, "docnone", vat="40.00")  # never allocated → nature unknown
    conn.commit()


def test_breakdown_splits_by_underlying_account(db_conn):
    _pool_setup(db_conn)
    pools = lost_vat_breakdown(db_conn, today=TODAY)
    pool = pools[EXPIRY]
    assert pool.deadline == "2024-12-31"
    by_id = {d.document_id: d for d in pool.documents}

    assert by_id["docfull"].rate == Decimal("1.0000")
    assert by_id["docfull"].deductible == Decimal("100.00")
    assert by_id["docfull"].dna == ZERO
    assert by_id["docfull"].accounts == ("613",)

    assert by_id["doccar"].rate == Decimal("0.5000")  # 6145 — art. 66 floor
    assert by_id["doccar"].deductible == Decimal("30.00")
    assert by_id["doccar"].dna == Decimal("30.00")

    # No booked nature → conservative full DNA, flagged unresolved.
    assert by_id["docnone"].resolved is False
    assert by_id["docnone"].deductible == ZERO
    assert by_id["docnone"].dna == Decimal("40.00")

    assert pool.total == Decimal("200.00")
    assert pool.deductible_total == Decimal("130.00")
    assert pool.dna_total == Decimal("70.00")
    assert pool.unresolved_total == Decimal("40.00")


def test_breakdown_blends_a_multi_account_booking(db_conn):
    """A document paid by an entry split over two natures blends their rates."""
    _accounts(db_conn)
    _doc(db_conn, "docmix", vat="100.00")
    _book(db_conn, "docmix", [("613", "726.00"), ("6145", "484.00")])  # 60/40 split
    db_conn.commit()
    doc = lost_vat_breakdown(db_conn, today=TODAY)[EXPIRY].documents[0]
    # blended = 0.6×1 + 0.4×0.5 = 0.8
    assert doc.rate == Decimal("0.8000")
    assert doc.deductible == Decimal("80.00")
    assert doc.dna == Decimal("20.00")
    assert set(doc.accounts) == {"613", "6145"}


def test_post_books_the_split_entry_and_freezes_the_breakdown(db_conn):
    _pool_setup(db_conn)
    wo = post_vat_write_off(
        db_conn, EXPIRY, username="tester", basis="délai art. 4 AR n°3 expiré", today=TODAY
    )

    assert wo.amount == Decimal("200.00")
    assert wo.deductible_amount == Decimal("130.00")
    assert wo.dna_amount == Decimal("70.00")
    assert wo.document_count == 3
    assert {b["document_id"] for b in wo.breakdown} == {"docfull", "doccar", "docnone"}
    assert next(b for b in wo.breakdown if b["document_id"] == "docnone")["resolved"] is False

    entry = db_conn.execute(
        "SELECT entry_date, journal_code, description FROM journal_entries WHERE id = ?",
        (wo.entry_id,),
    ).fetchone()
    assert entry["entry_date"] == "2024-12-31"  # the day the window closed
    assert entry["journal_code"] == "OD"
    assert "exigibilité 2021" in entry["description"]
    lines = db_conn.execute(
        "SELECT account_code, debit, credit FROM journal_entry_lines "
        "WHERE entry_id = ? ORDER BY account_code",
        (wo.entry_id,),
    ).fetchall()
    assert [(r["account_code"], r["debit"], r["credit"]) for r in lines] == [
        ("411", "0", "200.00"),
        ("6403", "130.00", "0"),
        ("6404", "70.00", "0"),
    ]

    audit = db_conn.execute(
        "SELECT username, action, changes FROM audit_log WHERE entity_type = 'vat_write_off'"
    ).fetchone()
    assert (audit["username"], audit["action"]) == ("tester", "create")
    assert json.loads(audit["changes"])["dna"] == "70.00"


def test_post_refuses_an_open_window(db_conn):
    """2023-chargeability VAT expires 2026-12-31 — still open at TODAY."""
    _accounts(db_conn)
    _doc(db_conn, "docopen", vat="50.00", date="2023-05-10", period="2023-Q2")
    _book(db_conn, "docopen", [("613", "605.00")])
    db_conn.commit()
    with pytest.raises(ValueError, match="still open"):
        post_vat_write_off(db_conn, 2026, username="tester", basis="b", today=TODAY)
    assert load_vat_write_off(db_conn, 2026) is None


def test_post_refuses_double_booking_empty_pool_and_missing_inputs(db_conn):
    _pool_setup(db_conn)
    with pytest.raises(ValueError, match="username"):
        post_vat_write_off(db_conn, EXPIRY, username=" ", basis="b", today=TODAY)
    with pytest.raises(ValueError, match="basis"):
        post_vat_write_off(db_conn, EXPIRY, username="tester", basis="", today=TODAY)
    with pytest.raises(ValueError, match="No lost"):
        post_vat_write_off(db_conn, 2023, username="tester", basis="b", today=TODAY)
    post_vat_write_off(db_conn, EXPIRY, username="tester", basis="b", today=TODAY)
    with pytest.raises(ValueError, match="already booked"):
        post_vat_write_off(db_conn, EXPIRY, username="tester", basis="b", today=TODAY)


def test_delete_reverses_row_and_entry_together(db_conn):
    _pool_setup(db_conn)
    wo = post_vat_write_off(db_conn, EXPIRY, username="tester", basis="b", today=TODAY)

    delete_vat_write_off(db_conn, EXPIRY, username="tester", reason="re-dimensionnement")

    assert load_vat_write_off(db_conn, EXPIRY) is None
    assert (
        db_conn.execute(
            "SELECT COUNT(*) FROM journal_entries WHERE id = ?", (wo.entry_id,)
        ).fetchone()[0]
        == 0
    )
    snap = db_conn.execute(
        "SELECT reason, deleted_by FROM entry_deletions WHERE original_entry_id = ?",
        (wo.entry_id,),
    ).fetchone()
    assert "re-dimensionnement" in snap["reason"]
    assert snap["deleted_by"] == "tester"
    actions = [
        r["action"]
        for r in db_conn.execute(
            "SELECT action FROM audit_log WHERE entity_type = 'vat_write_off' ORDER BY id"
        ).fetchall()
    ]
    assert actions == ["create", "delete"]


def test_fiscal_effect_is_the_deductible_slice_only(db_conn):
    """The taxable base drops by the 6403 slice; the 6404 slice adds back.

    The full 200 hits the P&L (net result drops by 200); the DNA report
    rejects the 70 on 6404 in full, so compute_fiscal_tax's base only moves
    by the deductible 130.
    """
    from komptine.biztax import compute_fiscal_tax
    from komptine.reports import dna_report, profit_and_loss

    _pool_setup(db_conn)
    # Give the landing year (2024) a profit of its own.
    create_journal_entry(
        db_conn,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("5500", Decimal("50000"), ZERO),
            JournalEntryLine("100", ZERO, Decimal("50000")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2024-03-01",
        "VEN",
        "Sale",
        [
            JournalEntryLine("5500", Decimal("40000"), ZERO),
            JournalEntryLine("700", ZERO, Decimal("40000")),
        ],
    )
    db_conn.commit()

    before = compute_fiscal_tax(db_conn, 2024)
    pnl_before = profit_and_loss(db_conn, "2024-01-01", "2024-12-31")

    post_vat_write_off(db_conn, EXPIRY, username="tester", basis="b", today=TODAY)

    after = compute_fiscal_tax(db_conn, 2024)
    pnl_after = profit_and_loss(db_conn, "2024-01-01", "2024-12-31")

    assert pnl_before.result_before_tax - pnl_after.result_before_tax == Decimal("200.00")
    assert before.taxable_base - after.taxable_base == Decimal("130.00")

    dna = dna_report(db_conn, 2024)
    row = next(r for r in dna.rows if r.account_code == VAT_WRITE_OFF_DNA_ACCOUNT)
    assert row.income_deductibility_pct == ZERO
    assert row.non_deductible_amount == Decimal("70.00")
    # The deductible slice must NOT surface as DNA.
    assert all(r.account_code != VAT_WRITE_OFF_DEDUCTIBLE_ACCOUNT for r in dna.rows)


def test_posted_credit_nets_the_derived_411_on_the_balance_sheet(db_conn):
    from komptine.reports import balance_sheet

    _accounts(db_conn)
    create_journal_entry(
        db_conn,
        "2021-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("5500", Decimal("50000"), ZERO),
            JournalEntryLine("100", ZERO, Decimal("50000")),
        ],
    )
    _doc(db_conn, "docfull", vat="100.00")
    _book(db_conn, "docfull", [("613", "1210.00")])
    _doc(db_conn, "doccar", vat="60.00")
    _book(db_conn, "doccar", [("6145", "1210.00")])
    _doc(db_conn, "docnone", vat="40.00")  # never allocated -> nature unknown
    db_conn.commit()

    def net_vat_position():
        # The B/S presents ONE net VAT position: 411 (asset) when receivable,
        # 451 (liability) when payable — so the delta must be read across both.
        bs = balance_sheet(db_conn, "2024-12-31")
        receivable = sum((r.balance for r in bs.assets if r.account_code == "411"), Decimal("0"))
        payable = sum(
            (r.balance for r in bs.liabilities_equity if r.account_code == "451"),
            Decimal("0"),
        )
        return receivable - payable

    before = net_vat_position()
    post_vat_write_off(db_conn, EXPIRY, username="tester", basis="b", today=TODAY)
    after = net_vat_position()
    assert before - after == Decimal("200.00")


# ---------------------------------------------------------------------------
# Two-tier pool membership: expired allocated UNKNOWN
# documents join automatically (never-filed quarter) or by recorded decision
# (filed quarter).
# ---------------------------------------------------------------------------


def _unknown_doc(conn, doc_id, *, vat, date="2021-05-10", allocate=True):
    """A purchase document with NO journal booking at all (timebar UNKNOWN)."""
    total = str(Decimal("1000.00") + Decimal(vat))
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file) "
        "VALUES (?, ?, 'purchase_invoice', 'Acme', ?, ?, '1000.00', ?, ?, 'f.pdf')",
        (doc_id, "ch-" + doc_id, "N-" + doc_id, date, str(vat), total),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES (?, '0.21', '1000.00', ?, '82')",
        (doc_id, str(vat)),
    )
    if allocate:
        _book(conn, doc_id, [("613", total)])


def _document_audit(conn, document_id):
    """``(action, username, key, its value)`` of each audit row on a document."""
    rows = conn.execute(
        "SELECT action, username, changes FROM audit_log "
        "WHERE entity_type = 'document' AND entity_id = ? ORDER BY id",
        (document_id,),
    ).fetchall()
    out = []
    for row in rows:
        changes = json.loads(row["changes"])
        key = "basis" if "basis" in changes else "reason"
        out.append((row["action"], row["username"], key, changes[key]))
    return out


def _file_quarter(conn, year, quarter):
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', ?, ?, ?, ?)",
        (year, quarter, f"{year}-07-20", json.dumps({"59": "500.00"})),
    )


def test_unfiled_quarter_unknown_joins_pool_automatically(db_conn):
    """Tier 1: no return exists for the quarter, so the VAT cannot be in one."""
    _accounts(db_conn)
    _unknown_doc(db_conn, "u-unfiled", vat="80.00")
    _unknown_doc(db_conn, "u-presence", vat="70.00", allocate=False)  # never allocated
    db_conn.commit()

    pool = lost_vat_breakdown(db_conn, today=TODAY).get(EXPIRY)
    assert pool is not None
    ids = {d.document_id for d in pool.documents}
    assert "u-unfiled" in ids  # allocated + never-filed quarter → automatic
    assert "u-presence" not in ids  # presence-only VAT is never tallied


def test_filed_quarter_unknown_needs_confirmation(db_conn):
    """Tier 2: the VAT could sit inside the filed grid 59 — a judgment is required."""
    from komptine.vat import (
        clear_lost_deduction_confirmation,
        confirm_lost_deduction,
        load_lost_deduction_confirmations,
        unconfirmed_lost_candidates,
        vat_timebar_states,
    )

    _accounts(db_conn)
    _unknown_doc(db_conn, "u-filed", vat="90.00")
    _file_quarter(db_conn, 2021, 2)
    db_conn.commit()

    # Not in the pool, but queued as a candidate.
    assert EXPIRY not in lost_vat_breakdown(db_conn, today=TODAY)
    report = vat_timebar_states(db_conn, today=TODAY)
    candidates = unconfirmed_lost_candidates(report, load_lost_deduction_confirmations(db_conn))
    assert [d.document_id for d in candidates] == ["u-filed"]

    assert confirm_lost_deduction(
        db_conn, "u-filed", username="tester", basis="Journal 2021 complet, aucune écriture"
    )
    pool = lost_vat_breakdown(db_conn, today=TODAY)[EXPIRY]
    assert {d.document_id for d in pool.documents} == {"u-filed"}
    assert pool.total == Decimal("90.00")
    # Re-confirming is a no-op; the queue is empty now.
    assert confirm_lost_deduction(db_conn, "u-filed", username="tester", basis="again") is False
    report = vat_timebar_states(db_conn, today=TODAY)
    assert unconfirmed_lost_candidates(report, load_lost_deduction_confirmations(db_conn)) == []

    # Audited undo restores the queue.
    assert clear_lost_deduction_confirmation(
        db_conn, "u-filed", username="tester", reason="à revérifier"
    )
    assert EXPIRY not in lost_vat_breakdown(db_conn, today=TODAY)
    assert (
        clear_lost_deduction_confirmation(db_conn, "u-filed", username="tester", reason="encore")
        is False
    )
    # Each decision is read back from the audit trail; the no-ops leave none.
    assert _document_audit(db_conn, "u-filed") == [
        ("lost_deduction_confirm", "tester", "basis", "Journal 2021 complet, aucune écriture"),
        ("lost_deduction_clear", "tester", "reason", "à revérifier"),
    ]


def test_confirm_lost_deduction_guards(db_conn):
    from komptine.vat import confirm_lost_deduction

    _accounts(db_conn)
    _unknown_doc(db_conn, "u-unfiled", vat="80.00", date="2021-08-10")  # never-filed quarter
    _unknown_doc(db_conn, "u-filed", vat="90.00")
    _unknown_doc(db_conn, "u-open", vat="50.00", date="2025-03-01")  # window open at TODAY
    _unknown_doc(db_conn, "u-alone", vat="30.00", allocate=False)
    _doc(db_conn, "docd", vat="20.00")  # journal-anchored state D
    _book(db_conn, "docd", [("613", "1210.00")])
    _file_quarter(db_conn, 2021, 2)
    _file_quarter(db_conn, 2025, 1)
    db_conn.commit()

    with pytest.raises(ValueError, match="username"):
        confirm_lost_deduction(db_conn, "u-filed", username="", basis="b")
    with pytest.raises(ValueError, match="basis"):
        confirm_lost_deduction(db_conn, "u-filed", username="tester", basis=" ")
    with pytest.raises(ValueError, match="not in the time-bar"):
        confirm_lost_deduction(db_conn, "nope", username="tester", basis="b", today=TODAY)
    with pytest.raises(ValueError, match="never .*filed|automatically"):
        confirm_lost_deduction(db_conn, "u-unfiled", username="tester", basis="b", today=TODAY)
    with pytest.raises(ValueError, match="still open"):
        confirm_lost_deduction(db_conn, "u-open", username="tester", basis="b", today=TODAY)
    with pytest.raises(ValueError, match="not allocated"):
        confirm_lost_deduction(db_conn, "u-alone", username="tester", basis="b", today=TODAY)
    with pytest.raises(ValueError, match="not UNKNOWN"):
        confirm_lost_deduction(db_conn, "docd", username="tester", basis="b", today=TODAY)


def test_confirm_and_clear_refused_once_year_is_booked(db_conn):
    from komptine.vat import clear_lost_deduction_confirmation, confirm_lost_deduction

    _accounts(db_conn)
    _unknown_doc(db_conn, "u-filed", vat="90.00")
    _unknown_doc(db_conn, "u-filed2", vat="15.00")
    _file_quarter(db_conn, 2021, 2)
    db_conn.commit()

    assert confirm_lost_deduction(
        db_conn, "u-filed", username="tester", basis="journal complet", today=TODAY
    )
    wo = post_vat_write_off(
        db_conn, EXPIRY, username="tester", basis="forclusion 31/12/2024", today=TODAY
    )
    assert wo.amount == Decimal("90.00")

    # The frozen entry embeds the pool: no new confirmations, no undo.
    with pytest.raises(ValueError, match="already carries a booked write-off"):
        confirm_lost_deduction(db_conn, "u-filed2", username="tester", basis="b", today=TODAY)
    with pytest.raises(ValueError, match="delete the write-off first"):
        clear_lost_deduction_confirmation(db_conn, "u-filed", username="tester", reason="r")

    delete_vat_write_off(db_conn, EXPIRY, username="tester", reason="re-size")
    assert clear_lost_deduction_confirmation(db_conn, "u-filed", username="tester", reason="r")


# ---------------------------------------------------------------------------
# Per-document rate decision: a pièce in a BNB-filed year can
# never be matched, so the recorded rate replaces the full-DNA default.
# ---------------------------------------------------------------------------


def test_rate_override_replaces_the_full_dna_default(db_conn):
    from komptine.vat import clear_lost_vat_rate_override, set_lost_vat_rate_override

    _accounts(db_conn)
    _doc(db_conn, "docnone", vat="40.00")  # state D, never allocated → no nature
    db_conn.commit()

    pool = lost_vat_breakdown(db_conn, today=TODAY)[EXPIRY]
    by_id = {d.document_id: d for d in pool.documents}
    assert by_id["docnone"].resolved is False
    assert by_id["docnone"].dna == Decimal("40.00")

    assert set_lost_vat_rate_override(
        db_conn,
        "docnone",
        rate="1",
        username="tester",
        basis="Frais d'événement — décision de l'opérateur",
    )
    pool = lost_vat_breakdown(db_conn, today=TODAY)[EXPIRY]
    by_id = {d.document_id: d for d in pool.documents}
    assert by_id["docnone"].resolved is True
    assert by_id["docnone"].rate == Decimal("1.0000")
    assert by_id["docnone"].deductible == Decimal("40.00")
    assert by_id["docnone"].dna == ZERO
    assert pool.unresolved_total == ZERO

    # Same rate again is a no-op; a different rate updates.
    assert (
        set_lost_vat_rate_override(db_conn, "docnone", rate="1", username="tester", basis="b")
        is False
    )
    assert set_lost_vat_rate_override(
        db_conn, "docnone", rate="0.5", username="tester", basis="revised"
    )
    pool = lost_vat_breakdown(db_conn, today=TODAY)[EXPIRY]
    assert {d.document_id: d for d in pool.documents}["docnone"].deductible == Decimal("20.00")

    # Withdrawn → back to the prudent default.
    assert clear_lost_vat_rate_override(db_conn, "docnone", username="tester", reason="re-derive")
    pool = lost_vat_breakdown(db_conn, today=TODAY)[EXPIRY]
    assert {d.document_id: d for d in pool.documents}["docnone"].resolved is False
    # Each decision is read back from the audit trail; the no-op leaves none.
    assert _document_audit(db_conn, "docnone") == [
        ("lost_vat_rate_set", "tester", "basis", "Frais d'événement — décision de l'opérateur"),
        ("lost_vat_rate_set", "tester", "basis", "revised"),
        ("lost_vat_rate_clear", "tester", "reason", "re-derive"),
    ]


def test_rate_override_wins_over_a_derived_nature(db_conn):
    from komptine.vat import set_lost_vat_rate_override

    _accounts(db_conn)
    _doc(db_conn, "doccar", vat="60.00")
    _book(db_conn, "doccar", [("6145", "1210.00")])  # derived rate would be 0.5
    db_conn.commit()

    assert set_lost_vat_rate_override(
        db_conn, "doccar", rate="1", username="tester", basis="Not a car cost after review"
    )
    pool = lost_vat_breakdown(db_conn, today=TODAY)[EXPIRY]
    d = {x.document_id: x for x in pool.documents}["doccar"]
    assert d.rate == Decimal("1.0000")
    assert d.deductible == Decimal("60.00")
    assert d.accounts == ("6145",)  # the derived trace stays visible


def test_rate_override_guards(db_conn):
    from komptine.vat import clear_lost_vat_rate_override, set_lost_vat_rate_override

    _accounts(db_conn)
    _doc(db_conn, "docnone", vat="40.00")
    db_conn.commit()

    with pytest.raises(ValueError, match="username"):
        set_lost_vat_rate_override(db_conn, "docnone", rate="1", username="", basis="b")
    with pytest.raises(ValueError, match="basis"):
        set_lost_vat_rate_override(db_conn, "docnone", rate="1", username="tester", basis=" ")
    with pytest.raises(ValueError, match="between 0 and 1"):
        set_lost_vat_rate_override(db_conn, "docnone", rate="1.2", username="tester", basis="b")
    with pytest.raises(ValueError, match="not found"):
        set_lost_vat_rate_override(db_conn, "nope", rate="1", username="tester", basis="b")

    # Once the year is booked, both directions are locked.
    post_vat_write_off(db_conn, EXPIRY, username="tester", basis="forclusion", today=TODAY)
    with pytest.raises(ValueError, match="already carries a booked write-off"):
        set_lost_vat_rate_override(db_conn, "docnone", rate="1", username="tester", basis="b")
    delete_vat_write_off(db_conn, EXPIRY, username="tester", reason="re-size")
    assert set_lost_vat_rate_override(db_conn, "docnone", rate="1", username="tester", basis="b")
    post_vat_write_off(db_conn, EXPIRY, username="tester", basis="forclusion", today=TODAY)
    with pytest.raises(ValueError, match="delete the write-off first"):
        clear_lost_vat_rate_override(db_conn, "docnone", username="tester", reason="r")
