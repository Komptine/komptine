"""The close gate, the integrity check and the correction keep every part.

These checks stand between a mistake and a filing, and parts of them could be
removed with every test green: a section of the integrity check, the amount a
waiver is tied to, the guards of the sanctioned correction, most of the close
gate's checks, six of run_audit's checks, and the member years of a filed long
first exercise. Each test below fails when its part breaks.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.audit import AuditCheck, AuditResult, run_audit
from komptine.exceptions import KomptineError
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.year_close import (
    _READINESS_ERROR_CHECKS,
    _READINESS_GLOBAL_ERROR_CHECKS,
    _READINESS_WARNING_CHECKS,
    READINESS_CHECKS,
    bnb_filed_calendar_years,
    close_year,
    create_integrity_waiver,
    integrity_check,
    list_integrity_waivers,
    post_closed_year_correction,
)

ANNUAL_CHECKS = {
    "unbooked_bank_txs", "balanced_entries", "duplicate_bank_bookings", "internal_transfers",
    "unallocated_closed", "voided_doc_allocs", "multi_doc_bank", "doc_over_allocation",
    "bank_doc_consistency", "bank_entry_amount", "partial_bank_txs", "partial_documents",
    "fixed_asset_coverage", "fa_note_bs_footing", "fa_register_accounts",
    "class2_credits_unregistered",
    "fa_depreciation_booked", "vat_expansion_consistency", "na_docs_with_vat",
    "docs_missing_vat", "vat_cap_inheritance", "deducted_docs_missing", "docs_without_entity",
    "allocated_docs_without_entity", "unmapped_suppliers", "docs_outnumber_bank_txs",
    "wage_redistribution", "accrual_drift", "ledger_tb_consistency",
}  # fmt: skip
GLOBAL_CHECKS = {
    "orphaned_lines", "orphaned_allocations", "attributed_not_booked", "valid_accounts",
    "seeded_chart_labels", "mangled_doc_numbers", "balance_sheet_equation", "net_assets_alarm",
    "debt_maturity", "document_dates", "derived_symmetry", "sub_cent_amounts", "entity_backfill",
    "entity_vat_consistency", "bs_currency_mixing", "fx_bank_position_coverage",
    "allocation_sign_mismatches", "implied_vat_on_offsets", "offset_account_divergence",
    "offset_over_explanation", "excluded_docs_linked", "open_items",
}  # fmt: skip


@pytest.fixture
def books(db_conn):
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("400", "Clients", "asset"),
        ("411", "TVA à récupérer", "asset"),
        ("440", "Fournisseurs", "liability"),
        ("550", "Banque", "asset"),
        ("6110", "Entretien", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(db_conn, code, label, kind)
    for date, code, description, lines in (
        ("2025-01-01", "OUV", "Opening", [("550", "10000", "0"), ("100", "0", "10000")]),
        ("2025-03-15", "ACH", "Maintenance", [("6110", "605", "0"), ("440", "0", "605")]),
        ("2025-06-10", "VEN", "Consulting", [("400", "2000", "0"), ("700", "0", "2000")]),
    ):
        create_journal_entry(
            db_conn,
            date,
            code,
            description,
            [JournalEntryLine(a, Decimal(d), Decimal(c)) for a, d, c in lines],
        )
    db_conn.commit()
    return db_conn


def _sneak_entry(conn, date: str, debit_account: str, credit_account: str, amount: str) -> None:
    """Write into the closed year behind the guards' back: the drift to detect."""
    conn.execute("DROP TRIGGER IF EXISTS trg_journal_entries_closed_year_insert")
    conn.execute("DROP TRIGGER IF EXISTS trg_journal_entry_lines_closed_year_insert")
    entry_id = conn.execute(
        "INSERT INTO journal_entries (entry_date, journal_code, description) "
        "VALUES (?, 'OD', 'after the close')",
        (date,),
    ).lastrowid
    conn.executemany(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, ?, ?, ?)",
        [(entry_id, debit_account, amount, "0"), (entry_id, credit_account, "0", amount)],
    )
    conn.commit()


def _keys(diffs) -> set[tuple[str, str]]:
    return {(d["section"], d["account_or_grid"]) for d in diffs}


# --- the integrity check: every section compares ----------------------------------------


def test_a_drift_reaches_the_balance_sheet_pnl_and_trial_balance_sections(books):
    close_year(books, 2025, closed_by="t")
    _sneak_entry(books, "2025-09-01", "6110", "550", "100")
    sections = {d["section"] for d in integrity_check(books, 2025)["diffs"]}
    assert {"balance_sheet", "pnl", "trial_balance"} <= sections


def test_a_vat_only_drift_is_reported_in_its_quarter(books):
    """A line re-gridded after the close moves no balance: only the VAT section sees it."""
    books.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file) VALUES ('d-vat', 'c-vat', 'purchase_invoice', 'Beta SRL', "
        "'F-7', '2025-03-15', '500.00', '105.00', '605.00', 'EUR', 'f.pdf')"
    )
    books.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('d-vat', '0.21', '500.00', '105.00', '82')"
    )
    entry_id = books.execute(
        "SELECT id FROM journal_entries WHERE description = 'Maintenance'"
    ).fetchone()["id"]
    books.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, 'd-vat', '605.00', '2025-03-15')",
        (entry_id,),
    )
    books.commit()
    close_year(books, 2025, closed_by="t", force_warnings=True)
    assert integrity_check(books, 2025)["is_clean"] is True

    books.execute("UPDATE document_vat_lines SET vat_grid_code = '81' WHERE document_id = 'd-vat'")
    books.commit()
    result = integrity_check(books, 2025)
    assert _keys(result["diffs"]) == {("vat_2025_Q1", "grid_81"), ("vat_2025_Q1", "grid_82")}


# --- waivers: tied to the amount they accept ---------------------------------------------


def test_a_waiver_hides_its_own_amount_and_nothing_else(books):
    close_year(books, 2025, closed_by="t")
    _sneak_entry(books, "2025-09-01", "6110", "550", "100")
    first = integrity_check(books, 2025)
    target = next(
        d for d in first["diffs"] if (d["section"], d["account_or_grid"]) == ("pnl", "6110")
    )
    create_integrity_waiver(
        books, 2025, "pnl", "6110", target["snapshot_value"], target["computed_value"],
        target["delta"], "accepted", "cost booked after the close, explained", "t",
    )  # fmt: skip

    waived = integrity_check(books, 2025)
    assert ("pnl", "6110") not in _keys(waived["diffs"])
    assert ("pnl", "6110") in _keys(waived["waived_diffs"])
    assert waived["diff_count"] == first["diff_count"] - 1

    # The same account drifts further: a different amount is not the one waived.
    _sneak_entry(books, "2025-10-01", "6110", "550", "50")
    again = integrity_check(books, 2025)
    assert ("pnl", "6110") in _keys(again["diffs"])
    assert again["diff_count"] == len(again["diffs"])


# --- the sanctioned correction's guards ------------------------------------------------


def _entry(lines, date="2025-12-31"):
    return {"entry_date": date, "description": "Correction", "lines": lines}


BALANCED = [
    {"account_code": "6110", "debit": "10", "credit": "0"},
    {"account_code": "440", "debit": "0", "credit": "10"},
]


def test_the_correction_refuses_an_anonymous_negative_or_empty_post(books):
    close_year(books, 2025, closed_by="t")
    count = books.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0]
    negative = [
        {"account_code": "6110", "debit": "-10", "credit": "0"},
        {"account_code": "440", "debit": "0", "credit": "-10"},
    ]
    for entries, created_by, message in (
        ([_entry(BALANCED)], "", "created_by"),
        ([], "t", "at least one entry"),
        ([_entry([])], "t", "no lines"),
        ([_entry(negative)], "t", "Negative"),
    ):
        with pytest.raises(KomptineError, match=message):
            post_closed_year_correction(books, entries, created_by=created_by)
    assert books.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0] == count


def test_auto_waive_leaves_the_drift_that_was_there_before(books):
    close_year(books, 2025, closed_by="t")
    _sneak_entry(books, "2025-09-01", "6110", "550", "100")
    before = _keys(integrity_check(books, 2025)["diffs"])

    post_closed_year_correction(
        books,
        [_entry([
            {"account_code": "400", "debit": "40", "credit": "0"},
            {"account_code": "700", "debit": "0", "credit": "40"},
        ])],
        created_by="t",
        auto_waive=True,
        waive_reason="Year-end correction, documented",
    )  # fmt: skip
    waived = {(w["section"], w["account_or_grid"]) for w in list_integrity_waivers(books, 2025)}
    assert waived, "the correction's own differences are waived"
    assert not waived & before, "a difference that predates the correction stays visible"
    assert before <= _keys(integrity_check(books, 2025)["diffs"])


# --- the close gate ------------------------------------------------------------------------


def test_run_audit_runs_every_check(books):
    keys = [c.key for c in run_audit(books, year=2025).checks]
    assert len(keys) == len(set(keys))
    assert set(keys) == ANNUAL_CHECKS | GLOBAL_CHECKS


def test_every_gate_key_names_a_check_run_audit_runs(books):
    emitted = {c.key for c in run_audit(books, year=2025).checks}
    assert READINESS_CHECKS - emitted == set()


def _only_failing(monkeypatch, key: str, severity: str) -> None:
    """run_audit reports one failing check, under a display name the gate never saw."""
    failing = AuditCheck(
        name=f"Renamed check {key}", passed=False, severity=severity, details="1 problem", key=key
    )
    monkeypatch.setattr(
        "komptine.audit.run_audit", lambda conn, year=None, skip_checks=None: AuditResult([failing])
    )


@pytest.mark.parametrize("key", sorted(_READINESS_ERROR_CHECKS | _READINESS_GLOBAL_ERROR_CHECKS))
def test_each_blocking_check_stops_the_close(books, monkeypatch, key):
    _only_failing(monkeypatch, key, "error")
    with pytest.raises(KomptineError, match="cannot be closed"):
        close_year(books, 2025, closed_by="t", force_warnings=True)


@pytest.mark.parametrize("key", sorted(_READINESS_WARNING_CHECKS))
def test_each_warning_needs_the_override(books, monkeypatch, key):
    _only_failing(monkeypatch, key, "warning")
    with pytest.raises(KomptineError, match="warning"):
        close_year(books, 2025, closed_by="t")
    close_year(books, 2025, closed_by="t", force_warnings=True)


def test_a_check_outside_the_gate_does_not_stop_the_close(books, monkeypatch):
    _only_failing(monkeypatch, "seeded_chart_labels", "warning")
    close_year(books, 2025, closed_by="t")


# --- three error checks reach their failing branch -----------------------------------------


def _check(conn, key: str) -> AuditCheck:
    return next(c for c in run_audit(conn, year=2025).checks if c.key == key)


def test_a_deleted_booking_never_recreated_is_an_error(books):
    books.execute(
        "INSERT INTO bank_transactions (id, bank_account, currency, tx_date, booking_date, "
        "amount, counterparty_name, account_code, import_batch) VALUES (90, 'BE00TEST', 'EUR', "
        "'2025-04-01', '2025-04-01', '-30.00', 'Gamma BV', '550', 't')"
    )
    books.execute(
        "INSERT INTO entry_deletions (original_entry_id, entry_date, journal_code, description, "
        "bank_transaction_id, lines_json, reason, deleted_by) "
        "VALUES (999, '2025-04-01', 'FIN', 'gone', 90, '[]', 'removed', 't')"
    )
    books.commit()
    check = _check(books, "attributed_not_booked")
    assert (check.passed, check.severity) == (False, "error")
    assert check.years == ["2025"]


def test_vat_that_exceeds_its_gross_line_is_an_error(books):
    books.execute(
        "INSERT INTO bank_transactions (id, bank_account, currency, tx_date, booking_date, "
        "amount, counterparty_name, account_code, import_batch) VALUES (91, 'BE00TEST', 'EUR', "
        "'2025-05-02', '2025-05-02', '-100.00', 'Delta SA', '550', 't')"
    )
    entry_id = create_journal_entry(
        books,
        "2025-05-02",
        "FIN",
        "Delta SA",
        [
            JournalEntryLine("6110", Decimal("100"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("100")),
        ],
        bank_transaction_id=91,
    )
    books.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file) VALUES ('d-over', 'c-over', 'purchase_invoice', 'Delta SA', "
        "'F-9', '2025-05-02', '100.00', '21.00', '121.00', 'EUR', 'f.pdf')"
    )
    books.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('d-over', '0.21', '100.00', '21.00', '82')"
    )
    books.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount, "
        "journal_entry_id) VALUES (91, 'd-over', '121.00', ?)",
        (entry_id,),
    )
    books.commit()
    check = _check(books, "vat_expansion_consistency")
    assert (check.passed, check.severity) == (False, "error")
    assert str(entry_id) in check.details


def test_a_ledger_that_does_not_close_on_the_trial_balance_is_an_error(books, monkeypatch):
    """411 is always compared; its ledger is made to close one euro off the balance."""
    from types import SimpleNamespace

    import komptine.reports as reports

    real = reports.account_ledger

    def _one_euro_off(conn, code, *args, **kwargs):
        rows = real(conn, code, *args, **kwargs)
        if code != "411":
            return rows
        closing = rows[-1].balance if rows else Decimal("0")
        return [*rows, SimpleNamespace(balance=closing + Decimal("1"))]

    monkeypatch.setattr(reports, "account_ledger", _one_euro_off)
    check = _check(books, "ledger_tb_consistency")
    assert (check.passed, check.severity) == (False, "error")
    assert "411" in check.details


# --- a filed long first exercise --------------------------------------------------------


def test_the_member_years_of_a_filed_long_first_exercise_are_filed(books):
    books.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2020, 2021]]')"
    )
    books.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2021, '2022-07-01T00:00:00', 'marie')"
    )
    books.commit()
    assert bnb_filed_calendar_years(books) == frozenset({2020, 2021})
