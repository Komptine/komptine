"""Tests for year-close workflow: snapshot, integrity check, enforcement."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.exceptions import KomptineError, ValidationError, YearClosedError
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    delete_journal_entry,
    update_journal_entry,
)
from komptine.year_close import (
    _closed_year_correction_active,
    _diff_tb,
    _waiver_amount_matches,
    check_year_closed,
    close_year,
    create_integrity_waiver,
    delete_integrity_waiver,
    get_filing_info,
    get_snapshot_info,
    integrity_check,
    is_biztax_filed,
    is_bnb_filed,
    is_year_closed,
    is_year_filed,
    list_snapshots,
    mark_biztax_filed,
    mark_bnb_filed,
    post_closed_year_correction,
    readiness_check,
    reopen_year,
    withdraw_biztax_filing,
    withdraw_bnb_filing,
)


@pytest.fixture
def year_db(db_conn):
    """DB with accounts, fiscal periods, and sample entries for year-close tests."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "400", "Clients", "asset")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "499", "Compte d'attente", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "700", "Ventes", "income")

    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("10000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("10000")),
        ],
    )

    create_journal_entry(
        db_conn,
        "2025-03-15",
        "ACH",
        "Maintenance",
        [
            JournalEntryLine("6110", Decimal("500"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("500")),
        ],
    )

    create_journal_entry(
        db_conn,
        "2025-06-10",
        "VEN",
        "Consulting",
        [
            JournalEntryLine("400", Decimal("2000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("2000")),
        ],
    )

    db_conn.commit()
    return db_conn


class TestCloseYear:
    def test_basic(self, year_db):
        result = close_year(year_db, 2025, closed_by="test_user")

        assert result["year"] == 2025
        assert result["closed_at"] is not None
        assert is_year_closed(year_db, 2025)

    def test_already_closed(self, year_db):
        close_year(year_db, 2025)
        with pytest.raises(KomptineError, match="already closed"):
            close_year(year_db, 2025)

    def test_snapshot_contains_report_data(self, year_db):
        result = close_year(year_db, 2025)
        assert Decimal(result["net_result"]) == Decimal("1125")
        assert Decimal(result["total_assets"]) > Decimal("0")

    def _overpay_supplier(self, conn):
        """440 ends at a 1000 DEBIT: a receivable, grossed up when filed."""
        create_journal_entry(
            conn,
            "2025-09-01",
            "OD",
            "Overpaid supplier",
            [
                JournalEntryLine("440", Decimal("1500"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("1500")),
            ],
        )
        conn.commit()

    def test_snapshot_freezes_the_balance_sheet_as_filed(self, year_db):
        """A snapshot is the record of the accounts: it holds the filed
        presentation (non-compensation), says so, and diffs clean against it."""
        import json

        from komptine.reports import balance_sheet, filed_balance_sheet

        self._overpay_supplier(year_db)
        filed = filed_balance_sheet(year_db, "2025-12-31").total_assets
        assert balance_sheet(year_db, "2025-12-31").total_assets != filed

        result = close_year(year_db, 2025, force_warnings=True)
        assert Decimal(result["total_assets"]) == filed
        row = year_db.execute(
            "SELECT balance_sheet_json, metadata_json FROM year_snapshots WHERE year = 2025"
        ).fetchone()
        assert Decimal(json.loads(row["balance_sheet_json"])["total_assets"]) == filed
        assert json.loads(row["metadata_json"])["bs_presentation"] == "filed"
        assert integrity_check(year_db, 2025)["is_clean"]

    def test_a_raw_snapshot_is_diffed_raw(self, year_db):
        """Snapshots that froze the raw balance sheet carry no presentation flag:
        they are recomputed raw, so a wrong-side row is not reported as a change."""
        import json

        from komptine.reports import balance_sheet
        from komptine.year_close import _serialize_dataclass

        self._overpay_supplier(year_db)
        close_year(year_db, 2025, force_warnings=True)
        raw = json.dumps(_serialize_dataclass(balance_sheet(year_db, "2025-12-31")), default=str)
        year_db.execute(
            "UPDATE year_snapshots SET balance_sheet_json = ?, metadata_json = ? WHERE year = 2025",
            (raw, json.dumps({"closed_at_utc": "2026-07-31T00:00:00+00:00"})),
        )
        year_db.commit()
        assert integrity_check(year_db, 2025)["is_clean"]


class TestReadinessCheck:
    def test_clean_year_is_ready(self, year_db):
        result = readiness_check(year_db, 2025)
        assert result["ready"] is True
        assert result["errors"] == []
        assert result["warnings"] == []

    def test_unbooked_bank_tx_is_error(self, year_db):
        add_account(year_db, "5500", "Banque principale", "asset")
        year_db.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, currency, tx_date, booking_date, amount, "
            "counterparty_name, account_code, import_batch) "
            "VALUES ('BE00TEST', 'EUR', '2025-05-01', '2025-05-01', "
            "'-100.00', 'Supplier', '5500', 'test')"
        )
        year_db.commit()
        result = readiness_check(year_db, 2025)
        assert result["ready"] is False
        error_names = [e["name"] for e in result["errors"]]
        assert "Unbooked bank transactions" in error_names

    def test_close_blocked_by_error(self, year_db):
        add_account(year_db, "5500", "Banque principale", "asset")
        year_db.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, currency, tx_date, booking_date, amount, "
            "counterparty_name, account_code, import_batch) "
            "VALUES ('BE00TEST', 'EUR', '2025-05-01', '2025-05-01', "
            "'-100.00', 'Supplier', '5500', 'test')"
        )
        year_db.commit()
        with pytest.raises(KomptineError, match="cannot be closed"):
            close_year(year_db, 2025)

    def test_doc_without_entity_is_warning(self, year_db):
        year_db.execute(
            "INSERT INTO document_files (id, filename, content_type, file_size) "
            "VALUES ('fh1', 'test.pdf', 'application/pdf', 1024)"
        )
        year_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, "
            "document_date, document_number, amount_excl_vat, vat_amount, "
            "amount_incl_vat, currency, source_file, file_key) "
            "VALUES ('dh1', 'c1', 'purchase_invoice', 'NoEntity', "
            "'2025-03-01', 'INV-X', '50.00', '0', '50.00', 'EUR', 't.pdf', 'fh1')"
        )
        year_db.commit()
        result = readiness_check(year_db, 2025)
        assert result["ready"] is True
        warning_names = [w["name"] for w in result["warnings"]]
        assert "Documents without entity" in warning_names

    def test_close_with_warnings_needs_force(self, year_db):
        year_db.execute(
            "INSERT INTO document_files (id, filename, content_type, file_size) "
            "VALUES ('fh2', 'test.pdf', 'application/pdf', 1024)"
        )
        year_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, "
            "document_date, document_number, amount_excl_vat, vat_amount, "
            "amount_incl_vat, currency, source_file, file_key) "
            "VALUES ('dh2', 'c2', 'purchase_invoice', 'NoEntity', "
            "'2025-03-01', 'INV-Y', '50.00', '0', '50.00', 'EUR', 't.pdf', 'fh2')"
        )
        year_db.commit()
        with pytest.raises(KomptineError, match="warning"):
            close_year(year_db, 2025)
        close_year(year_db, 2025, force_warnings=True)
        assert is_year_closed(year_db, 2025)


class TestIntegrityCheck:
    def test_clean(self, year_db):
        close_year(year_db, 2025)
        result = integrity_check(year_db, 2025)
        assert result["is_clean"] is True
        assert result["diff_count"] == 0

    def test_not_closed(self, year_db):
        with pytest.raises(KomptineError, match="no snapshot"):
            integrity_check(year_db, 2025)

    def test_detects_data_change(self, year_db):
        close_year(year_db, 2025)

        # Bypass enforcement by temporarily dropping triggers and inserting
        year_db.execute("DROP TRIGGER IF EXISTS trg_journal_entries_closed_year_insert")
        year_db.execute("DROP TRIGGER IF EXISTS trg_journal_entry_lines_closed_year_insert")
        year_db.execute(
            "INSERT INTO journal_entries "
            "(entry_date, journal_code, description) "
            "VALUES ('2025-09-01', 'OD', 'sneaky entry')"
        )
        entry_id = year_db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        year_db.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (?, '6110', '1000', '0')",
            (entry_id,),
        )
        year_db.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (?, '550', '0', '1000')",
            (entry_id,),
        )
        year_db.commit()

        result = integrity_check(year_db, 2025)
        assert result["is_clean"] is False
        assert result["diff_count"] > 0

        sections = {d["section"] for d in result["diffs"]}
        assert "pnl" in sections or "trial_balance" in sections


class TestReopenYear:
    def test_reopen(self, year_db):
        close_year(year_db, 2025)
        assert is_year_closed(year_db, 2025)

        result = reopen_year(year_db, 2025, reopened_by="alice", reason="Correction")
        assert result["status"] == "reopened"
        assert not is_year_closed(year_db, 2025)

    def test_reopen_not_closed(self, year_db):
        with pytest.raises(KomptineError, match="no snapshot"):
            reopen_year(year_db, 2025, reopened_by="alice", reason="Correction")

    def test_reopen_and_reclose(self, year_db):
        close_year(year_db, 2025)
        reopen_year(year_db, 2025, reopened_by="alice", reason="Correction")

        create_journal_entry(
            year_db,
            "2025-11-01",
            "OD",
            "Late adjustment",
            [
                JournalEntryLine("6110", Decimal("100"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("100")),
            ],
        )

        result = close_year(year_db, 2025, closed_by="admin")
        assert Decimal(result["net_result"]) == Decimal("1050")


def _snapshot(conn, year: int) -> None:
    """A closed year without the close machinery (the year_db books are 2025 only)."""
    conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (?, '2026-01-31T00:00:00', '{}', '{}', '[]', '[]', '{}')",
        (year,),
    )


def _reopen_audit(conn) -> list[tuple[str, str, str]]:
    import json

    return [
        (r["entity_id"], r["username"], json.loads(r["changes"])["reason"])
        for r in conn.execute(
            "SELECT entity_id, username, changes FROM audit_log "
            "WHERE action = 'reopen' AND entity_type = 'fiscal_year' ORDER BY id"
        )
    ]


class TestReopenCascade:
    """Reopening a year reopens the closed years after it; a filed one refuses it all."""

    @pytest.mark.parametrize("who, why", [(None, "Correction"), ("alice", None), ("alice", " ")])
    def test_reopen_needs_who_and_why(self, year_db, who, why):
        from komptine.exceptions import ValidationError

        close_year(year_db, 2025)
        with pytest.raises(ValidationError):
            reopen_year(year_db, 2025, reopened_by=who, reason=why)
        assert is_year_closed(year_db, 2025)

    def test_reopen_reopens_every_later_closed_year(self, year_db):
        _snapshot(year_db, 2023)
        _snapshot(year_db, 2024)
        close_year(year_db, 2025)
        _snapshot(year_db, 2026)

        result = reopen_year(year_db, 2024, reopened_by="alice", reason="Facture 2024 tardive")

        assert result["reopened_years"] == [2024, 2025, 2026]
        assert [is_year_closed(year_db, y) for y in (2023, 2024, 2025, 2026)] == [
            True,
            False,
            False,
            False,
        ]
        assert _reopen_audit(year_db) == [
            ("2024", "alice", "Facture 2024 tardive"),
            ("2025", "alice", "Facture 2024 tardive"),
            ("2026", "alice", "Facture 2024 tardive"),
        ]

    def test_reopen_is_refused_while_a_later_year_is_filed(self, year_db):
        """Its opening carries the reopened year's closing: a filed year never moves."""
        _snapshot(year_db, 2024)
        close_year(year_db, 2025)
        mark_bnb_filed(year_db, 2025, filed_by="alice")

        with pytest.raises(KomptineError, match="2025"):
            reopen_year(year_db, 2024, reopened_by="alice", reason="Correction")

        assert is_year_closed(year_db, 2024) and is_year_closed(year_db, 2025)
        assert _reopen_audit(year_db) == []


class TestSnapshotHistory:
    def test_reopen_supersedes_not_deletes(self, year_db):
        close_year(year_db, 2025, closed_by="alice")
        result = reopen_year(year_db, 2025, reopened_by="bob", reason="Correction")

        # The row is retained (superseded), not deleted.
        row = year_db.execute(
            "SELECT superseded_at, superseded_by FROM year_snapshots WHERE year = 2025"
        ).fetchone()
        assert row is not None
        assert row["superseded_at"] is not None
        assert row["superseded_by"] == "bob"
        assert result["superseded_snapshot_id"] > 0

    def test_reclose_keeps_history(self, year_db):
        close_year(year_db, 2025, closed_by="alice")
        reopen_year(year_db, 2025, reopened_by="alice", reason="Correction")
        close_year(year_db, 2025, closed_by="alice")

        history = list_snapshots(year_db, 2025)
        assert len(history) == 2
        # Newest/current first.
        assert history[0]["is_current"] is True
        assert history[0]["superseded_at"] is None
        assert history[1]["is_current"] is False
        assert history[1]["superseded_at"] is not None
        # Exactly one current snapshot.
        assert sum(1 for s in history if s["is_current"]) == 1

    def test_get_snapshot_info_history_count(self, year_db):
        close_year(year_db, 2025)
        assert get_snapshot_info(year_db, 2025)["history_count"] == 1
        reopen_year(year_db, 2025, reopened_by="alice", reason="Correction")
        assert get_snapshot_info(year_db, 2025) is None  # no current snapshot
        close_year(year_db, 2025)
        assert get_snapshot_info(year_db, 2025)["history_count"] == 2

    def test_integrity_check_against_specific_snapshot(self, year_db):
        first = close_year(year_db, 2025)
        reopen_year(year_db, 2025, reopened_by="alice", reason="Correction")

        # Add an entry that changes the year's totals, then reclose.
        create_journal_entry(
            year_db,
            "2025-12-01",
            "OD",
            "Adjustment",
            [
                JournalEntryLine("6110", Decimal("300"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("300")),
            ],
        )
        close_year(year_db, 2025)

        # Against the current snapshot: clean.
        assert integrity_check(year_db, 2025)["is_clean"] is True
        # Against the original snapshot: the 300 adjustment shows as a diff.
        old = integrity_check(year_db, 2025, snapshot_id=first["snapshot_id"])
        assert old["is_clean"] is False
        assert old["snapshot_id"] == first["snapshot_id"]

    def test_integrity_check_unknown_snapshot_id(self, year_db):
        close_year(year_db, 2025)
        with pytest.raises(KomptineError, match="no snapshot with id"):
            integrity_check(year_db, 2025, snapshot_id=999999)

    def test_only_one_current_snapshot_enforced(self, year_db):
        close_year(year_db, 2025)
        # A second close without reopening is rejected (current snapshot exists).
        with pytest.raises(KomptineError, match="already closed"):
            close_year(year_db, 2025)


class TestClosedYearGuardMarker:
    """The app-level closed-year guard stands down inside a sanctioned
    correction marker, so a correction context may rebook/re-allocate (not only
    insert OD entries), matching the DB triggers."""

    def test_guard_stands_down_while_marker_held(self, year_db):
        close_year(year_db, 2025)
        with pytest.raises(YearClosedError):
            check_year_closed(year_db, 2025)
        assert _closed_year_correction_active(year_db) is False

        year_db.execute("INSERT INTO closed_year_correction_active (token) VALUES ('t')")
        assert _closed_year_correction_active(year_db) is True
        check_year_closed(year_db, 2025)  # no raise while the marker is held

        year_db.execute("DELETE FROM closed_year_correction_active")
        with pytest.raises(YearClosedError):
            check_year_closed(year_db, 2025)


class TestWaiverAmountAware:
    """A waiver suppresses a diff only at the SAME amount; a later change to the
    same account re-surfaces as active."""

    def test_matches_same_amount_within_tolerance(self):
        assert _waiver_amount_matches("1000.08", "1000.08", Decimal("0.01")) is True
        assert _waiver_amount_matches("1000.085", "1000.08", Decimal("0.01")) is True

    def test_does_not_match_drifted_amount(self):
        # account was waived at -500.00 but now drifts to +1.04 -> re-surfaces
        assert _waiver_amount_matches("1.04", "-500.00", Decimal("0.01")) is False

    def test_handles_missing_or_bad_delta(self):
        assert _waiver_amount_matches("1.04", None, Decimal("0.01")) is False
        assert _waiver_amount_matches("x", "1.04", Decimal("0.01")) is False


class TestDiffTbCurrencyConsistent:
    """`_diff_tb` excludes non-EUR accounts so the comparison is EUR-consistent.

    A snapshot may store a USD account at its EUR carrying while the recompute
    returns native USD.  That spurious representation diff must be suppressed (the
    EUR value is checked in the balance-sheet section), while genuine EUR-account
    diffs still surface.
    """

    def test_non_eur_account_diff_suppressed(self):
        snap = [{"account_code": "4169", "period_debit": "9000.00", "period_credit": "0"}]
        curr = [{"account_code": "4169", "period_debit": "10000.00", "period_credit": "0"}]
        diffs: list[dict] = []
        _diff_tb(diffs, snap, curr, Decimal("0.01"), non_eur_accounts={"4169"})
        assert diffs == []

    def test_non_eur_account_diff_flagged_without_exclusion(self):
        snap = [{"account_code": "4169", "period_debit": "9000.00", "period_credit": "0"}]
        curr = [{"account_code": "4169", "period_debit": "10000.00", "period_credit": "0"}]
        diffs: list[dict] = []
        _diff_tb(diffs, snap, curr, Decimal("0.01"))  # default: no exclusions
        assert len(diffs) == 1 and diffs[0]["account_or_grid"] == "4169/closing_debit"

    def test_eur_account_diff_still_flagged(self):
        # An EUR account (e.g. 6149) with a genuine change is NOT excluded.
        snap = [{"account_code": "6149", "period_debit": "6000.00", "period_credit": "0"}]
        curr = [{"account_code": "6149", "period_debit": "6050.00", "period_credit": "0"}]
        diffs: list[dict] = []
        _diff_tb(diffs, snap, curr, Decimal("0.01"), non_eur_accounts={"4169"})
        assert len(diffs) == 1 and diffs[0]["delta"] == "50.00"


class TestTrialBalanceSnapshotsCompareMovements:
    """A closed year's trial balance is compared on the year's movements.

    Before the trial balance carried each year's opening forward, a later year
    opened at the takeover OUV alone. Such a snapshot's closings differ from
    today's on every balance-sheet account; its movements do not, and the
    balance-sheet section checks the closing position.
    """

    def test_an_opening_alone_is_no_difference(self):
        snap = [{"account_code": "550", "period_debit": "300", "period_credit": "0"}]
        curr = [{"account_code": "550", "period_debit": "300.00", "period_credit": "0"}]
        diffs: list[dict] = []
        _diff_tb(diffs, snap, curr, Decimal("0.01"))
        assert diffs == []

    def test_a_snapshot_closed_with_the_ouv_only_opening_stays_clean(self, year_db):
        import json

        from komptine.reports import journal_trial_balance, trial_balance
        from komptine.year_close import _serialize_dataclass

        close_year(year_db, 2025)
        create_journal_entry(
            year_db,
            "2026-02-01",
            "VEN",
            "Consulting",
            [
                JournalEntryLine("400", Decimal("300"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("300")),
            ],
        )
        year_db.commit()
        close_year(year_db, 2026, force_warnings=True)
        ouv_only = journal_trial_balance(year_db, "2026-01-01", "2026-12-31")
        carried = trial_balance(year_db, "2026-01-01", "2026-12-31")
        assert ouv_only != carried  # 400 opened at 0, and no 141 row, before
        year_db.execute(
            "UPDATE year_snapshots SET trial_balance_json = ? "
            "WHERE year = 2026 AND superseded_at IS NULL",
            (json.dumps([_serialize_dataclass(r) for r in ouv_only]),),
        )

        assert integrity_check(year_db, 2026)["is_clean"] is True


class TestEnforcementJournal:
    def test_create_blocked_in_closed_year(self, year_db):
        close_year(year_db, 2025)
        with pytest.raises(YearClosedError):
            create_journal_entry(
                year_db,
                "2025-04-01",
                "ACH",
                "Blocked",
                [
                    JournalEntryLine("6110", Decimal("100"), Decimal("0")),
                    JournalEntryLine("440", Decimal("0"), Decimal("100")),
                ],
            )

    def test_delete_blocked_in_closed_year(self, year_db):
        entry_id = create_journal_entry(
            year_db,
            "2025-07-01",
            "ACH",
            "Will be locked",
            [
                JournalEntryLine("6110", Decimal("200"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("200")),
            ],
        )
        year_db.commit()
        close_year(year_db, 2025)
        with pytest.raises(YearClosedError):
            delete_journal_entry(year_db, entry_id, "test delete")

    def test_update_blocked_in_closed_year(self, year_db):
        entry_id = create_journal_entry(
            year_db,
            "2025-07-01",
            "ACH",
            "Will be locked",
            [
                JournalEntryLine("6110", Decimal("200"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("200")),
            ],
        )
        year_db.commit()
        close_year(year_db, 2025)
        with pytest.raises(YearClosedError):
            update_journal_entry(
                year_db,
                entry_id,
                "2025-07-01",
                "ACH",
                "Updated",
                [
                    JournalEntryLine("6110", Decimal("300"), Decimal("0")),
                    JournalEntryLine("440", Decimal("0"), Decimal("300")),
                ],
            )

    def test_allowed_in_open_year(self, year_db):
        """Entries in a different (open) year should not be blocked."""
        close_year(year_db, 2025)
        entry_id = create_journal_entry(
            year_db,
            "2026-01-15",
            "ACH",
            "Next year is fine",
            [
                JournalEntryLine("6110", Decimal("100"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("100")),
            ],
        )
        assert entry_id > 0


class TestEnforcementMatching:
    def test_manual_match_blocked(self, year_db):
        from komptine.matching import manual_match

        add_account(year_db, "5500", "Banque principale", "asset")
        year_db.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, currency, tx_date, booking_date, amount, "
            "counterparty_name, account_code, import_batch) "
            "VALUES ('BE00TEST', 'EUR', '2025-05-01', '2025-05-01', "
            "'-100.00', 'Supplier', '5500', 'test')"
        )
        tx_id = year_db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        create_journal_entry(
            year_db,
            "2025-05-01",
            "ACH",
            "Book bank tx",
            [
                JournalEntryLine("6110", Decimal("100"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("100")),
            ],
            bank_transaction_id=tx_id,
        )
        year_db.execute(
            "INSERT INTO document_files (id, filename, content_type, file_size) "
            "VALUES ('filehash1', 'test.pdf', 'application/pdf', 1024)"
        )
        year_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, "
            "document_date, document_number, amount_excl_vat, vat_amount, "
            "amount_incl_vat, currency, source_file, file_key) "
            "VALUES ('dochash1', 'ch1', 'purchase_invoice', 'Supplier', "
            "'2025-05-01', 'INV-001', '100.00', '0', '100.00', 'EUR', 'test.pdf', 'filehash1')"
        )
        year_db.commit()

        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            manual_match(year_db, tx_id, "dochash1")

    def test_delete_allocation_blocked(self, year_db):
        from komptine.matching import delete_allocation

        add_account(year_db, "5500", "Banque principale", "asset")
        year_db.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, currency, tx_date, booking_date, amount, "
            "counterparty_name, account_code, import_batch) "
            "VALUES ('BE00TEST', 'EUR', '2025-05-01', '2025-05-01', "
            "'-100.00', 'Supplier', '5500', 'test')"
        )
        tx_id = year_db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        je_id = create_journal_entry(
            year_db,
            "2025-05-01",
            "ACH",
            "Book bank tx",
            [
                JournalEntryLine("6110", Decimal("100"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("100")),
            ],
            bank_transaction_id=tx_id,
        )
        year_db.execute(
            "INSERT INTO document_files (id, filename, content_type, file_size) "
            "VALUES ('filehash2', 'test.pdf', 'application/pdf', 1024)"
        )
        year_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, "
            "document_date, document_number, amount_excl_vat, vat_amount, "
            "amount_incl_vat, currency, source_file, file_key) "
            "VALUES ('dochash2', 'ch2', 'purchase_invoice', 'Supplier', "
            "'2025-05-01', 'INV-002', '100.00', '0', '100.00', 'EUR', 'test.pdf', 'filehash2')"
        )
        year_db.execute(
            "INSERT INTO allocations "
            "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
            "VALUES (?, 'dochash2', '100.00', ?)",
            (tx_id, je_id),
        )
        alloc_id = year_db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        year_db.commit()

        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            delete_allocation(year_db, alloc_id, username="tester", reason="wrong match")


# ---------------------------------------------------------------------------
# Helper to insert a bank TX in a given year
# ---------------------------------------------------------------------------


def _insert_bank_tx(conn, *, tx_date="2025-05-01", amount="-100.00", account_code="5500"):
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, tx_date, booking_date, amount, "
        "counterparty_name, account_code, import_batch) "
        "VALUES ('BE00TEST', 'EUR', ?, ?, ?, 'Supplier', ?, 'test')",
        (tx_date, tx_date, amount, account_code),
    )
    return conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]


def _insert_doc(conn, doc_id, *, date="2025-05-01"):
    conn.execute(
        "INSERT INTO document_files (id, filename, content_type, file_size) "
        f"VALUES ('{doc_id}', 'test.pdf', 'application/pdf', 1024)"
    )
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_date, document_number, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file, file_key) "
        f"VALUES ('{doc_id}', 'ch_{doc_id}', 'purchase_invoice', 'Supplier', "
        f"'{date}', 'INV-{doc_id}', '100.00', '0', '100.00', 'EUR', 'test.pdf', '{doc_id}')"
    )


# ---------------------------------------------------------------------------
# Enforcement: bank import
# ---------------------------------------------------------------------------


class TestEnforcementBankImport:
    def test_import_blocked_in_closed_year(self, year_db):
        """Bank import must reject transactions dated in a closed year."""
        from komptine.year_close import check_year_closed

        add_account(year_db, "5500", "Banque principale", "asset")
        year_db.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code) "
            "VALUES ('BE00IMPORT', 'EUR', '5500')"
        )
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        # Directly verify the guard logic: a year-closed check on 2025 raises
        with pytest.raises(YearClosedError):
            check_year_closed(year_db, 2025)


# ---------------------------------------------------------------------------
# Enforcement: documents
# ---------------------------------------------------------------------------


class TestEnforcementDocuments:
    def test_void_document_blocked(self, year_db):
        from komptine.documents import void_document

        _insert_doc(year_db, "voidtest1", date="2025-04-01")
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            void_document(year_db, "voidtest1", reason="test", username="test-user")

    def test_void_document_allowed_in_open_year(self, year_db):
        from komptine.documents import void_document

        _insert_doc(year_db, "voidtest2", date="2026-04-01")
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        void_document(year_db, "voidtest2", reason="test", username="test-user")


# ---------------------------------------------------------------------------
# Enforcement: fixed assets
# ---------------------------------------------------------------------------


class TestEnforcementFixedAssets:
    def test_add_asset_blocked(self, year_db):
        from komptine.fixed_assets import add_asset

        add_account(year_db, "2400", "Mobilier", "asset")
        add_account(year_db, "6302", "Dotations amort.", "expense")
        add_account(year_db, "2409", "Amort. mobilier", "asset")
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            add_asset(
                year_db,
                "Desk",
                "2400",
                "6302",
                "2409",
                acquisition_date="2025-06-01",
                acquisition_cost=Decimal("1000"),
                useful_life_years=5,
            )

    def test_void_asset_blocked(self, year_db):
        from komptine.fixed_assets import add_asset, void_asset

        add_account(year_db, "2400", "Mobilier", "asset")
        add_account(year_db, "6302", "Dotations amort.", "expense")
        add_account(year_db, "2409", "Amort. mobilier", "asset")

        # Booked as well as registered: a register asset the ledger lacks stops the close.
        create_journal_entry(
            year_db,
            "2025-06-01",
            "OD",
            "Desk",
            [
                JournalEntryLine("2400", Decimal("1000"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("1000")),
            ],
        )
        asset_id = add_asset(
            year_db,
            "Desk",
            "2400",
            "6302",
            "2409",
            acquisition_date="2025-06-01",
            acquisition_cost=Decimal("1000"),
            useful_life_years=5,
        )
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            void_asset(year_db, asset_id)

    def test_update_asset_financial_field_blocked(self, year_db):
        """A financial change to a closed-year asset is rejected, but a pure
        label/notes rename is allowed (non-financial metadata)."""
        from komptine.fixed_assets import add_asset, get_asset, update_asset

        add_account(year_db, "2400", "Mobilier", "asset")
        add_account(year_db, "6302", "Dotations amort.", "expense")
        add_account(year_db, "2409", "Amort. mobilier", "asset")

        # Booked as well as registered: a register asset the ledger lacks stops the close.
        create_journal_entry(
            year_db,
            "2025-06-01",
            "OD",
            "Desk",
            [
                JournalEntryLine("2400", Decimal("1000"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("1000")),
            ],
        )
        asset_id = add_asset(
            year_db,
            "Desk",
            "2400",
            "6302",
            "2409",
            acquisition_date="2025-06-01",
            acquisition_cost=Decimal("1000"),
            useful_life_years=5,
        )
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        # Financial field → still blocked.
        with pytest.raises(YearClosedError):
            update_asset(year_db, asset_id, acquisition_cost=Decimal("2000"))

        # Pure rename → allowed even though 2025 is closed.
        update_asset(year_db, asset_id, label="Updated Desk")
        assert get_asset(year_db, asset_id).label == "Updated Desk"


# ---------------------------------------------------------------------------
# Enforcement: positions
# ---------------------------------------------------------------------------


class TestEnforcementPositions:
    def test_create_position_blocked(self, year_db):
        from komptine.positions import create_position

        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            create_position(
                year_db,
                "550",
                "EUR",
                "2025-06-01",
                Decimal("100"),
                Decimal("1"),
                "frozen",
            )

    def test_void_position_blocked(self, year_db):
        from komptine.positions import create_position, void_position

        pos_id = create_position(
            year_db,
            "550",
            "EUR",
            "2025-06-01",
            Decimal("100"),
            Decimal("1"),
            "frozen",
        )
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            void_position(year_db, pos_id)

    def test_create_closure_blocked(self, year_db):
        from komptine.positions import create_closure, create_position

        pos_id = create_position(
            year_db,
            "550",
            "EUR",
            "2025-06-01",
            Decimal("100"),
            Decimal("1"),
            "frozen",
        )
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            create_closure(year_db, pos_id, "2025-12-31", Decimal("50"))


# ---------------------------------------------------------------------------
# Enforcement: implied VAT
# ---------------------------------------------------------------------------


class TestEnforcementImpliedVat:
    def test_set_implied_vat_blocked(self, year_db):
        from komptine.implied_vat import set_implied_vat

        add_account(year_db, "5500", "Banque principale", "asset")
        year_db.execute("INSERT INTO entities (name, entity_type) VALUES ('Supplier', 'supplier')")
        entity_id = year_db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]

        tx1 = _insert_bank_tx(year_db, tx_date="2025-03-01", amount="-50.00")
        tx2 = _insert_bank_tx(year_db, tx_date="2025-04-01", amount="-50.00")
        year_db.execute(
            "UPDATE bank_transactions SET entity_id = ? WHERE id IN (?, ?)",
            (entity_id, tx1, tx2),
        )
        # Source needs an allocation
        _insert_doc(year_db, "ivat_src", date="2025-03-01")
        year_db.execute(
            "UPDATE documents SET entity_id = ? WHERE id = 'ivat_src'",
            (entity_id,),
        )
        je_id = create_journal_entry(
            year_db,
            "2025-03-01",
            "ACH",
            "Source",
            [
                JournalEntryLine("6110", Decimal("50"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("50")),
            ],
            bank_transaction_id=tx1,
        )
        year_db.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, "
            "allocated_amount, journal_entry_id) VALUES (?, 'ivat_src', '50.00', ?)",
            (tx1, je_id),
        )
        # Book tx2 so readiness check passes
        create_journal_entry(
            year_db,
            "2025-04-01",
            "ACH",
            "Target",
            [
                JournalEntryLine("6110", Decimal("50"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("50")),
            ],
            bank_transaction_id=tx2,
        )
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            set_implied_vat(year_db, tx2, tx1)

    def test_clear_implied_vat_blocked(self, year_db):
        from komptine.implied_vat import clear_implied_vat, set_implied_vat

        add_account(year_db, "5500", "Banque principale", "asset")
        year_db.execute("INSERT INTO entities (name, entity_type) VALUES ('Supplier', 'supplier')")
        entity_id = year_db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]

        tx1 = _insert_bank_tx(year_db, tx_date="2025-03-01", amount="-50.00")
        tx2 = _insert_bank_tx(year_db, tx_date="2025-04-01", amount="-50.00")
        year_db.execute(
            "UPDATE bank_transactions SET entity_id = ? WHERE id IN (?, ?)",
            (entity_id, tx1, tx2),
        )
        _insert_doc(year_db, "ivat_clr", date="2025-03-01")
        year_db.execute(
            "UPDATE documents SET entity_id = ? WHERE id = 'ivat_clr'",
            (entity_id,),
        )
        je_id = create_journal_entry(
            year_db,
            "2025-03-01",
            "ACH",
            "Source",
            [
                JournalEntryLine("6110", Decimal("50"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("50")),
            ],
            bank_transaction_id=tx1,
        )
        year_db.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, "
            "allocated_amount, journal_entry_id) VALUES (?, 'ivat_clr', '50.00', ?)",
            (tx1, je_id),
        )
        # Book tx2 so readiness check passes
        create_journal_entry(
            year_db,
            "2025-04-01",
            "ACH",
            "Target",
            [
                JournalEntryLine("6110", Decimal("50"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("50")),
            ],
            bank_transaction_id=tx2,
        )
        set_implied_vat(year_db, tx2, tx1)
        year_db.commit()

        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            clear_implied_vat(year_db, tx2)


# ---------------------------------------------------------------------------
# Enforcement: offsets
# ---------------------------------------------------------------------------


class TestEnforcementOffsets:
    def test_create_offset_blocked(self, year_db):
        from komptine.matching import create_offset

        add_account(year_db, "5500", "Banque principale", "asset")
        year_db.execute("INSERT INTO entities (name, entity_type) VALUES ('Supplier', 'supplier')")
        entity_id = year_db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]

        tx1 = _insert_bank_tx(year_db, tx_date="2025-03-01", amount="-100.00")
        tx2 = _insert_bank_tx(year_db, tx_date="2025-04-01", amount="100.00")
        year_db.execute(
            "UPDATE bank_transactions SET entity_id = ? WHERE id IN (?, ?)",
            (entity_id, tx1, tx2),
        )
        # Book both TXs so readiness check passes
        create_journal_entry(
            year_db,
            "2025-03-01",
            "ACH",
            "Debit",
            [
                JournalEntryLine("6110", Decimal("100"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("100")),
            ],
            bank_transaction_id=tx1,
        )
        create_journal_entry(
            year_db,
            "2025-04-01",
            "ACH",
            "Credit",
            [
                JournalEntryLine("5500", Decimal("100"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("100")),
            ],
            bank_transaction_id=tx2,
        )
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            create_offset(year_db, tx1, tx2, username="test")

    def test_delete_offset_blocked(self, year_db):
        from komptine.matching import create_offset, delete_offset

        add_account(year_db, "5500", "Banque principale", "asset")
        year_db.execute("INSERT INTO entities (name, entity_type) VALUES ('Supplier', 'supplier')")
        entity_id = year_db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]

        tx1 = _insert_bank_tx(year_db, tx_date="2025-03-01", amount="-100.00")
        tx2 = _insert_bank_tx(year_db, tx_date="2025-04-01", amount="100.00")
        year_db.execute(
            "UPDATE bank_transactions SET entity_id = ? WHERE id IN (?, ?)",
            (entity_id, tx1, tx2),
        )
        # Book both TXs so readiness check passes
        create_journal_entry(
            year_db,
            "2025-03-01",
            "ACH",
            "Debit",
            [
                JournalEntryLine("6110", Decimal("100"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("100")),
            ],
            bank_transaction_id=tx1,
        )
        create_journal_entry(
            year_db,
            "2025-04-01",
            "ACH",
            "Credit",
            [
                JournalEntryLine("5500", Decimal("100"), Decimal("0")),
                # Same counterpart account as tx1: an offset pair must net
                # inside one account (account-symmetry guard in create_offset).
                JournalEntryLine("6110", Decimal("0"), Decimal("100")),
            ],
            bank_transaction_id=tx2,
        )
        create_offset(year_db, tx1, tx2, username="test")
        offset_id = year_db.execute(
            "SELECT id FROM bank_transaction_offsets ORDER BY id DESC LIMIT 1"
        ).fetchone()["id"]
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            delete_offset(year_db, offset_id, username="test")


# ---------------------------------------------------------------------------
# Enforcement: VAT submissions
# ---------------------------------------------------------------------------


class TestEnforcementVatSubmissions:
    def test_import_marker_blocked(self, year_db):
        import json
        import tempfile
        from pathlib import Path

        from komptine.vat import import_submission

        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        data = {
            "year": 2025,
            "period": 1,
            "period_type": "quarter",
            "submission_date": "",
            "grids": {},
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(data, f)
            path = Path(f.name)

        with pytest.raises(YearClosedError):
            import_submission(year_db, path)

    def test_update_marker_blocked(self, year_db):
        import json
        import tempfile
        from pathlib import Path

        from komptine.vat import import_submission, update_submission

        data = {
            "year": 2025,
            "period": 1,
            "period_type": "quarter",
            "submission_date": "",
            "grids": {},
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(data, f)
            path = Path(f.name)
        import_submission(year_db, path)
        year_db.commit()

        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            update_submission(year_db, 2025, 1, notes="Updated")


# ---------------------------------------------------------------------------
# Enforcement: accruals
# ---------------------------------------------------------------------------


class TestEnforcementAccruals:
    def test_create_accrual_blocked(self, year_db):
        from komptine.year_close import create_accrual

        add_account(year_db, "5500", "Banque principale", "asset")
        add_account(year_db, "490", "Charges à reporter", "asset")
        tx_id = _insert_bank_tx(year_db, tx_date="2025-11-01", amount="-1200.00")
        create_journal_entry(
            year_db,
            "2025-11-01",
            "ACH",
            "Insurance",
            [
                JournalEntryLine("6110", Decimal("1200"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("1200")),
            ],
            bank_transaction_id=tx_id,
        )
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            create_accrual(
                year_db, tx_id, "forward", Decimal("50"), username="tester", reason="cover period"
            )

    def test_delete_accrual_blocked(self, year_db):
        from komptine.year_close import create_accrual, delete_accrual

        add_account(year_db, "5500", "Banque principale", "asset")
        add_account(year_db, "490", "Charges à reporter", "asset")
        tx_id = _insert_bank_tx(year_db, tx_date="2025-11-01", amount="-1200.00")
        create_journal_entry(
            year_db,
            "2025-11-01",
            "ACH",
            "Insurance",
            [
                JournalEntryLine("6110", Decimal("1200"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("1200")),
            ],
            bank_transaction_id=tx_id,
        )
        accrual = create_accrual(
            year_db, tx_id, "forward", Decimal("50"), username="tester", reason="cover period"
        )
        year_db.commit()

        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            delete_accrual(year_db, accrual["id"], username="tester", reason="test")


# ---------------------------------------------------------------------------
# Enforcement: wage redistribution
# ---------------------------------------------------------------------------


class TestEnforcementWageRedistribution:
    def test_create_wage_redistribution_blocked(self, year_db):
        from komptine.year_close import create_wage_redistribution

        add_account(year_db, "5500", "Banque", "asset")
        add_account(year_db, "62", "Rémunérations", "expense")
        add_account(year_db, "6200", "Salaires bruts", "expense")
        create_journal_entry(
            year_db,
            "2025-06-15",
            "ACH",
            "Wages",
            [
                JournalEntryLine("62", Decimal("5000"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("5000")),
            ],
        )
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            create_wage_redistribution(
                year_db,
                2025,
                [{"account": "6200", "amount": "5000"}],
            )

    def test_delete_wage_redistribution_blocked(self, year_db):
        from komptine.year_close import (
            create_wage_redistribution,
            delete_wage_redistribution,
        )

        add_account(year_db, "5500", "Banque", "asset")
        add_account(year_db, "62", "Rémunérations", "expense")
        add_account(year_db, "6200", "Salaires bruts", "expense")
        create_journal_entry(
            year_db,
            "2025-06-15",
            "ACH",
            "Wages",
            [
                JournalEntryLine("62", Decimal("5000"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("5000")),
            ],
        )
        create_wage_redistribution(
            year_db,
            2025,
            [{"account": "6200", "amount": "5000"}],
        )
        year_db.commit()
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(YearClosedError):
            delete_wage_redistribution(year_db, 2025)


class TestWageRedistributionVat:
    """Management-fee VAT carried by the wage redistribution flows to the return."""

    def _setup_62(self, conn):
        add_account(conn, "550b", "Banque", "asset")
        add_account(conn, "62", "Rémunérations", "expense")
        add_account(conn, "6182", "Honoraires consultants", "expense")
        add_account(conn, "411", "TVA à récupérer", "asset")
        # Gross payroll cash booked to 62 (as bundled bank payments would be).
        create_journal_entry(
            conn,
            "2025-06-15",
            "ACH",
            "Salaires Exemple",
            [
                JournalEntryLine("62", Decimal("5000"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("5000")),
            ],
        )
        conn.commit()

    def test_books_411_and_feeds_vat_return(self, year_db):
        from komptine.vat import compute_vat_return, vat_grid_detail
        from komptine.year_close import (
            create_wage_redistribution,
            get_wage_redistribution,
        )

        self._setup_62(year_db)

        # 6182 net (4790) + 411 VAT (210) = 5000 (the 62 balance).
        result = create_wage_redistribution(
            year_db,
            2025,
            [{"account": "6182", "amount": "4790"}],
            vat_lines=[{"vat_grid_code": "82", "base_amount": "1000", "vat_amount": "210"}],
        )
        assert result["management_fee_vat"] == "210"

        # The OD entry books a real 411 debit line.
        wr = get_wage_redistribution(year_db, 2025)
        line_411 = [ln for ln in wr["lines"] if ln["account"] == "411"]
        assert len(line_411) == 1
        assert Decimal(line_411[0]["debit"]) == Decimal("210")
        assert wr["vat_lines"] == [
            {"vat_grid_code": "82", "base_amount": "1000", "vat_amount": "210"}
        ]

        # Recognized in Q4 (the redistribution entry is dated 2025-12-31).
        q4 = compute_vat_return(year_db, 2025, 4, "quarter")
        assert q4.grids["82"] == Decimal("1000")
        assert q4.grids["59"] == Decimal("210")

        # Not recognized in earlier quarters.
        q1 = compute_vat_return(year_db, 2025, 1, "quarter")
        assert q1.grids["82"] == Decimal("0")
        assert q1.grids["59"] == Decimal("0")

        # Grid-detail surfaces it in both grid 82 (base) and grid 59 (VAT),
        # without double-counting the 411 line.
        base_items = vat_grid_detail(year_db, 2025, 4, "82", "quarter")
        assert len(base_items) == 1
        assert base_items[0].source == "wage_vat"
        assert base_items[0].base_amount == Decimal("1000")

        vat_items = vat_grid_detail(year_db, 2025, 4, "59", "quarter")
        assert sum(i.grid_contribution for i in vat_items) == Decimal("210")

    def test_delete_removes_vat_lines(self, year_db):
        from komptine.vat import compute_vat_return
        from komptine.year_close import (
            create_wage_redistribution,
            delete_wage_redistribution,
        )

        self._setup_62(year_db)
        create_wage_redistribution(
            year_db,
            2025,
            [{"account": "6182", "amount": "4790"}],
            vat_lines=[{"vat_grid_code": "82", "base_amount": "1000", "vat_amount": "210"}],
        )
        delete_wage_redistribution(year_db, 2025)

        rows = year_db.execute("SELECT COUNT(*) AS c FROM wage_redistribution_vat").fetchone()
        assert rows["c"] == 0
        assert compute_vat_return(year_db, 2025, 4, "quarter").grids["59"] == Decimal("0")

    def test_rejects_non_input_grid(self, year_db):
        from komptine.year_close import create_wage_redistribution

        self._setup_62(year_db)
        with pytest.raises(KomptineError, match="purchase input grid"):
            create_wage_redistribution(
                year_db,
                2025,
                [{"account": "6182", "amount": "4790"}],
                vat_lines=[{"vat_grid_code": "54", "base_amount": "1000", "vat_amount": "210"}],
            )


# ---------------------------------------------------------------------------
# Wage reconciliation (document-driven)
# ---------------------------------------------------------------------------


class TestWageReconciliation:
    """Documents are the source of truth; gaps are findings, never absorbed."""

    def _insert_bank_tx(self, conn, tx_id, date, amount, entity_id):
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, currency, tx_date, booking_date, amount, "
            "counterparty_name, account_code, entity_id, import_batch) "
            "VALUES (?, 'BE00TEST', 'EUR', ?, ?, ?, 'CP', '5500', ?, 'test')",
            (tx_id, date, date, amount, entity_id),
        )

    def _insert_doc(self, conn, doc_id, date, amount, description, entity_id):
        conn.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, "
            "document_date, document_number, amount_excl_vat, vat_amount, "
            "amount_incl_vat, currency, source_file, description, entity_id) "
            "VALUES (?, ?, 'purchase_invoice', 'Exemple', ?, ?, ?, '0', ?, "
            "'EUR', 't.pdf', ?, ?)",
            (doc_id, doc_id, date, doc_id, amount, amount, description, entity_id),
        )

    def _setup(self, conn):
        add_account(conn, "5500", "Banque", "asset")
        add_account(conn, "62", "Rémunérations", "expense")
        add_account(conn, "6200", "Salaires bruts", "expense")
        add_account(conn, "615", "Sous-traitants", "expense")
        add_account(conn, "6130", "Frais de restaurant", "expense")
        conn.execute(
            "INSERT INTO entities (id, name, entity_type) VALUES (900, 'Exemple', 'supplier')"
        )
        conn.execute(
            "INSERT INTO entities (id, name, entity_type) VALUES (901, 'Loueur', 'supplier')"
        )
        conn.execute("INSERT INTO company_info (key, value) VALUES ('payroll_entity_id', '900')")

        # Pay slips (payroll-entity documents = source of truth).
        self._insert_doc(
            conn, "slipA", "2025-02-10", "600.00", "Loonbrief januari 2025 - netto", 900
        )
        self._insert_doc(
            conn, "slipB", "2025-03-10", "1200.00", "Loonbrief - Eindejaarspremie", 900
        )
        self._insert_doc(conn, "slipC", "2025-04-10", "999.99", "Loonbrief april 2025 - netto", 900)
        # Fee invoice (has a VAT line).
        self._insert_doc(
            conn, "fee1", "2025-05-01", "121.00", "Frais de gestion secrétariat social", 900
        )
        conn.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES ('fee1', '0.21', '100.00', '21.00', '82')"
        )

        # Cash: slip A paid and booked on 62 (correct).
        self._insert_bank_tx(conn, 801, "2025-02-12", "-600.00", 900)
        create_journal_entry(
            conn,
            "2025-02-12",
            "FIN",
            "Bank: Exemple",
            [
                JournalEntryLine("62", Decimal("600.00"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("600.00")),
            ],
            bank_transaction_id=801,
        )
        # Slip B paid under the WRONG entity and booked to 615 (the failure mode).
        self._insert_bank_tx(conn, 802, "2025-03-15", "-1200.00", 901)
        create_journal_entry(
            conn,
            "2025-03-15",
            "FIN",
            "Bank: Loueur",
            [
                JournalEntryLine("615", Decimal("1200.00"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("1200.00")),
            ],
            bank_transaction_id=802,
        )
        # Slip C: never paid (no cash anywhere).
        # Payroll-entity payment booked outside 62.
        self._insert_bank_tx(conn, 803, "2025-06-01", "-50.00", 900)
        create_journal_entry(
            conn,
            "2025-06-01",
            "FIN",
            "Bank: Exemple",
            [
                JournalEntryLine("6130", Decimal("50.00"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("50.00")),
            ],
            bank_transaction_id=803,
        )
        conn.commit()

    def test_reconciliation_finds_all_gap_items(self, year_db):
        from komptine.year_close import wage_reconciliation

        self._setup(year_db)
        recon = wage_reconciliation(year_db, 2025)

        by_id = {s["document_id"]: s for s in recon["pay_slips"]}
        assert by_id["slipA"]["status"] == "matched_62"
        assert by_id["slipB"]["status"] == "matched_outside_62"
        assert by_id["slipB"]["matches"][0]["booked_account"] == "615"
        assert by_id["slipC"]["status"] == "unmatched"
        assert [d["document_id"] for d in recon["fee_invoices"]] == ["fee1"]

        outside = recon["payroll_cash_outside_62"]
        assert [t["bank_transaction_id"] for t in outside] == [803]
        assert outside[0]["booked_account"] == "6130"

        # 62 carries slip A's payment; no redistribution booked → residual.
        assert recon["residual_62"] == "600.00"

        kinds = {(i["item_type"], i["ref_id"]) for i in recon["unexplained"]}
        assert kinds == {
            ("document", "slipB"),
            ("document", "slipC"),
            ("bank_tx", "803"),
            ("residual", "residual"),
        }
        assert recon["is_clean"] is False
        assert recon["explained"] == []

    def test_waiver_moves_item_to_explained(self, year_db):
        from komptine.year_close import (
            create_wage_reconciliation_waiver,
            delete_wage_reconciliation_waiver,
            wage_reconciliation,
        )

        self._setup(year_db)
        wid = create_wage_reconciliation_waiver(
            year_db,
            2025,
            "document",
            "slipC",
            "999.99",
            "Unpaid at year end; settled in 2026 — accrual booked",
            "tester",
        )
        recon = wage_reconciliation(year_db, 2025)
        assert ("document", "slipC") not in {
            (i["item_type"], i["ref_id"]) for i in recon["unexplained"]
        }
        assert len(recon["explained"]) == 1
        assert recon["explained"][0]["waiver"]["validated_by"] == "tester"
        assert recon["is_clean"] is False  # other items remain

        delete_wage_reconciliation_waiver(year_db, wid)
        recon = wage_reconciliation(year_db, 2025)
        assert recon["explained"] == []

    def _minimal_62_year(self, conn, amount="400.00", date="2024-01-15"):
        """Class-62 cash, no pay slips, no redistribution."""
        add_account(conn, "5500", "Banque", "asset")
        add_account(conn, "62", "Rémunérations", "expense")
        conn.execute(
            "INSERT INTO entities (id, name, entity_type) VALUES (900, 'Exemple', 'supplier')"
        )
        conn.execute("INSERT INTO company_info (key, value) VALUES ('payroll_entity_id', '900')")
        create_journal_entry(
            conn,
            date,
            "FIN",
            "Bank: Exemple",
            [
                JournalEntryLine("62", Decimal(amount), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal(amount)),
            ],
        )
        conn.commit()

    def test_no_payroll_declaration_explains_the_62_residual(self, year_db):
        """Declaring a year payroll-free answers the residual it was declared about.

        `declare_no_payroll_year` refuses a year with no class-62 activity and one
        that already has a redistribution, so every legitimate declaration sits on
        a year whose whole 62 balance IS the residual — the page does not report
        that amount as unexplained while its own declaration panel explains it.
        """
        from komptine.year_close import declare_no_payroll_year, wage_reconciliation

        self._minimal_62_year(year_db)

        recon = wage_reconciliation(year_db, 2024)
        assert recon["residual_62"] == "400.00"
        assert [i["item_type"] for i in recon["unexplained"]] == ["residual"]

        declare_no_payroll_year(
            year_db,
            2024,
            explanation="Payments on 62 that are not wages; no staff",
            validated_by="tester",
        )

        recon = wage_reconciliation(year_db, 2024)
        assert recon["unexplained"] == []
        assert recon["is_clean"] is True
        assert len(recon["explained"]) == 1
        waiver = recon["explained"][0]["waiver"]
        assert waiver["item_type"] == "no_payroll"
        assert waiver["validated_by"] == "tester"
        assert "no staff" in waiver["explanation"]
        # The residual itself is still reported — explained, never erased.
        assert recon["residual_62"] == "400.00"

    def test_no_payroll_cover_is_capped_at_the_declared_amount(self, year_db):
        """62 cash beyond what was declared stays unexplained — never absorbed."""
        from komptine.year_close import declare_no_payroll_year, wage_reconciliation

        self._minimal_62_year(year_db)
        declare_no_payroll_year(
            year_db, 2024, explanation="No staff in 2024", validated_by="tester"
        )
        assert wage_reconciliation(year_db, 2024)["is_clean"] is True

        # More 62 cash appears after the answer was given.
        create_journal_entry(
            year_db,
            "2024-06-01",
            "FIN",
            "Bank: Exemple",
            [
                JournalEntryLine("62", Decimal("100.00"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("100.00")),
            ],
        )
        year_db.commit()

        recon = wage_reconciliation(year_db, 2024)
        assert recon["residual_62"] == "500.00"
        assert recon["is_clean"] is False
        assert [i["item_type"] for i in recon["unexplained"]] == ["residual"]
        detail = recon["unexplained"][0]["detail"]
        assert "declared payroll-free for 400.00" in detail
        assert "leaves 100.00 unexplained" in detail

    def test_withdrawing_no_payroll_declaration_restores_the_residual(self, year_db):
        from komptine.year_close import (
            clear_no_payroll_declaration,
            declare_no_payroll_year,
            wage_reconciliation,
        )

        self._minimal_62_year(year_db)
        declare_no_payroll_year(
            year_db, 2024, explanation="No staff in 2024", validated_by="tester"
        )
        assert wage_reconciliation(year_db, 2024)["is_clean"] is True

        clear_no_payroll_declaration(year_db, 2024)
        recon = wage_reconciliation(year_db, 2024)
        assert recon["is_clean"] is False
        assert [i["item_type"] for i in recon["unexplained"]] == ["residual"]
        assert recon["explained"] == []

    def test_no_payroll_does_not_explain_other_gap_items(self, year_db):
        """The declaration answers the 62 residual only, not documents or cash."""
        from komptine.year_close import declare_no_payroll_year, wage_reconciliation

        self._setup(year_db)
        declare_no_payroll_year(
            year_db, 2025, explanation="Stated for the residual only", validated_by="tester"
        )

        recon = wage_reconciliation(year_db, 2025)
        kinds = {(i["item_type"], i["ref_id"]) for i in recon["unexplained"]}
        assert ("residual", "residual") not in kinds
        assert kinds == {
            ("document", "slipB"),
            ("document", "slipC"),
            ("bank_tx", "803"),
        }
        assert recon["is_clean"] is False

    def test_waiver_validation(self, year_db):
        from komptine.year_close import (
            create_wage_reconciliation_waiver,
            delete_wage_reconciliation_waiver,
        )

        self._setup(year_db)
        with pytest.raises(KomptineError, match="item_type"):
            create_wage_reconciliation_waiver(year_db, 2025, "nonsense", "x", "1", "why", "tester")
        with pytest.raises(KomptineError, match="explanation"):
            create_wage_reconciliation_waiver(year_db, 2025, "document", "x", "1", "   ", "tester")
        with pytest.raises(KomptineError, match="not found"):
            delete_wage_reconciliation_waiver(year_db, 424242)

    def test_generic_revoke_refuses_a_no_payroll_declaration(self, year_db):
        """One writer per fact, on the way out as on the way in.

        The declaration is stored as a waiver row, so revoking it by id would
        delete the company's standing "this year paid no wages" answer through a
        route that neither names it nor runs its guards.
        """
        from komptine.year_close import (
            declare_no_payroll_year,
            delete_wage_reconciliation_waiver,
            load_no_payroll_declaration,
        )

        self._minimal_62_year(year_db)
        waiver_id = declare_no_payroll_year(
            year_db, 2024, explanation="No staff in 2024", validated_by="tester"
        )

        with pytest.raises(KomptineError, match="no-payroll declaration"):
            delete_wage_reconciliation_waiver(year_db, waiver_id)
        # Refused means untouched — and it still names the right way out.
        assert load_no_payroll_declaration(year_db, 2024) is not None

    def test_generic_revoke_refusal_names_the_right_surface(self, year_db):
        from komptine.year_close import declare_no_payroll_year, delete_wage_reconciliation_waiver

        self._minimal_62_year(year_db)
        waiver_id = declare_no_payroll_year(
            year_db, 2024, explanation="No staff in 2024", validated_by="tester"
        )

        with pytest.raises(KomptineError) as exc:
            delete_wage_reconciliation_waiver(year_db, waiver_id)
        message = str(exc.value)
        assert "clear_no_payroll_declaration(conn, 2024)" in message
        assert "clear-no-payroll --year 2024" in message
        assert "/wage-reconciliation/no-payroll/2024" in message

    def test_dedicated_clear_still_withdraws_the_declaration(self, year_db):
        """The guard must not lock the door on the writer that owns the fact."""
        from komptine.year_close import (
            clear_no_payroll_declaration,
            declare_no_payroll_year,
            load_no_payroll_declaration,
        )

        self._minimal_62_year(year_db)
        declare_no_payroll_year(
            year_db, 2024, explanation="No staff in 2024", validated_by="tester"
        )
        clear_no_payroll_declaration(year_db, 2024)
        assert load_no_payroll_declaration(year_db, 2024) is None

    def test_generic_revoke_still_works_on_ordinary_waivers(self, year_db):
        from komptine.year_close import (
            create_wage_reconciliation_waiver,
            delete_wage_reconciliation_waiver,
            wage_reconciliation,
        )

        self._setup(year_db)
        waiver_id = create_wage_reconciliation_waiver(
            year_db, 2025, "document", "slipC", "999.99", "Settled in 2026", "tester"
        )
        delete_wage_reconciliation_waiver(year_db, waiver_id)
        assert wage_reconciliation(year_db, 2025)["explained"] == []

    def test_create_redistribution_reports_residual(self, year_db):
        """The entry is sized by the documents, never by the 62 balance."""
        from komptine.year_close import create_wage_redistribution

        self._setup(year_db)
        # Documented breakdown says 500 — 62 actually carries 600.00.
        result = create_wage_redistribution(year_db, 2025, [{"account": "6200", "amount": "500"}])
        assert result["credit_62"] == "500"
        assert result["residual_62"] == "100.00"

        line = year_db.execute(
            "SELECT CAST(credit AS TEXT) AS c FROM journal_entry_lines "
            "WHERE entry_id = ? AND account_code = '62'",
            (result["entry_id"],),
        ).fetchone()
        assert Decimal(line["c"]) == Decimal("500")

    def test_reconciliation_requires_payroll_entity(self, year_db):
        from komptine.year_close import wage_reconciliation

        with pytest.raises(KomptineError, match="payroll entity"):
            wage_reconciliation(year_db, 2025)


class TestWageReconciliationLongFirstExercise:
    """A merged long first exercise reconciles once, over the whole exercise.

    The ventilation is a single year-end entry covering every member year, so
    reconciling a member year on its own splits one fact into two: the first year
    would report an amount left on 62 and the second the same amount negative,
    and the explanation for a first-year transaction would be filed under
    whichever half's page surfaced it.
    """

    def _setup(self, conn):
        add_account(conn, "5500", "Banque", "asset")
        add_account(conn, "62", "Rémunérations", "expense")
        add_account(conn, "618", "Rémunérations tiers", "expense")
        conn.execute(
            "INSERT INTO entities (id, name, entity_type) VALUES (900, 'Exemple', 'supplier')"
        )
        conn.execute("INSERT INTO company_info (key, value) VALUES ('payroll_entity_id', '900')")
        # The long first exercise: 2018 and 2019 are ONE fiscal period.
        conn.execute(
            "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2018, 2019]]')"
        )

        def bank_tx(tx_id, date, amount):
            conn.execute(
                "INSERT INTO bank_transactions "
                "(id, bank_account, currency, tx_date, booking_date, amount, "
                "counterparty_name, account_code, entity_id, import_batch) "
                "VALUES (?, 'BE00TEST', 'EUR', ?, ?, ?, 'Exemple', '5500', 900, 'test')",
                (tx_id, date, date, amount),
            )

        # 2018 half: payroll cash on 62, no ventilation yet.
        bank_tx(801, "2018-11-26", "-1000.00")
        create_journal_entry(
            conn,
            "2018-11-26",
            "FIN",
            "Bank: Exemple",
            [
                JournalEntryLine("62", Decimal("1000.00"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("1000.00")),
            ],
            bank_transaction_id=801,
        )
        # A payroll-entity payment booked outside 62, dated in the 2018 half.
        bank_tx(803, "2018-08-14", "-95.00")
        create_journal_entry(
            conn,
            "2018-08-14",
            "FIN",
            "Bank: Exemple",
            [
                JournalEntryLine("618", Decimal("95.00"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("95.00")),
            ],
            bank_transaction_id=803,
        )
        # 2019 half: more cash, then ONE ventilation clearing the whole exercise.
        bank_tx(802, "2019-05-11", "-500.00")
        create_journal_entry(
            conn,
            "2019-05-11",
            "FIN",
            "Bank: Exemple",
            [
                JournalEntryLine("62", Decimal("500.00"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("500.00")),
            ],
            bank_transaction_id=802,
        )
        create_journal_entry(
            conn,
            "2019-12-31",
            "OD",
            "Ventilation rémunérations 2018–2019",
            [
                JournalEntryLine("618", Decimal("1500.00"), Decimal("0")),
                JournalEntryLine("62", Decimal("0"), Decimal("1500.00")),
            ],
        )
        conn.commit()

    def test_both_member_years_report_the_same_exercise(self, year_db):
        from komptine.year_close import wage_reconciliation

        self._setup(year_db)
        first = wage_reconciliation(year_db, 2018)
        end = wage_reconciliation(year_db, 2019)

        # Same window, same waiver namespace, whichever half is asked.
        for recon in (first, end):
            assert recon["exercise"] == [2018, 2019]
            assert recon["waiver_year"] == 2019
            assert (recon["from_date"], recon["to_date"]) == ("2018-01-01", "2019-12-31")
            # The ventilation covers the exercise: nothing is left on 62.
            assert recon["residual_62"] == "0.00"

        assert {(i["item_type"], i["ref_id"]) for i in first["unexplained"]} == {
            (i["item_type"], i["ref_id"]) for i in end["unexplained"]
        }
        # Only the genuine finding survives — never a residual on either half.
        assert {(i["item_type"], i["ref_id"]) for i in first["unexplained"]} == {("bank_tx", "803")}

    def test_waiver_from_either_half_explains_both(self, year_db):
        """The year the user was looking at must not decide where it is filed."""
        from komptine.year_close import create_wage_reconciliation_waiver, wage_reconciliation

        self._setup(year_db)
        # Waive from the FIRST half's page — the transaction is dated there.
        create_wage_reconciliation_waiver(
            year_db,
            2018,
            "bank_tx",
            "803",
            "-95.00",
            "Frais administratifs — hors paie",
            "tester",
        )
        stored = year_db.execute(
            "SELECT year FROM wage_reconciliation_waivers WHERE ref_id = '803'"
        ).fetchone()
        assert stored["year"] == 2019  # normalised to the exercise end year

        for year in (2018, 2019):
            recon = wage_reconciliation(year_db, year)
            assert recon["unexplained"] == []
            assert recon["is_clean"] is True
            assert len(recon["explained"]) == 1

    def test_single_year_exercise_is_unaffected(self, year_db):
        from komptine.year_close import wage_reconciliation

        self._setup(year_db)
        recon = wage_reconciliation(year_db, 2022)
        assert recon["exercise"] == [2022]
        assert recon["waiver_year"] == 2022
        assert (recon["from_date"], recon["to_date"]) == ("2022-01-01", "2022-12-31")


class TestNoPayrollDeclaration:
    """Whether a company paid wages in a year is answered by the user, not derived."""

    def _book_62(self, conn, date: str, amount: str) -> None:
        if not conn.execute("SELECT 1 FROM accounts WHERE code = '62'").fetchone():
            add_account(conn, "62", "Rémunérations", "expense")
        create_journal_entry(
            conn,
            date,
            "FIN",
            "Bank: Exemple",
            [
                JournalEntryLine("62", Decimal(amount), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal(amount)),
            ],
        )
        conn.commit()

    def test_declare_and_read_back(self, year_db):
        from komptine.year_close import declare_no_payroll_year, load_no_payroll_declaration

        self._book_62(year_db, "2025-03-01", "900")
        assert load_no_payroll_declaration(year_db, 2025) is None

        declare_no_payroll_year(
            year_db,
            2025,
            explanation="Payments on 62 that are not wages",
            validated_by="tester",
        )
        declaration = load_no_payroll_declaration(year_db, 2025)
        assert declaration["validated_by"] == "tester"
        assert declaration["amount"] == "900"  # what the books showed when answered
        assert "not wages" in declaration["explanation"]

    def test_declaration_requires_a_reason(self, year_db):
        from komptine.year_close import declare_no_payroll_year

        self._book_62(year_db, "2025-03-01", "900")
        with pytest.raises(KomptineError, match="reason"):
            declare_no_payroll_year(year_db, 2025, explanation="   ", validated_by="tester")

    def test_declaration_refused_without_62_activity(self, year_db):
        from komptine.year_close import declare_no_payroll_year

        with pytest.raises(KomptineError, match="nothing to declare"):
            declare_no_payroll_year(year_db, 2025, explanation="No staff", validated_by="tester")

    def test_declaration_refused_when_the_year_was_redistributed(self, year_db):
        from komptine.year_close import create_wage_redistribution, declare_no_payroll_year

        add_account(year_db, "6200", "Rémunérations", "expense")
        self._book_62(year_db, "2025-03-01", "5000")
        create_wage_redistribution(year_db, 2025, [{"account": "6200", "amount": "5000"}])

        with pytest.raises(KomptineError, match="pay wages"):
            declare_no_payroll_year(year_db, 2025, explanation="No staff", validated_by="tester")

    def test_restating_requires_clearing_first(self, year_db):
        from komptine.year_close import (
            clear_no_payroll_declaration,
            declare_no_payroll_year,
            load_no_payroll_declaration,
        )

        self._book_62(year_db, "2025-03-01", "900")
        declare_no_payroll_year(year_db, 2025, explanation="No staff", validated_by="tester")
        with pytest.raises(KomptineError, match="already declared"):
            declare_no_payroll_year(
                year_db, 2025, explanation="Other reason", validated_by="tester"
            )

        clear_no_payroll_declaration(year_db, 2025)
        assert load_no_payroll_declaration(year_db, 2025) is None
        with pytest.raises(KomptineError, match="not declared"):
            clear_no_payroll_declaration(year_db, 2025)

        declare_no_payroll_year(year_db, 2025, explanation="Other reason", validated_by="tester")
        assert load_no_payroll_declaration(year_db, 2025)["explanation"] == "Other reason"

    def test_generic_waiver_writer_refuses_the_type(self, year_db):
        """One writer per fact: the guards live in declare_no_payroll_year()."""
        from komptine.year_close import NO_PAYROLL_ITEM_TYPE, create_wage_reconciliation_waiver

        self._book_62(year_db, "2025-03-01", "900")
        with pytest.raises(KomptineError, match="declare_no_payroll_year"):
            create_wage_reconciliation_waiver(
                year_db, 2025, NO_PAYROLL_ITEM_TYPE, "62", "900", "No staff", "tester"
            )

    def test_declaration_does_not_pollute_the_reconciliation(self, year_db):
        """A year-level answer is not a gap-item waiver."""
        from komptine.year_close import declare_no_payroll_year, list_wage_reconciliation_waivers

        self._book_62(year_db, "2025-03-01", "900")
        declare_no_payroll_year(year_db, 2025, explanation="No staff", validated_by="tester")
        types = {w["item_type"] for w in list_wage_reconciliation_waivers(year_db, 2025)}
        assert types == {"no_payroll"}

    def test_class62_activity_is_gross_movement_per_year(self, year_db):
        """A cleared year still shows what flowed through it."""
        from komptine.year_close import class62_activity

        self._book_62(year_db, "2024-03-01", "900")
        self._book_62(year_db, "2025-03-01", "5000")
        create_journal_entry(
            year_db,
            "2025-12-31",
            "OD",
            "Ventilation",
            [
                JournalEntryLine("6110", Decimal("5000"), Decimal("0")),
                JournalEntryLine("62", Decimal("0"), Decimal("5000")),
            ],
        )
        year_db.commit()

        assert class62_activity(year_db) == {
            2024: Decimal("900"),
            2025: Decimal("10000"),
        }
        assert class62_activity(year_db, 2024) == {2024: Decimal("900")}


# ---------------------------------------------------------------------------
# DB trigger safety net
# ---------------------------------------------------------------------------


class TestDbTriggers:
    def test_trigger_blocks_journal_insert(self, year_db):
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(Exception, match="Cannot modify a closed fiscal year"):
            year_db.execute(
                "INSERT INTO journal_entries "
                "(entry_date, journal_code, description) "
                "VALUES ('2025-07-01', 'ACH', 'Trigger test')"
            )

    def test_trigger_blocks_journal_delete(self, year_db):
        entry_row = year_db.execute(
            "SELECT id FROM journal_entries WHERE entry_date LIKE '2025%' LIMIT 1"
        ).fetchone()
        close_year(year_db, 2025, force_warnings=True)

        with pytest.raises(Exception, match="Cannot modify a closed fiscal year"):
            year_db.execute("DELETE FROM journal_entries WHERE id = ?", (entry_row["id"],))

    def test_trigger_allows_after_reopen(self, year_db):
        close_year(year_db, 2025, force_warnings=True)
        reopen_year(year_db, 2025, reopened_by="alice", reason="Correction")

        entry_id = create_journal_entry(
            year_db,
            "2025-07-01",
            "ACH",
            "After reopen",
            [
                JournalEntryLine("6110", Decimal("100"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("100")),
            ],
        )
        assert entry_id > 0


class TestFilingStatus:
    """Two-stage filing (BNB then ISoc), separate from the accounting close."""

    def test_not_filed_by_default(self, year_db):
        close_year(year_db, 2025)
        assert is_bnb_filed(year_db, 2025) is False
        assert is_biztax_filed(year_db, 2025) is False
        assert is_year_filed(year_db, 2025) is False
        assert get_filing_info(year_db, 2025) is None

    def test_mark_bnb_filed_requires_closed(self, year_db):
        with pytest.raises(KomptineError, match="must be closed"):
            mark_bnb_filed(year_db, 2025, filed_by="alice")
        assert is_bnb_filed(year_db, 2025) is False

    def test_mark_bnb_filed(self, year_db):
        close_year(year_db, 2025)
        result = mark_bnb_filed(year_db, 2025, filed_by="alice", reference="BNB-123")
        assert result["stage"] == "bnb"
        assert result["status"] == "filed"
        assert is_bnb_filed(year_db, 2025) is True
        assert is_biztax_filed(year_db, 2025) is False
        assert is_year_filed(year_db, 2025) is False
        info = get_filing_info(year_db, 2025)
        assert info["bnb"]["filed_by"] == "alice"
        assert info["bnb"]["reference"] == "BNB-123"
        assert info["biztax"] is None

    def test_mark_bnb_filed_twice_fails(self, year_db):
        close_year(year_db, 2025)
        mark_bnb_filed(year_db, 2025, filed_by="alice")
        with pytest.raises(KomptineError, match="already filed"):
            mark_bnb_filed(year_db, 2025, filed_by="alice")

    def test_closed_accounts_become_public_on_bnb_filing(self, year_db):
        # A year is "published" exactly when its BNB accounts are deposited.
        assert is_bnb_filed(year_db, 2025) is False
        close_year(year_db, 2025)
        assert is_bnb_filed(year_db, 2025) is False  # closed != published
        mark_bnb_filed(year_db, 2025, filed_by="alice")
        assert is_bnb_filed(year_db, 2025) is True
        # an unrelated year is unaffected
        assert is_bnb_filed(year_db, 2024) is False

    def test_biztax_requires_bnb_first(self, year_db):
        close_year(year_db, 2025)
        with pytest.raises(KomptineError, match="must be filed before the ISoc"):
            mark_biztax_filed(year_db, 2025, filed_by="alice")
        assert is_biztax_filed(year_db, 2025) is False

    def test_mark_both_stages(self, year_db):
        close_year(year_db, 2025)
        mark_bnb_filed(year_db, 2025, filed_by="alice", reference="BNB-123")
        result = mark_biztax_filed(year_db, 2025, filed_by="bob", reference="ISOC-9")
        assert result["stage"] == "biztax"
        assert is_year_filed(year_db, 2025) is True
        info = get_filing_info(year_db, 2025)
        assert info["bnb"]["filed_by"] == "alice"
        assert info["biztax"]["filed_by"] == "bob"
        assert info["biztax"]["reference"] == "ISOC-9"

    def test_mark_biztax_twice_fails(self, year_db):
        close_year(year_db, 2025)
        mark_bnb_filed(year_db, 2025, filed_by="alice")
        mark_biztax_filed(year_db, 2025, filed_by="bob")
        with pytest.raises(KomptineError, match="ISoc return is already filed"):
            mark_biztax_filed(year_db, 2025, filed_by="bob")

    def test_bnb_filed_year_cannot_be_reopened(self, year_db):
        close_year(year_db, 2025)
        mark_bnb_filed(year_db, 2025, filed_by="alice")
        with pytest.raises(KomptineError, match="BNB annual accounts are filed"):
            reopen_year(year_db, 2025, reopened_by="alice", reason="Correction")
        assert is_year_closed(year_db, 2025) is True
        assert is_bnb_filed(year_db, 2025) is True

    def test_bnb_filed_year_cannot_be_reclosed(self, year_db):
        # Defence in depth alongside the reopen guard: a filed year's snapshot
        # must never be silently replaced by a fresh close.
        close_year(year_db, 2025)
        mark_bnb_filed(year_db, 2025, filed_by="alice")
        with pytest.raises(KomptineError, match="BNB annual accounts are filed"):
            close_year(year_db, 2025)
        assert is_year_closed(year_db, 2025) is True
        assert is_bnb_filed(year_db, 2025) is True

    def test_withdraw_bnb_then_reopen(self, year_db):
        close_year(year_db, 2025)
        mark_bnb_filed(year_db, 2025, filed_by="alice")
        withdraw_bnb_filing(year_db, 2025, withdrawn_by="bob")
        assert is_bnb_filed(year_db, 2025) is False
        assert get_filing_info(year_db, 2025) is None
        reopen_year(year_db, 2025, reopened_by="alice", reason="Correction")
        assert is_year_closed(year_db, 2025) is False

    def test_withdraw_bnb_blocked_while_biztax_filed(self, year_db):
        close_year(year_db, 2025)
        mark_bnb_filed(year_db, 2025, filed_by="alice")
        mark_biztax_filed(year_db, 2025, filed_by="bob")
        with pytest.raises(KomptineError, match="ISoc return must be withdrawn"):
            withdraw_bnb_filing(year_db, 2025, withdrawn_by="bob")
        # Withdraw ISoc first, then BNB succeeds.
        withdraw_biztax_filing(year_db, 2025, withdrawn_by="bob")
        assert is_biztax_filed(year_db, 2025) is False
        assert is_bnb_filed(year_db, 2025) is True
        withdraw_bnb_filing(year_db, 2025, withdrawn_by="bob")
        assert is_bnb_filed(year_db, 2025) is False

    def test_withdraw_not_filed_fails(self, year_db):
        close_year(year_db, 2025)
        with pytest.raises(KomptineError, match="BNB annual accounts are not filed"):
            withdraw_bnb_filing(year_db, 2025, withdrawn_by="bob")
        with pytest.raises(KomptineError, match="ISoc return is not filed"):
            withdraw_biztax_filing(year_db, 2025, withdrawn_by="bob")

    def test_biztax_filed_locks_biztax_filing_data(self, year_db):
        from komptine.biztax import save_biztax_filing_data

        close_year(year_db, 2025)
        mark_bnb_filed(year_db, 2025, filed_by="alice")
        mark_biztax_filed(year_db, 2025, filed_by="bob")
        with pytest.raises(KomptineError, match="ISoc return is filed"):
            save_biztax_filing_data(year_db, 2025, "advance_payments", {"x": 1})

    def test_bnb_filed_leaves_biztax_data_editable(self, year_db):
        """The core of the two-stage split: filing the BNB must NOT lock BizTax."""
        from komptine.biztax import load_biztax_filing_data, save_biztax_filing_data

        close_year(year_db, 2025)
        mark_bnb_filed(year_db, 2025, filed_by="alice")
        save_biztax_filing_data(year_db, 2025, "advance_payments", {"x": 1})
        year_db.commit()
        assert load_biztax_filing_data(year_db, 2025, "advance_payments") == {"x": 1}

    def test_bnb_filed_locks_bnb_filing_data(self, year_db):
        from komptine.bnb import save_filing_data

        close_year(year_db, 2025)
        mark_bnb_filed(year_db, 2025, filed_by="alice")
        with pytest.raises(KomptineError, match="BNB annual accounts are filed"):
            save_filing_data(year_db, 2025, "identification", {"x": 1})

    def test_unfiled_year_allows_biztax_filing_data(self, year_db):
        from komptine.biztax import load_biztax_filing_data, save_biztax_filing_data

        close_year(year_db, 2025)
        save_biztax_filing_data(year_db, 2025, "advance_payments", {"x": 1})
        year_db.commit()
        assert load_biztax_filing_data(year_db, 2025, "advance_payments") == {"x": 1}


class TestPostClosedYearCorrection:
    def _correction(self, date="2025-12-31"):
        return {
            "entry_date": date,
            "description": "VAT timing accrual",
            "lines": [
                {"account_code": "499", "debit": "185.13", "credit": "0"},
                {"account_code": "440", "debit": "0", "credit": "185.13"},
            ],
        }

    @staticmethod
    def _marker_count(conn):
        return conn.execute("SELECT COUNT(*) c FROM closed_year_correction_active").fetchone()["c"]

    @staticmethod
    def _raw_closed_insert(conn):
        """Raw INSERT into a closed year — exercises the DB trigger directly,
        bypassing the application-level closed-year check."""
        conn.execute(
            "INSERT INTO journal_entries (entry_date, journal_code, description) "
            "VALUES ('2025-12-31', 'OD', 'raw probe')"
        )

    def test_baseline_guard_blocks_direct_post(self, year_db):
        """Sanity: the DB trigger blocks a raw closed-year insert."""
        close_year(year_db, 2025)
        with pytest.raises(Exception, match="closed fiscal year"):
            self._raw_closed_insert(year_db)

    def test_posts_pair_into_closed_year_and_restores_guard(self, year_db):
        close_year(year_db, 2025)
        result = post_closed_year_correction(
            year_db,
            entries=[
                self._correction("2025-12-31"),
                {
                    "entry_date": "2026-01-01",
                    "description": "Reversal",
                    "lines": [
                        {"account_code": "440", "debit": "185.13", "credit": "0"},
                        {"account_code": "499", "debit": "0", "credit": "185.13"},
                    ],
                },
            ],
            created_by="tester",
        )
        assert len(result["entry_ids"]) == 2
        year_db.rollback()
        # both entries actually exist
        for eid in result["entry_ids"]:
            row = year_db.execute(
                "SELECT COUNT(*) c FROM journal_entry_lines WHERE entry_id = ?", (eid,)
            ).fetchone()
            assert row["c"] == 2
        # marker cleared
        assert self._marker_count(year_db) == 0
        # guard active again
        with pytest.raises(Exception, match="closed fiscal year"):
            self._raw_closed_insert(year_db)

    def test_auto_waive_clears_resulting_diffs(self, year_db):
        close_year(year_db, 2025)
        assert integrity_check(year_db, 2025)["is_clean"] is True
        result = post_closed_year_correction(
            year_db,
            entries=[self._correction("2025-12-31")],
            created_by="tester",
            auto_waive=True,
            waive_reason="VAT timing accrual, routed via 499; filed 411/451 unchanged",
        )
        assert len(result["entry_ids"]) == 1
        assert len(result["waiver_ids"]) > 0
        # the diff the entry introduced is now waived → clean again
        assert integrity_check(year_db, 2025)["is_clean"] is True

    def test_unbalanced_entry_rejected(self, year_db):
        close_year(year_db, 2025)
        with pytest.raises(KomptineError, match="does not balance"):
            post_closed_year_correction(
                year_db,
                entries=[
                    {
                        "entry_date": "2025-12-31",
                        "description": "bad",
                        "lines": [
                            {"account_code": "499", "debit": "100", "credit": "0"},
                            {"account_code": "440", "debit": "0", "credit": "90"},
                        ],
                    }
                ],
                created_by="tester",
            )

    def test_auto_waive_requires_reason(self, year_db):
        close_year(year_db, 2025)
        with pytest.raises(KomptineError, match="waive_reason"):
            post_closed_year_correction(
                year_db, entries=[self._correction()], created_by="tester", auto_waive=True
            )

    def test_failed_post_restores_guard(self, year_db):
        """A post that fails validation must still leave the guard active."""
        from komptine.exceptions import AccountNotFoundError

        close_year(year_db, 2025)
        with pytest.raises(AccountNotFoundError):
            post_closed_year_correction(
                year_db,
                entries=[
                    {
                        "entry_date": "2025-12-31",
                        "description": "bad account",
                        "lines": [
                            {"account_code": "NOPE", "debit": "5", "credit": "0"},
                            {"account_code": "440", "debit": "0", "credit": "5"},
                        ],
                    }
                ],
                created_by="tester",
            )
        assert self._marker_count(year_db) == 0
        with pytest.raises(Exception, match="closed fiscal year"):
            self._raw_closed_insert(year_db)

    @staticmethod
    def _corrections_dated(conn, day):
        return conn.execute(
            "SELECT COUNT(*) c FROM journal_entries WHERE entry_date = ?", (day,)
        ).fetchone()["c"]

    @pytest.mark.parametrize(
        ("bad_line", "error"),
        [
            ({"account_code": "NOPE", "debit": "5", "credit": "0"}, "NOPE"),
            ({"account_code": "499", "debit": "5.001", "credit": "0"}, "whole number of cents"),
        ],
        ids=["unknown account", "fraction of a cent"],
    )
    def test_one_bad_entry_among_several_writes_nothing(self, year_db, bad_line, error):
        """Validated before the first write, so the caller's next commit lands nothing."""
        close_year(year_db, 2025)
        before = self._corrections_dated(year_db, "2025-12-31")
        bad = {
            "entry_date": "2025-12-30",
            "description": "bad",
            "lines": [bad_line, {"account_code": "440", "debit": "0", "credit": bad_line["debit"]}],
        }
        with pytest.raises(KomptineError, match=error):
            post_closed_year_correction(
                year_db, entries=[self._correction("2025-12-31"), bad], created_by="tester"
            )
        year_db.commit()
        assert self._corrections_dated(year_db, "2025-12-31") == before
        assert self._marker_count(year_db) == 0

    @pytest.mark.parametrize(
        ("change", "error"),
        [
            ({"entry_date": "2025-12-32"}, "not a YYYY-MM-DD date"),
            ({"entry_date": "31/12/2025"}, "not a YYYY-MM-DD date"),
            ({"journal_code": "XX"}, "invalid journal_code"),
            ({"lines": []}, "has no lines"),
        ],
        ids=["impossible date", "not ISO", "journal code", "no lines"],
    )
    def test_a_malformed_entry_is_refused_before_any_write(self, year_db, change, error):
        close_year(year_db, 2025)
        with pytest.raises(KomptineError, match=error):
            post_closed_year_correction(
                year_db,
                entries=[self._correction("2025-12-31"), {**self._correction(), **change}],
                created_by="tester",
            )
        year_db.commit()
        assert self._corrections_dated(year_db, "2025-12-31") == 0

    def test_who_posts_is_required(self, year_db):
        close_year(year_db, 2025)
        with pytest.raises(KomptineError, match="created_by"):
            post_closed_year_correction(year_db, entries=[self._correction()], created_by="")

    def test_late_insert_failure_rolls_back_only_the_correction(self, year_db):
        from komptine.db import IntegrityError

        close_year(year_db, 2025)
        snapshots = [tuple(r) for r in year_db.execute("SELECT * FROM year_snapshots")]
        pending = create_journal_entry(
            year_db,
            "2026-01-02",
            "OD",
            "Unrelated pending entry",
            [
                JournalEntryLine("499", Decimal("5"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("5")),
            ],
        )
        with pytest.raises(IntegrityError, match="NOT NULL"):
            post_closed_year_correction(
                year_db,
                entries=[self._correction(), {**self._correction(), "description": None}],
                created_by="Jean Exemple",
            )
        year_db.commit()
        assert self._corrections_dated(year_db, "2025-12-31") == 0
        assert year_db.execute("SELECT id FROM journal_entries WHERE id = ?", (pending,)).fetchone()
        assert [tuple(r) for r in year_db.execute("SELECT * FROM year_snapshots")] == snapshots
        assert self._marker_count(year_db) == 0
        with pytest.raises(Exception, match="closed fiscal year"):
            self._raw_closed_insert(year_db)

    def test_blank_auto_waive_reason_writes_nothing(self, year_db):
        close_year(year_db, 2025)
        with pytest.raises(KomptineError, match="reason"):
            post_closed_year_correction(
                year_db,
                entries=[self._correction()],
                created_by="Jean Exemple",
                auto_waive=True,
                waive_reason="   ",
            )
        year_db.commit()
        assert self._corrections_dated(year_db, "2025-12-31") == 0
        assert self._marker_count(year_db) == 0
        assert integrity_check(year_db, 2025)["is_clean"] is True

    def test_late_waiver_failure_rolls_back_entries_waivers_and_audit(self, year_db, monkeypatch):
        import komptine.year_close as year_close

        close_year(year_db, 2025)
        snapshots = [tuple(r) for r in year_db.execute("SELECT * FROM year_snapshots")]
        audit = [tuple(r) for r in year_db.execute("SELECT * FROM audit_log")]
        created = []

        def fail_second_waiver(*args, **kwargs):
            if created:
                raise KomptineError("Synthetic waiver failure")
            created.append(create_integrity_waiver(*args, **kwargs))

        monkeypatch.setattr(year_close, "create_integrity_waiver", fail_second_waiver)
        with pytest.raises(KomptineError, match="Synthetic waiver failure"):
            post_closed_year_correction(
                year_db,
                entries=[self._correction()],
                created_by="Jean Exemple",
                auto_waive=True,
                waive_reason="Documented timing correction",
            )
        year_db.commit()
        assert len(created) == 1
        assert self._corrections_dated(year_db, "2025-12-31") == 0
        assert year_db.execute("SELECT COUNT(*) FROM integrity_waivers").fetchone()[0] == 0
        assert [tuple(r) for r in year_db.execute("SELECT * FROM audit_log")] == audit
        assert [tuple(r) for r in year_db.execute("SELECT * FROM year_snapshots")] == snapshots
        assert self._marker_count(year_db) == 0
        assert integrity_check(year_db, 2025)["is_clean"] is True

    def test_a_negative_amount_is_refused(self, year_db):
        close_year(year_db, 2025)
        negative = {
            **self._correction(),
            "lines": [
                {"account_code": "499", "debit": "-5", "credit": "0"},
                {"account_code": "440", "debit": "0", "credit": "-5"},
            ],
        }
        with pytest.raises(KomptineError, match="Negative"):
            post_closed_year_correction(year_db, entries=[negative], created_by="tester")


class TestIntegrityWaiverAudit:
    """Creating or deleting an integrity waiver is a decision: who and why are audited.

    A waiver hides a difference between a closed year's snapshot and its live books
    from ``is_clean``; deleting one makes it count again. Both leave an audit row with
    the author and the reason, and a blank author or reason is refused.
    """

    _WAIVER = {
        "year": 2025,
        "section": "pnl",
        "account_or_grid": "6110",
        "snapshot_value": "100.00",
        "computed_value": "110.00",
        "delta": "10.00",
        "waiver_type": "accepted",
    }

    @staticmethod
    def _audit(conn, action):
        return conn.execute(
            "SELECT username, entity_id, changes FROM audit_log "
            "WHERE entity_type = 'integrity_waiver' AND action = ? ORDER BY id",
            (action,),
        ).fetchall()

    @staticmethod
    def _waivers(conn):
        return conn.execute("SELECT COUNT(*) FROM integrity_waivers").fetchone()[0]

    def test_create_records_who_and_why(self, year_db):
        waiver_id = create_integrity_waiver(
            year_db, **self._WAIVER, reason="Arrondi du compte de résultats", waived_by="marie"
        )
        year_db.rollback()
        rows = self._audit(year_db, "create")
        assert [(r["username"], r["entity_id"]) for r in rows] == [("marie", str(waiver_id))]
        changes = json.loads(rows[0]["changes"])
        assert changes["reason"] == "Arrondi du compte de résultats"
        assert changes["waiver"]["old"] is None
        assert changes["waiver"]["new"]["account_or_grid"] == "6110"
        assert changes["waiver"]["new"]["delta"] == "10.00"

    @pytest.mark.parametrize(
        "who, why", [("", "Arrondi"), ("   ", "Arrondi"), ("marie", ""), ("marie", "  ")]
    )
    def test_create_refuses_a_blank_author_or_reason(self, year_db, who, why):
        with pytest.raises(ValidationError):
            create_integrity_waiver(year_db, **self._WAIVER, reason=why, waived_by=who)
        assert self._waivers(year_db) == 0
        assert self._audit(year_db, "create") == []

    def test_delete_records_the_removed_waiver_and_why(self, year_db):
        waiver_id = create_integrity_waiver(
            year_db, **self._WAIVER, reason="Arrondi", waived_by="marie"
        )
        delete_integrity_waiver(year_db, waiver_id, username="jan", reason="Écart expliqué")
        assert self._waivers(year_db) == 0
        rows = self._audit(year_db, "delete")
        assert [(r["username"], r["entity_id"]) for r in rows] == [("jan", str(waiver_id))]
        changes = json.loads(rows[0]["changes"])
        assert changes["reason"] == "Écart expliqué"
        assert changes["waiver"]["old"]["reason"] == "Arrondi"
        assert changes["waiver"]["old"]["waived_by"] == "marie"
        assert changes["waiver"]["new"] is None

    @pytest.mark.parametrize("who, why", [("", "Écart expliqué"), ("jan", "  ")])
    def test_delete_refuses_a_blank_author_or_reason(self, year_db, who, why):
        waiver_id = create_integrity_waiver(
            year_db, **self._WAIVER, reason="Arrondi", waived_by="marie"
        )
        with pytest.raises(ValidationError):
            delete_integrity_waiver(year_db, waiver_id, username=who, reason=why)
        assert self._waivers(year_db) == 1
        assert self._audit(year_db, "delete") == []

    def test_delete_of_an_unknown_waiver_is_refused(self, year_db):
        with pytest.raises(KomptineError, match="not found"):
            delete_integrity_waiver(year_db, 999, username="jan", reason="Nettoyage")
        assert self._audit(year_db, "delete") == []

    def test_auto_waive_records_the_correction_author(self, year_db):
        close_year(year_db, 2025)
        post_closed_year_correction(
            year_db,
            entries=[
                {
                    "entry_date": "2025-12-31",
                    "description": "Régularisation",
                    "lines": [
                        {"account_code": "499", "debit": "10.00", "credit": "0"},
                        {"account_code": "440", "debit": "0", "credit": "10.00"},
                    ],
                }
            ],
            created_by="tester",
            auto_waive=True,
            waive_reason="Écriture de régularisation",
        )
        rows = self._audit(year_db, "create")
        assert rows
        assert {r["username"] for r in rows} == {"tester"}
        assert {json.loads(r["changes"])["reason"] for r in rows} == {"Écriture de régularisation"}


def test_external_vat_receipt_after_bnb_filing(year_db, tmp_path):
    from komptine.biztax import compute_fiscal_tax
    from komptine.bnb import compute_annual_accounts
    from komptine.vat import import_submission, reconciliation_summary, update_submission

    receipt = tmp_path / "receipt.json"
    data = dict(year=2025, period=1, period_type="quarter", submission_date="", grids={})
    receipt.write_text(json.dumps(data))
    marker = import_submission(year_db, receipt)
    close_year(year_db, 2025)
    mark_bnb_filed(year_db, 2025, filed_by="test")
    annual = compute_annual_accounts(year_db, 2025)
    tax = compute_fiscal_tax(year_db, 2025)
    before = reconciliation_summary(year_db)[0]
    assert before.submitted_net is None
    data.update(submission_date="2025-04-15", grids={"71": "42"}, notes="Paper receipt")
    receipt.write_text(json.dumps(data))
    assert import_submission(year_db, receipt, username="operator") == marker
    with pytest.raises(ValidationError, match="already exists"):
        import_submission(year_db, receipt)
    update_submission(year_db, 2025, 1, notes="Verified receipt", username="reviewer")
    after = reconciliation_summary(year_db)[0]
    assert after.submitted_net == Decimal("42")
    assert before.computed_net == after.computed_net
    assert integrity_check(year_db, 2025)["is_clean"]
    assert compute_annual_accounts(year_db, 2025) == annual
    assert compute_fiscal_tax(year_db, 2025) == tax
    audit = year_db.execute(
        "SELECT username, changes FROM audit_log WHERE entity_type='vat_submission' ORDER BY id"
    ).fetchall()
    assert [r["username"] for r in audit[-2:]] == ["operator", "reviewer"]
    assert json.loads(audit[-1]["changes"])["notes"]["old"] == "Paper receipt"
