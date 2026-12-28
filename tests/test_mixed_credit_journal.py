"""Reconcile both sides of credit notes with the journal and the year close."""

from decimal import Decimal

import pytest

from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    expand_entry_vat,
    get_journal_entry,
)
from komptine.reports import account_ledger, ledger_index_accounts, trial_balance
from komptine.year_close import close_year, integrity_check, mark_bnb_filed, reopen_year
from tests.test_implied_vat_closed_year import _close, _file_with_the_bank
from tests.test_vat_filing import Books


def _mixed_entry(conn, zero):
    books = Books(conn)
    doc = books.doc(
        "credit_note_purchase_reversal",
        [("0.21", "200.00", "42.00", "81"), ("0.21", "-100.00", "-21.00", "81")],
        entity=books.supplier,
    )
    entry = create_journal_entry(
        conn,
        "2026-08-15",
        "OD",
        "Net refund",
        [
            JournalEntryLine("550", Decimal("121.00"), Decimal(zero)),
            JournalEntryLine("6040", Decimal(zero), Decimal("121.00")),
        ],
    )
    conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date)"
        " VALUES (?, ?, '121.00', '2026-08-15')",
        (entry, doc),
    )
    conn.commit()
    return entry


def _amounts(lines):
    return sum(row.debit for row in lines), sum(row.credit for row in lines)


@pytest.mark.parametrize("zero", ["0", "0.00"])
def test_same_rate_charges_and_credits_have_separate_vat_movements(db_conn, zero):
    entry = _mixed_entry(db_conn, zero)
    journal = expand_entry_vat(db_conn, get_journal_entry(db_conn, entry))
    window = ("2026-01-01", "2026-12-31")
    trial = {r.account_code: r for r in trial_balance(db_conn, *window)}
    index = {r["code"]: r for r in ledger_index_accounts(db_conn, 2026)}
    for code, expected in (("411", (21, 42)), ("6040", (0, 100))):
        assert (trial[code].period_debit, trial[code].period_credit) == expected
        assert (index[code]["debit"], index[code]["credit"]) == expected
        assert _amounts(account_ledger(db_conn, code, *window)) == expected
        assert _amounts([r for r in journal.lines if r.account_code == code]) == expected


def test_prior_snapshot_preserves_signed_411_movements(db_conn):
    _mixed_entry(db_conn, "0")
    _close(db_conn, 2026)
    _file_with_the_bank(db_conn, 2026)
    window = ("2026-01-01", "2026-12-31")
    trial = {r.account_code: r for r in trial_balance(db_conn, *window)}
    assert (trial["411"].period_debit, trial["411"].period_credit) == (0, 21)
    assert _amounts(account_ledger(db_conn, "411", *window)) == (0, 21)
    index = {r["code"]: r for r in ledger_index_accounts(db_conn, 2026)}
    assert (index["411"]["debit"], index["411"]["credit"]) == (0, 21)


def test_reopening_legacy_year_uses_new_rules_even_after_refiling(db_conn):
    _mixed_entry(db_conn, "0.00")
    _close(db_conn, 2026)
    trial = {r.account_code: r for r in trial_balance(db_conn, "2026-01-01", "2026-12-31")}
    # Older reports compared the stored zero as text and posted a net debit.
    assert (trial["411"].period_debit, trial["411"].period_credit) == (21, 0)
    reopen_year(db_conn, 2026, reopened_by="tester", reason="Review mixed credit")
    close_year(db_conn, 2026, force_warnings=True)
    mark_bnb_filed(db_conn, 2026, filed_by="tester")
    trial = {r.account_code: r for r in trial_balance(db_conn, "2026-01-01", "2026-12-31")}
    assert (trial["411"].period_debit, trial["411"].period_credit) == (21, 42)
    assert integrity_check(db_conn, 2026)["is_clean"]


def test_prior_snapshot_keeps_exempt_reverse_charge_credit_positive(db_conn):
    """A year closed before mixed-credit metadata keeps Cr 451 positive on RC."""
    import json

    from komptine.company import set_company

    set_company(
        db_conn,
        {"vat_regime": "exempt", "vat_number": None, "enterprise_number": "0123.456.749"},
        username="tester",
    )
    books = Books(db_conn)
    doc = books.doc(
        "purchase_invoice",
        [("0.00", "100.00", "0.00", "88")],
        entity=books.eu_supplier,
    )
    entry = create_journal_entry(
        db_conn,
        "2026-08-15",
        "OD",
        "EU SaaS",
        [
            JournalEntryLine("6130", Decimal("100.00"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("100.00")),
        ],
    )
    db_conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date)"
        " VALUES (?, ?, '100.00', '2026-08-15')",
        (entry, doc),
    )
    db_conn.commit()
    close_year(db_conn, 2026, force_warnings=True)
    row = db_conn.execute(
        "SELECT id, metadata_json FROM year_snapshots WHERE year = 2026 AND superseded_at IS NULL"
    ).fetchone()
    meta = json.loads(row["metadata_json"] or "{}")
    meta.pop("mixed_credit_notes", None)
    db_conn.execute(
        "UPDATE year_snapshots SET metadata_json = ? WHERE id = ?",
        (json.dumps(meta), row["id"]),
    )
    db_conn.commit()

    window = ("2026-01-01", "2026-12-31")
    trial = {r.account_code: r for r in trial_balance(db_conn, *window)}
    assert (trial["411"].period_debit, trial["411"].period_credit) == (0, Decimal("21.00"))
    journal = expand_entry_vat(db_conn, get_journal_entry(db_conn, entry))
    assert _amounts([r for r in journal.lines if r.account_code == "451"]) == (0, Decimal("21.00"))
    assert integrity_check(db_conn, 2026)["is_clean"]
