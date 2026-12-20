"""Tests for intercompany reconciliation.

Covers: mappings, C/C account, position, interest, and B/S symmetry.
"""

from __future__ import annotations

import pytest

from komptine.db import get_memory_connection, init_db
from komptine.intercompany import (
    VALID_MAPPING_TYPES,
    _canonical_flag,
    _check_allocation_symmetry,
    _check_balance_sheet_symmetry,
    _check_booking_symmetry,
    _check_cc_symmetry,
    _check_interest_symmetry,
    _check_position_symmetry,
    _compute_net_balance,
    _fetch_bank_entry_accounts,
    _fetch_cc_entries,
    _get_mappings_by_type,
    _match_cc_entries,
    _match_positions,
    _orient_mappings,
    _resolve_canonical_mappings,
    add_account_mapping,
    delete_account_mapping,
    list_account_mappings,
)


def _set_canonical(conn, value):
    """Set the intercompany_canonical company_info flag for a test DB."""
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('intercompany_canonical', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (value,),
    )
    conn.commit()


@pytest.fixture
def local_conn():
    """In-memory connection representing the local company."""
    conn = get_memory_connection()
    init_db(conn)
    yield conn
    conn.close()


@pytest.fixture
def remote_conn():
    """In-memory connection representing the remote company."""
    conn = get_memory_connection()
    init_db(conn)
    yield conn
    conn.close()


def _seed_account(conn, code, label, account_type="asset"):
    """Insert an account for testing."""
    conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type, doc_required) "
        "VALUES (?, ?, ?, 0)",
        (code, label, account_type),
    )
    conn.commit()


def _seed_entry(conn, entry_id, entry_date, journal_code, description, lines):
    """Insert a journal entry with lines for testing.

    lines: list of (account_code, debit, credit, description)
    """
    conn.execute(
        "INSERT INTO journal_entries (id, entry_date, journal_code, description) "
        "VALUES (?, ?, ?, ?)",
        (entry_id, entry_date, journal_code, description),
    )
    for acct, debit, credit, desc in lines:
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit, description) "
            "VALUES (?, ?, ?, ?, ?)",
            (entry_id, acct, str(debit), str(credit), desc),
        )
    conn.commit()


class TestAccountMappings:
    """Test intercompany account mapping CRUD."""

    def test_list_empty(self, local_conn):
        assert list_account_mappings(local_conn) == []

    def test_add_and_list(self, local_conn):
        _seed_account(local_conn, "4166", "C/C Beta", "asset")
        add_account_mapping(local_conn, "4166", "4898", "C/C Beta <-> C/C Alpha")
        result = list_account_mappings(local_conn)
        assert len(result) == 1
        assert result[0]["local_account_code"] == "4166"
        assert result[0]["remote_account_code"] == "4898"
        assert result[0]["label"] == "C/C Beta <-> C/C Alpha"

    def test_add_multiple_mappings(self, local_conn):
        _seed_account(local_conn, "4166", "C/C Beta", "asset")
        _seed_account(local_conn, "4168", "Prêt", "asset")
        add_account_mapping(local_conn, "4166", "4898")
        add_account_mapping(local_conn, "4168", "4899")
        result = list_account_mappings(local_conn)
        assert len(result) == 2

    def test_delete(self, local_conn):
        _seed_account(local_conn, "4166", "C/C Beta", "asset")
        add_account_mapping(local_conn, "4166", "4898")
        assert len(list_account_mappings(local_conn)) == 1
        delete_account_mapping(local_conn, "4166", "4898")
        assert len(list_account_mappings(local_conn)) == 0

    def test_many_to_many(self, local_conn):
        """Multiple local accounts can map to the same remote account."""
        _seed_account(local_conn, "4167", "Intérêts", "asset")
        _seed_account(local_conn, "4897", "C/C", "liability")
        add_account_mapping(local_conn, "4167", "4899")
        add_account_mapping(local_conn, "4897", "4899")
        result = list_account_mappings(local_conn)
        assert len(result) == 2
        remote_codes = {m["remote_account_code"] for m in result}
        assert remote_codes == {"4899"}


class TestFetchCCEntries:
    """Test fetching journal entry lines on C/C accounts."""

    def test_fetches_entries_on_cc_account(self, local_conn):
        _seed_account(local_conn, "4166", "C/C Beta", "asset")
        _seed_account(local_conn, "5501", "Bank", "asset")
        _seed_entry(
            local_conn,
            1,
            "2021-04-12",
            "ACH",
            "Payment on behalf of Beta",
            [
                ("4166", 3200, 0, "C/C Beta"),
                ("5501", 0, 3200, "Bank"),
            ],
        )
        result = _fetch_cc_entries(local_conn, ["4166"])
        assert len(result) == 1
        assert result[0]["account_code"] == "4166"
        assert result[0]["debit"] == "3200"
        assert result[0]["entry_date"] == "2021-04-12"

    def test_fetches_all_years(self, local_conn):
        _seed_account(local_conn, "4166", "C/C Beta", "asset")
        _seed_account(local_conn, "5501", "Bank", "asset")
        _seed_entry(
            local_conn,
            1,
            "2021-04-12",
            "ACH",
            "Entry 2021",
            [
                ("4166", 1000, 0, "C/C"),
                ("5501", 0, 1000, "Bank"),
            ],
        )
        _seed_entry(
            local_conn,
            2,
            "2022-03-01",
            "ACH",
            "Entry 2022",
            [
                ("4166", 2000, 0, "C/C"),
                ("5501", 0, 2000, "Bank"),
            ],
        )
        result = _fetch_cc_entries(local_conn, ["4166"])
        assert len(result) == 2

    def test_empty_accounts_returns_empty(self, local_conn):
        result = _fetch_cc_entries(local_conn, [])
        assert result == []


class TestMatchCCEntries:
    """Test matching C/C entries between two companies."""

    def test_perfect_mirror(self):
        """A debit in local matches a credit in remote (same date, same amount)."""
        local = [
            {
                "debit": "3200",
                "credit": "0",
                "entry_date": "2021-04-12",
                "entry_id": 1,
                "account_code": "4166",
                "line_id": 10,
                "line_desc": "C/C",
                "entry_desc": "Payment",
                "journal_code": "ACH",
                "bank_transaction_id": 80,
            }
        ]
        remote = [
            {
                "debit": "0",
                "credit": "3200",
                "entry_date": "2021-04-12",
                "entry_id": 501,
                "account_code": "4898",
                "line_id": 20,
                "line_desc": "C/C",
                "entry_desc": "Services",
                "journal_code": "OD",
                "bank_transaction_id": None,
            }
        ]

        matched, unmatched_l, unmatched_r = _match_cc_entries(local, remote)
        assert len(matched) == 1
        assert matched[0]["local"]["entry_id"] == 1
        assert matched[0]["remote"]["entry_id"] == 501
        assert unmatched_l == []
        assert unmatched_r == []

    def test_date_tolerance(self):
        """Entries within 5 days still match."""
        local = [
            {
                "debit": "1000",
                "credit": "0",
                "entry_date": "2021-04-12",
                "entry_id": 1,
                "account_code": "4166",
                "line_id": 10,
                "line_desc": "",
                "entry_desc": "",
                "journal_code": "ACH",
                "bank_transaction_id": None,
            }
        ]
        remote = [
            {
                "debit": "0",
                "credit": "1000",
                "entry_date": "2021-04-16",
                "entry_id": 2,
                "account_code": "4898",
                "line_id": 20,
                "line_desc": "",
                "entry_desc": "",
                "journal_code": "OD",
                "bank_transaction_id": None,
            }
        ]

        matched, _, _ = _match_cc_entries(local, remote)
        assert len(matched) == 1

    def test_date_too_far(self):
        """Entries more than 5 days apart do not match."""
        local = [
            {
                "debit": "1000",
                "credit": "0",
                "entry_date": "2021-04-12",
                "entry_id": 1,
                "account_code": "4166",
                "line_id": 10,
                "line_desc": "",
                "entry_desc": "",
                "journal_code": "ACH",
                "bank_transaction_id": None,
            }
        ]
        remote = [
            {
                "debit": "0",
                "credit": "1000",
                "entry_date": "2021-04-21",
                "entry_id": 2,
                "account_code": "4898",
                "line_id": 20,
                "line_desc": "",
                "entry_desc": "",
                "journal_code": "OD",
                "bank_transaction_id": None,
            }
        ]

        matched, unmatched_l, unmatched_r = _match_cc_entries(local, remote)
        assert len(matched) == 0
        assert len(unmatched_l) == 1
        assert len(unmatched_r) == 1

    def test_amount_mismatch(self):
        """Different amounts don't match."""
        local = [
            {
                "debit": "3200",
                "credit": "0",
                "entry_date": "2021-04-12",
                "entry_id": 1,
                "account_code": "4166",
                "line_id": 10,
                "line_desc": "",
                "entry_desc": "",
                "journal_code": "ACH",
                "bank_transaction_id": None,
            }
        ]
        remote = [
            {
                "debit": "0",
                "credit": "5000",
                "entry_date": "2021-04-12",
                "entry_id": 2,
                "account_code": "4898",
                "line_id": 20,
                "line_desc": "",
                "entry_desc": "",
                "journal_code": "OD",
                "bank_transaction_id": None,
            }
        ]

        matched, unmatched_l, unmatched_r = _match_cc_entries(local, remote)
        assert len(matched) == 0
        assert len(unmatched_l) == 1
        assert len(unmatched_r) == 1

    def test_same_direction_no_match(self):
        """Two debits (or two credits) should not match each other."""
        local = [
            {
                "debit": "1000",
                "credit": "0",
                "entry_date": "2021-04-12",
                "entry_id": 1,
                "account_code": "4166",
                "line_id": 10,
                "line_desc": "",
                "entry_desc": "",
                "journal_code": "ACH",
                "bank_transaction_id": None,
            }
        ]
        remote = [
            {
                "debit": "1000",
                "credit": "0",
                "entry_date": "2021-04-12",
                "entry_id": 2,
                "account_code": "4166",
                "line_id": 20,
                "line_desc": "",
                "entry_desc": "",
                "journal_code": "ACH",
                "bank_transaction_id": None,
            }
        ]

        matched, unmatched_l, unmatched_r = _match_cc_entries(local, remote)
        assert len(matched) == 0


class TestCheckCCSymmetry:
    """Test the full C/C symmetry check."""

    def test_balanced(self):
        local_entries = [
            {
                "debit": "3200",
                "credit": "0",
                "entry_date": "2021-04-12",
                "entry_id": 1,
                "account_code": "4166",
                "line_id": 10,
                "line_desc": "",
                "entry_desc": "",
                "journal_code": "ACH",
                "bank_transaction_id": 80,
            }
        ]
        remote_entries = [
            {
                "debit": "0",
                "credit": "3200",
                "entry_date": "2021-04-12",
                "entry_id": 501,
                "account_code": "4898",
                "line_id": 20,
                "line_desc": "",
                "entry_desc": "",
                "journal_code": "OD",
                "bank_transaction_id": None,
            }
        ]
        local_accts = [{"code": "4166", "label": "C/C Beta", "account_type": "asset"}]
        remote_accts = [{"code": "4898", "label": "C/C Alpha", "account_type": "liability"}]

        result = _check_cc_symmetry(local_entries, remote_entries, local_accts, remote_accts)
        assert result["is_balanced"]
        assert len(result["matched"]) == 1
        assert len(result["unmatched_local"]) == 0
        assert len(result["unmatched_remote"]) == 0
        assert result["local_balance"] == "3200"
        assert result["remote_balance"] == "-3200"

    def test_unbalanced(self):
        local_entries = [
            {
                "debit": "3200",
                "credit": "0",
                "entry_date": "2021-04-12",
                "entry_id": 1,
                "account_code": "4166",
                "line_id": 10,
                "line_desc": "",
                "entry_desc": "",
                "journal_code": "ACH",
                "bank_transaction_id": 80,
            }
        ]

        result = _check_cc_symmetry(local_entries, [], [], [])
        assert not result["is_balanced"]
        assert result["balance_difference"] == "3200"
        assert len(result["unmatched_local"]) == 1


class TestMatchPositions:
    """Test matching FX positions between two companies."""

    def test_perfect_match(self):
        """Positions with same currency, quantity, cost_eur match."""
        local = [
            {
                "id": 1,
                "account_code": "4168",
                "currency": "USD",
                "quantity": "10000",
                "remaining_quantity": "0",
                "cost_eur": "9000.00",
                "revaluation_rule": "frozen",
                "paired_position_id": None,
            }
        ]
        remote = [
            {
                "id": 1,
                "account_code": "4899",
                "currency": "USD",
                "quantity": "10000",
                "remaining_quantity": "0",
                "cost_eur": "9000.00",
                "revaluation_rule": "frozen",
                "paired_position_id": None,
            }
        ]

        matched, unmatched_l, unmatched_r = _match_positions(local, remote)
        assert len(matched) == 1
        assert matched[0]["issues"] == []
        assert unmatched_l == []
        assert unmatched_r == []

    def test_rule_mismatch(self):
        """Matched positions with different revaluation rules flag an issue."""
        local = [
            {
                "id": 2,
                "account_code": "4167",
                "currency": "USD",
                "quantity": "150.00",
                "remaining_quantity": "150.00",
                "cost_eur": "135.00",
                "revaluation_rule": "mark_to_market",
                "paired_position_id": None,
            }
        ]
        remote = [
            {
                "id": 2,
                "account_code": "4899",
                "currency": "USD",
                "quantity": "150.00",
                "remaining_quantity": "150.00",
                "cost_eur": "135.00",
                "revaluation_rule": "frozen",
                "paired_position_id": None,
            }
        ]

        matched, _, _ = _match_positions(local, remote)
        assert len(matched) == 1
        assert len(matched[0]["issues"]) == 1
        assert "Revaluation rule mismatch" in matched[0]["issues"][0]

    def test_remaining_qty_mismatch(self):
        """Matched positions with different remaining quantities flag an issue."""
        local = [
            {
                "id": 1,
                "account_code": "4168",
                "currency": "USD",
                "quantity": "10000",
                "remaining_quantity": "0",
                "cost_eur": "9000.00",
                "revaluation_rule": "frozen",
                "paired_position_id": None,
            }
        ]
        remote = [
            {
                "id": 1,
                "account_code": "4899",
                "currency": "USD",
                "quantity": "10000",
                "remaining_quantity": "10000",
                "cost_eur": "9000.00",
                "revaluation_rule": "frozen",
                "paired_position_id": None,
            }
        ]

        matched, _, _ = _match_positions(local, remote)
        assert len(matched) == 1
        assert len(matched[0]["issues"]) == 1
        assert "Remaining quantity mismatch" in matched[0]["issues"][0]

    def test_unmatched(self):
        """Positions with no counterpart are reported as unmatched."""
        local = [
            {
                "id": 1,
                "account_code": "4168",
                "currency": "USD",
                "quantity": "10000",
                "remaining_quantity": "0",
                "cost_eur": "9000.00",
                "revaluation_rule": "frozen",
                "paired_position_id": None,
            }
        ]

        matched, unmatched_l, unmatched_r = _match_positions(local, [])
        assert len(matched) == 0
        assert len(unmatched_l) == 1
        assert unmatched_r == []

    def test_multiple_positions(self):
        """Multiple positions match independently."""
        local = [
            {
                "id": 1,
                "account_code": "4168",
                "currency": "USD",
                "quantity": "10000",
                "remaining_quantity": "0",
                "cost_eur": "9000.00",
                "revaluation_rule": "frozen",
                "paired_position_id": None,
            },
            {
                "id": 2,
                "account_code": "4167",
                "currency": "USD",
                "quantity": "150.00",
                "remaining_quantity": "150.00",
                "cost_eur": "135.00",
                "revaluation_rule": "mark_to_market",
                "paired_position_id": None,
            },
        ]
        remote = [
            {
                "id": 1,
                "account_code": "4899",
                "currency": "USD",
                "quantity": "10000",
                "remaining_quantity": "0",
                "cost_eur": "9000.00",
                "revaluation_rule": "frozen",
                "paired_position_id": None,
            },
            {
                "id": 2,
                "account_code": "4899",
                "currency": "USD",
                "quantity": "150.00",
                "remaining_quantity": "150.00",
                "cost_eur": "135.00",
                "revaluation_rule": "mark_to_market",
                "paired_position_id": None,
            },
        ]

        matched, unmatched_l, unmatched_r = _match_positions(local, remote)
        assert len(matched) == 2
        assert all(m["issues"] == [] for m in matched)


class TestCheckPositionSymmetry:
    """Test the full position symmetry check."""

    def test_all_matched_no_issues(self):
        local = [
            {
                "id": 1,
                "account_code": "4168",
                "currency": "USD",
                "quantity": "10000",
                "remaining_quantity": "0",
                "cost_eur": "9000.00",
                "revaluation_rule": "frozen",
                "paired_position_id": None,
            }
        ]
        remote = [
            {
                "id": 1,
                "account_code": "4899",
                "currency": "USD",
                "quantity": "10000",
                "remaining_quantity": "0",
                "cost_eur": "9000.00",
                "revaluation_rule": "frozen",
                "paired_position_id": None,
            }
        ]

        result = _check_position_symmetry(local, remote)
        assert len(result["matched"]) == 1
        assert result["inconsistent"] == []
        assert result["unmatched_local"] == []
        assert result["unmatched_remote"] == []


# ---------------------------------------------------------------------------
# Net balance — bank-TX driven with matched documents
# ---------------------------------------------------------------------------


class TestNetBalance:
    """Verify net balance uses bank TXs and allocations, not raw documents."""

    def test_balanced_mirror(self):
        """Local + remote bank totals net to 0 when TXs mirror each other."""
        local_txs = [
            {"id": 1, "tx_date": "2024-01-01", "amount": "600"},
            {"id": 2, "tx_date": "2024-02-01", "amount": "400"},
        ]
        remote_txs = [
            {"id": 10, "tx_date": "2024-01-01", "amount": "-600"},
            {"id": 11, "tx_date": "2024-02-01", "amount": "-400"},
        ]
        local_allocs = {
            1: [
                {
                    "allocated_amount": "600",
                    "document_type": "sale_invoice",
                    "document_number": "S1",
                }
            ],
        }
        remote_allocs = {
            10: [
                {
                    "allocated_amount": "600",
                    "document_type": "purchase_invoice",
                    "document_number": "P1",
                }
            ],
        }
        matched = [
            {"local": local_txs[0], "remote": remote_txs[0]},
            {"local": local_txs[1], "remote": remote_txs[1]},
        ]

        result = _compute_net_balance(
            local_txs,
            remote_txs,
            local_allocs,
            remote_allocs,
            matched,
            [],
            [],
        )

        assert result["local_bank_total"] == "1000"
        assert result["remote_bank_total"] == "-1000"
        assert result["cross_difference"] == "0"
        assert result["is_balanced"] is True
        assert result["local_doc_total"] == "600"
        assert result["local_undocumented"] == "400"

    def test_unbalanced_when_tx_missing(self):
        """Cross-difference is non-zero when one side has an extra TX."""
        local_txs = [{"id": 1, "tx_date": "2024-01-01", "amount": "1000"}]
        remote_txs = []

        result = _compute_net_balance(
            local_txs,
            remote_txs,
            {},
            {},
            [],
            local_txs,
            [],
        )

        assert result["cross_difference"] == "1000"
        assert result["is_balanced"] is False

    def test_detail_rows_paired(self):
        """Paired detail has one row per matched pair with both sides."""
        local_txs = [
            {"id": 1, "tx_date": "2024-01-01", "amount": "500"},
            {"id": 2, "tx_date": "2024-02-01", "amount": "300"},
        ]
        remote_txs = [
            {"id": 10, "tx_date": "2024-01-01", "amount": "-500"},
            {"id": 11, "tx_date": "2024-02-01", "amount": "-300"},
        ]
        local_allocs = {
            1: [
                {
                    "allocated_amount": "500",
                    "document_type": "sale_invoice",
                    "document_number": "INV-1",
                }
            ],
        }
        matched = [
            {"local": local_txs[0], "remote": remote_txs[0]},
            {"local": local_txs[1], "remote": remote_txs[1]},
        ]

        result = _compute_net_balance(
            local_txs,
            remote_txs,
            local_allocs,
            {},
            matched,
            [],
            [],
        )

        assert len(result["paired_detail"]) == 2
        # First pair: documented
        p0 = result["paired_detail"][0]
        assert p0["local"]["tx_id"] == 1
        assert p0["local"]["doc_total"] == "500"
        assert p0["local"]["undocumented"] is False
        assert p0["remote"]["tx_id"] == 10
        assert p0["remote"]["undocumented"] is True
        # Second pair: both undocumented
        p1 = result["paired_detail"][1]
        assert p1["local"]["undocumented"] is True
        assert p1["remote"]["undocumented"] is True

    def test_unmatched_appear_as_one_sided(self):
        """Unmatched TXs appear with None on the other side."""
        local_txs = [{"id": 1, "tx_date": "2024-01-01", "amount": "100"}]

        result = _compute_net_balance(
            local_txs,
            [],
            {},
            {},
            [],
            local_txs,
            [],
        )

        assert len(result["paired_detail"]) == 1
        assert result["paired_detail"][0]["local"]["tx_id"] == 1
        assert result["paired_detail"][0]["remote"] is None

    def test_unmatched_docs_ignored(self):
        """Documents not in allocations do not affect the balance."""
        local_txs = [{"id": 1, "tx_date": "2024-01-01", "amount": "100"}]
        result = _compute_net_balance(
            local_txs,
            [],
            {},
            {},
            [],
            local_txs,
            [],
        )
        assert result["local_doc_total"] == "0"
        assert result["local_undocumented"] == "100"

    def test_na_tx_not_marked_undocumented(self):
        """A bank TX flagged N/A is not counted as undocumented."""
        local_txs = [{"id": 1, "tx_date": "2024-01-01", "amount": "100"}]
        result = _compute_net_balance(
            local_txs,
            [],
            {},
            {},
            [],
            local_txs,
            [],
            local_na={1},
        )
        assert result["local_undocumented"] == "0"
        assert result["paired_detail"][0]["local"]["undocumented"] is False


# ---------------------------------------------------------------------------
# Allocation symmetry — N/A exclusion
# ---------------------------------------------------------------------------


class TestAllocationSymmetryNA:
    """N/A transactions must not appear as undocumented payments."""

    def _pair(self):
        local_tx = {"id": 1, "tx_date": "2024-01-01", "amount": "100"}
        remote_tx = {"id": 10, "tx_date": "2024-01-01", "amount": "-100"}
        return [{"local": local_tx, "remote": remote_tx}]

    def test_undocumented_when_no_na(self):
        """Pair with no allocations and no N/A → undocumented."""
        result = _check_allocation_symmetry(self._pair(), {}, {}, {}, {})
        assert len(result["undocumented"]) == 1

    def test_local_na_excludes_pair(self):
        """Local side N/A → pair is not flagged undocumented."""
        result = _check_allocation_symmetry(self._pair(), {}, {}, {}, {}, local_na={1})
        assert result["undocumented"] == []

    def test_remote_na_excludes_pair(self):
        """Remote side N/A → pair is not flagged undocumented."""
        result = _check_allocation_symmetry(self._pair(), {}, {}, {}, {}, remote_na={10})
        assert result["undocumented"] == []


# ---------------------------------------------------------------------------
# Account mapping types
# ---------------------------------------------------------------------------


class TestMappingTypes:
    """Test mapping_type on account mappings."""

    def test_default_type_is_cc(self, local_conn):
        _seed_account(local_conn, "4166", "C/C Beta", "asset")
        add_account_mapping(local_conn, "4166", "4898")
        result = list_account_mappings(local_conn)
        assert result[0]["mapping_type"] == "cc"

    def test_add_interest_mapping(self, local_conn):
        _seed_account(local_conn, "7510", "Interest income", "income")
        add_account_mapping(
            local_conn,
            "7510",
            "6500",
            "Interco interest",
            mapping_type="interest",
        )
        result = list_account_mappings(local_conn)
        assert result[0]["mapping_type"] == "interest"
        assert result[0]["label"] == "Interco interest"

    def test_add_balance_mapping(self, local_conn):
        _seed_account(local_conn, "4166", "Receivable Beta", "asset")
        add_account_mapping(
            local_conn,
            "4166",
            "4898",
            mapping_type="balance",
        )
        result = list_account_mappings(local_conn)
        assert result[0]["mapping_type"] == "balance"

    def test_invalid_type_raises(self, local_conn):
        _seed_account(local_conn, "4166", "C/C", "asset")
        with pytest.raises(ValueError, match="Invalid mapping_type"):
            add_account_mapping(
                local_conn,
                "4166",
                "4898",
                mapping_type="invalid",
            )

    def test_get_mappings_by_type(self):
        mappings = [
            {
                "local_account_code": "4166",
                "remote_account_code": "4898",
                "mapping_type": "cc",
            },
            {
                "local_account_code": "7510",
                "remote_account_code": "6500",
                "mapping_type": "interest",
            },
            {
                "local_account_code": "4168",
                "remote_account_code": "4899",
                "mapping_type": "balance",
            },
        ]
        by_type = _get_mappings_by_type(mappings)
        assert len(by_type["cc"]) == 1
        assert len(by_type["interest"]) == 1
        assert len(by_type["balance"]) == 1

    def test_valid_mapping_types(self):
        assert {"cc", "interest", "balance", "pnl"} == VALID_MAPPING_TYPES


# ---------------------------------------------------------------------------
# Interest income/expense symmetry
# ---------------------------------------------------------------------------


class TestInterestSymmetry:
    """Test interest income/expense check across companies."""

    def test_symmetric_interest(self, local_conn, remote_conn):
        """Interest income on local = interest expense on remote."""
        _seed_account(local_conn, "7510", "Interest income", "income")
        _seed_account(local_conn, "5501", "Bank", "asset")
        _seed_account(remote_conn, "6500", "Interest expense", "expense")
        _seed_account(remote_conn, "5501", "Bank", "asset")

        # Local: credit 7510 (income)
        _seed_entry(
            local_conn,
            1,
            "2024-06-30",
            "OD",
            "Interest",
            [("5501", 1000, 0, ""), ("7510", 0, 1000, "")],
        )
        # Remote: debit 6500 (expense)
        _seed_entry(
            remote_conn,
            1,
            "2024-06-30",
            "OD",
            "Interest",
            [("6500", 1000, 0, ""), ("5501", 0, 1000, "")],
        )

        mappings = [
            {
                "local_account_code": "7510",
                "remote_account_code": "6500",
                "label": "Interco interest",
            }
        ]
        result = _check_interest_symmetry(
            local_conn,
            remote_conn,
            mappings,
        )
        assert not result["has_issues"]
        assert len(result["pairs"]) == 1
        pair = result["pairs"][0]
        assert len(pair["years"]) == 1
        assert pair["years"][0]["year"] == "2024"
        assert pair["years"][0]["ok"]

    def test_asymmetric_interest(self, local_conn, remote_conn):
        """Mismatch when amounts differ."""
        _seed_account(local_conn, "7510", "Interest income", "income")
        _seed_account(local_conn, "5501", "Bank", "asset")
        _seed_account(remote_conn, "6500", "Interest expense", "expense")
        _seed_account(remote_conn, "5501", "Bank", "asset")

        # Local: credit 7510 for 1000
        _seed_entry(
            local_conn,
            1,
            "2024-06-30",
            "OD",
            "Interest",
            [("5501", 1000, 0, ""), ("7510", 0, 1000, "")],
        )
        # Remote: debit 6500 for 800 (wrong)
        _seed_entry(
            remote_conn,
            1,
            "2024-06-30",
            "OD",
            "Interest",
            [("6500", 800, 0, ""), ("5501", 0, 800, "")],
        )

        mappings = [
            {
                "local_account_code": "7510",
                "remote_account_code": "6500",
            }
        ]
        result = _check_interest_symmetry(
            local_conn,
            remote_conn,
            mappings,
        )
        assert result["has_issues"]
        assert not result["pairs"][0]["years"][0]["ok"]
        # local_net = -1000 (income), remote_net = 800 (expense)
        # diff = -1000 + 800 = -200
        assert result["pairs"][0]["years"][0]["difference"] == "-200"

    def test_multi_year_interest(self, local_conn, remote_conn):
        """Per-year breakdown for interest."""
        _seed_account(local_conn, "7510", "Interest income", "income")
        _seed_account(local_conn, "5501", "Bank", "asset")
        _seed_account(remote_conn, "6500", "Interest expense", "expense")
        _seed_account(remote_conn, "5501", "Bank", "asset")

        # 2023: symmetric
        _seed_entry(
            local_conn,
            1,
            "2023-12-31",
            "OD",
            "Interest 2023",
            [("5501", 500, 0, ""), ("7510", 0, 500, "")],
        )
        _seed_entry(
            remote_conn,
            1,
            "2023-12-31",
            "OD",
            "Interest 2023",
            [("6500", 500, 0, ""), ("5501", 0, 500, "")],
        )
        # 2024: asymmetric
        _seed_entry(
            local_conn,
            2,
            "2024-12-31",
            "OD",
            "Interest 2024",
            [("5501", 700, 0, ""), ("7510", 0, 700, "")],
        )
        _seed_entry(
            remote_conn,
            2,
            "2024-12-31",
            "OD",
            "Interest 2024",
            [("6500", 600, 0, ""), ("5501", 0, 600, "")],
        )

        mappings = [
            {
                "local_account_code": "7510",
                "remote_account_code": "6500",
            }
        ]
        result = _check_interest_symmetry(
            local_conn,
            remote_conn,
            mappings,
        )
        assert result["has_issues"]
        years = result["pairs"][0]["years"]
        assert len(years) == 2
        assert years[0]["year"] == "2023"
        assert years[0]["ok"]
        assert years[1]["year"] == "2024"
        assert not years[1]["ok"]

    def test_empty_mappings(self, local_conn, remote_conn):
        result = _check_interest_symmetry(
            local_conn,
            remote_conn,
            [],
        )
        assert not result["has_issues"]
        assert result["pairs"] == []


# ---------------------------------------------------------------------------
# Balance-sheet (asset/liability) symmetry
# ---------------------------------------------------------------------------


class TestBalanceSheetSymmetry:
    """Test asset/liability balance check across companies."""

    def test_symmetric_balances(self, local_conn, remote_conn):
        """Local receivable matches remote payable."""
        _seed_account(local_conn, "4166", "Receivable Beta", "asset")
        _seed_account(local_conn, "5501", "Bank", "asset")
        _seed_account(remote_conn, "4898", "Payable Alpha", "liability")
        _seed_account(remote_conn, "5501", "Bank", "asset")

        # Local: debit 4166 (receivable)
        _seed_entry(
            local_conn,
            1,
            "2024-01-15",
            "OD",
            "Loan to Beta",
            [("4166", 10000, 0, ""), ("5501", 0, 10000, "")],
        )
        # Remote: credit 4898 (payable)
        _seed_entry(
            remote_conn,
            1,
            "2024-01-15",
            "OD",
            "Loan from Alpha",
            [("5501", 10000, 0, ""), ("4898", 0, 10000, "")],
        )

        mappings = [
            {
                "local_account_code": "4166",
                "remote_account_code": "4898",
                "label": "Interco loan",
            }
        ]
        result = _check_balance_sheet_symmetry(
            local_conn,
            remote_conn,
            mappings,
        )
        assert not result["has_issues"]
        pair = result["pairs"][0]
        assert pair["ok"]
        assert pair["local_balance"] == "10000"
        assert pair["remote_balance"] == "-10000"
        assert pair["difference"] == "0"

    def test_asymmetric_balances(self, local_conn, remote_conn):
        """Mismatch when one side has extra entries."""
        _seed_account(local_conn, "4166", "Receivable Beta", "asset")
        _seed_account(local_conn, "5501", "Bank", "asset")
        _seed_account(remote_conn, "4898", "Payable Alpha", "liability")
        _seed_account(remote_conn, "5501", "Bank", "asset")

        # Local: 10000 receivable
        _seed_entry(
            local_conn,
            1,
            "2024-01-15",
            "OD",
            "Loan",
            [("4166", 10000, 0, ""), ("5501", 0, 10000, "")],
        )
        # Remote: only 8000 payable (mismatch)
        _seed_entry(
            remote_conn,
            1,
            "2024-01-15",
            "OD",
            "Loan",
            [("5501", 8000, 0, ""), ("4898", 0, 8000, "")],
        )

        mappings = [
            {
                "local_account_code": "4166",
                "remote_account_code": "4898",
            }
        ]
        result = _check_balance_sheet_symmetry(
            local_conn,
            remote_conn,
            mappings,
        )
        assert result["has_issues"]
        pair = result["pairs"][0]
        assert not pair["ok"]
        # 10000 + (-8000) = 2000
        assert pair["difference"] == "2000"

    def test_year_by_year_breakdown(self, local_conn, remote_conn):
        """Year breakdown shows movements per year."""
        _seed_account(local_conn, "4166", "Receivable Beta", "asset")
        _seed_account(local_conn, "5501", "Bank", "asset")
        _seed_account(remote_conn, "4898", "Payable Alpha", "liability")
        _seed_account(remote_conn, "5501", "Bank", "asset")

        # 2023: establish loan
        _seed_entry(
            local_conn,
            1,
            "2023-06-01",
            "OD",
            "Loan",
            [("4166", 5000, 0, ""), ("5501", 0, 5000, "")],
        )
        _seed_entry(
            remote_conn,
            1,
            "2023-06-01",
            "OD",
            "Loan",
            [("5501", 5000, 0, ""), ("4898", 0, 5000, "")],
        )
        # 2024: partial repayment
        _seed_entry(
            local_conn,
            2,
            "2024-03-01",
            "OD",
            "Repayment",
            [("5501", 2000, 0, ""), ("4166", 0, 2000, "")],
        )
        _seed_entry(
            remote_conn,
            2,
            "2024-03-01",
            "OD",
            "Repayment",
            [("4898", 2000, 0, ""), ("5501", 0, 2000, "")],
        )

        mappings = [
            {
                "local_account_code": "4166",
                "remote_account_code": "4898",
            }
        ]
        result = _check_balance_sheet_symmetry(
            local_conn,
            remote_conn,
            mappings,
        )
        assert not result["has_issues"]
        pair = result["pairs"][0]
        assert pair["ok"]
        # Net: 5000 - 2000 = 3000 local, -3000 remote
        assert pair["local_balance"] == "3000"
        assert pair["remote_balance"] == "-3000"
        assert len(pair["years"]) == 2
        assert pair["years"][0]["year"] == "2023"
        assert pair["years"][1]["year"] == "2024"

    def test_empty_mappings(self, local_conn, remote_conn):
        result = _check_balance_sheet_symmetry(
            local_conn,
            remote_conn,
            [],
        )
        assert not result["has_issues"]
        assert result["pairs"] == []


# ---------------------------------------------------------------------------
# Canonical-source consolidation (mappings live only in the canonical DB)
# ---------------------------------------------------------------------------


class TestCanonicalFlag:
    """Test the intercompany_canonical company_info flag."""

    def test_unset_returns_none(self, local_conn):
        assert _canonical_flag(local_conn) is None

    def test_reads_flag(self, local_conn):
        _set_canonical(local_conn, "1")
        assert _canonical_flag(local_conn) == "1"
        _set_canonical(local_conn, "0")
        assert _canonical_flag(local_conn) == "0"


class TestOrientMappings:
    """Test orientation of canonical mappings to the local perspective."""

    def _rows(self):
        return [
            {
                "local_account_code": "4166",
                "remote_account_code": "4898",
                "label": "EUR C/C",
                "mapping_type": "cc",
            },
            {
                "local_account_code": "756",
                "remote_account_code": "6500",
                "label": "Interest",
                "mapping_type": "interest",
            },
        ]

    def test_identity_when_canonical_local(self):
        rows = self._rows()
        oriented = _orient_mappings(rows, canonical_is_local=True)
        assert oriented == rows
        # Returns copies, not the same objects (so callers can't mutate source).
        assert oriented[0] is not rows[0]

    def test_flip_when_canonical_remote(self):
        oriented = _orient_mappings(self._rows(), canonical_is_local=False)
        assert oriented[0]["local_account_code"] == "4898"
        assert oriented[0]["remote_account_code"] == "4166"
        assert oriented[0]["label"] == "EUR C/C"
        assert oriented[0]["mapping_type"] == "cc"
        assert oriented[1]["local_account_code"] == "6500"
        assert oriented[1]["remote_account_code"] == "756"


class TestResolveCanonicalMappings:
    """Test reading mappings from the canonical DB, oriented to local_conn."""

    def test_canonical_local_used_as_is(self, local_conn, remote_conn):
        _seed_account(local_conn, "4166", "C/C Beta", "asset")
        _set_canonical(local_conn, "1")
        _set_canonical(remote_conn, "0")
        add_account_mapping(local_conn, "4166", "4898", "EUR C/C")

        mappings = _resolve_canonical_mappings(local_conn, remote_conn)
        assert len(mappings) == 1
        assert mappings[0]["local_account_code"] == "4166"
        assert mappings[0]["remote_account_code"] == "4898"

    def test_canonical_remote_is_flipped(self, local_conn, remote_conn):
        # remote_conn is canonical (Alpha); local_conn is the replica (Beta).
        _seed_account(remote_conn, "4166", "C/C Beta", "asset")
        _set_canonical(remote_conn, "1")
        _set_canonical(local_conn, "0")
        add_account_mapping(remote_conn, "4166", "4898", "EUR C/C")

        # Viewed from the replica, the canonical row is flipped so local=4898.
        mappings = _resolve_canonical_mappings(local_conn, remote_conn)
        assert len(mappings) == 1
        assert mappings[0]["local_account_code"] == "4898"
        assert mappings[0]["remote_account_code"] == "4166"

    def test_no_flags_defaults_to_local(self, local_conn, remote_conn):
        _seed_account(local_conn, "4166", "C/C Beta", "asset")
        add_account_mapping(local_conn, "4166", "4898", "EUR C/C")
        mappings = _resolve_canonical_mappings(local_conn, remote_conn)
        assert len(mappings) == 1
        assert mappings[0]["local_account_code"] == "4166"


class TestWriteGuard:
    """Non-canonical databases must reject mapping writes."""

    def test_add_rejected_on_replica(self, local_conn):
        _seed_account(local_conn, "4166", "C/C", "asset")
        _set_canonical(local_conn, "0")
        with pytest.raises(ValueError, match="not the intercompany canonical source"):
            add_account_mapping(local_conn, "4166", "4898")

    def test_delete_rejected_on_replica(self, local_conn):
        _set_canonical(local_conn, "0")
        with pytest.raises(ValueError, match="not the intercompany canonical source"):
            delete_account_mapping(local_conn, "4166", "4898")

    def test_add_allowed_on_canonical(self, local_conn):
        _seed_account(local_conn, "4166", "C/C", "asset")
        _set_canonical(local_conn, "1")
        add_account_mapping(local_conn, "4166", "4898")
        assert len(list_account_mappings(local_conn)) == 1

    def test_add_allowed_when_flag_unset(self, local_conn):
        _seed_account(local_conn, "4166", "C/C", "asset")
        add_account_mapping(local_conn, "4166", "4898")
        assert len(list_account_mappings(local_conn)) == 1


def _seed_bank_tx_with_entry(conn, tx_id, entity_id, bank_account_code, lines):
    """Seed a bank transaction plus its journal entry.

    *bank_account_code* is the TX's own 55xx GL account (``bank_transactions.account_code``).
    *lines* is a list of (account_code, debit, credit) for the journal entry — include
    the bank line and the counter line(s).
    """
    conn.execute(
        "INSERT OR IGNORE INTO entities (id, name, entity_type) "
        "VALUES (?, 'Counterparty', 'supplier')",
        (entity_id,),
    )
    for acct, _debit, _credit in lines:
        _seed_account(conn, acct, f"Account {acct}", "expense")
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, import_batch, entity_id, account_code) "
        "VALUES (?, 'BE00', '2021-04-12', '2021-04-12', '100', 'test', ?, ?)",
        (tx_id, entity_id, bank_account_code),
    )
    entry_id = 1000 + tx_id
    conn.execute(
        "INSERT INTO journal_entries "
        "(id, entry_date, journal_code, description, bank_transaction_id) "
        "VALUES (?, '2021-04-12', 'FIN', 'test', ?)",
        (entry_id, tx_id),
    )
    for acct, debit, credit in lines:
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (?, ?, ?, ?)",
            (entry_id, acct, str(debit), str(credit)),
        )
    conn.commit()


class TestFetchBankEntryAccounts:
    """Test fetching the counter (non-bank) accounts a bank TX is booked to."""

    def test_returns_counter_account_excluding_bank(self, local_conn):
        _seed_bank_tx_with_entry(
            local_conn,
            1,
            entity_id=5,
            bank_account_code="5501",
            lines=[("5501", 0, 100), ("705", 100, 0)],
        )
        result = _fetch_bank_entry_accounts(local_conn, 5)
        assert result == {1: ["705"]}

    def test_includes_writeoff_line(self, local_conn):
        _seed_bank_tx_with_entry(
            local_conn,
            1,
            entity_id=5,
            bank_account_code="5501",
            lines=[("5501", 0, 100), ("612", 99, 0), ("659", 1, 0)],
        )
        result = _fetch_bank_entry_accounts(local_conn, 5)
        assert result[1] == ["612", "659"]

    def test_unbooked_tx_absent(self, local_conn):
        # Bank TX with no journal entry → not in result
        local_conn.execute(
            "INSERT INTO entities (id, name, entity_type) VALUES (5, 'CP', 'supplier')"
        )
        _seed_account(local_conn, "5501", "Bank", "asset")
        local_conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, import_batch, "
            "entity_id, account_code) "
            "VALUES (1, 'BE00', '2021-04-12', '2021-04-12', '100', 'test', 5, '5501')"
        )
        local_conn.commit()
        assert _fetch_bank_entry_accounts(local_conn, 5) == {}


class TestBookingSymmetry:
    """Test booking-account consistency on matched bank TX pairs."""

    @staticmethod
    def _pair(local_id, remote_id):
        return {"local": {"id": local_id}, "remote": {"id": remote_id}}

    def test_consistent_pnl_mirror(self):
        # Local books 705 (sale), remote books 612 (purchase); mapping 705<->612.
        matched = [self._pair(1, 10)]
        local_accounts = {1: ["705"]}
        remote_accounts = {10: ["612"]}
        mappings = [{"local_account_code": "705", "remote_account_code": "612"}]
        result = _check_booking_symmetry(matched, local_accounts, remote_accounts, mappings)
        assert len(result["consistent"]) == 1
        assert result["consistent"][0]["recognized_pairs"] == [("705", "612")]
        assert result["inconsistent"] == []
        assert result["unbooked"] == []

    def test_inconsistent_when_no_mapping_connects(self):
        matched = [self._pair(1, 10)]
        local_accounts = {1: ["705"]}
        remote_accounts = {10: ["614"]}  # mapping says 612, not 614
        mappings = [{"local_account_code": "705", "remote_account_code": "612"}]
        result = _check_booking_symmetry(matched, local_accounts, remote_accounts, mappings)
        assert result["consistent"] == []
        assert len(result["inconsistent"]) == 1
        assert result["inconsistent"][0]["local_accounts"] == ["705"]
        assert result["inconsistent"][0]["remote_accounts"] == ["614"]

    def test_balance_account_mirror(self):
        # Current-account movement: 4166 <-> 4898.
        matched = [self._pair(1, 10)]
        result = _check_booking_symmetry(
            matched,
            {1: ["4166"]},
            {10: ["4898"]},
            [{"local_account_code": "4166", "remote_account_code": "4898"}],
        )
        assert len(result["consistent"]) == 1

    def test_writeoff_line_does_not_break_consistency(self):
        # Local has a write-off 659 line alongside 612; mapping connects the real pair.
        matched = [self._pair(1, 10)]
        result = _check_booking_symmetry(
            matched,
            {1: ["612", "659"]},
            {10: ["705"]},
            [{"local_account_code": "612", "remote_account_code": "705"}],
        )
        assert len(result["consistent"]) == 1
        assert result["inconsistent"] == []

    def test_unbooked_side_skipped(self):
        matched = [self._pair(1, 10)]
        result = _check_booking_symmetry(
            matched,
            {1: ["705"]},
            {},  # remote not booked
            [{"local_account_code": "705", "remote_account_code": "612"}],
        )
        assert result["consistent"] == []
        assert result["inconsistent"] == []
        assert len(result["unbooked"]) == 1
        assert result["unbooked"][0]["unbooked_side"] == "remote"

    def test_pnl_mapping_type_is_valid(self):
        assert "pnl" in VALID_MAPPING_TYPES
