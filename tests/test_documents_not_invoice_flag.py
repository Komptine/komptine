"""Tests for the not_invoice_or_assimilated setter and its exposure surfaces.

The flag gates matching and every VAT computation, so its writer is audited with
a mandatory reason and refuses to exclude a document that is still a payment's
pièce justificative. See design/documents-and-files.md.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from komptine.api import create_app
from komptine.documents import get_document, set_not_invoice_or_assimilated
from komptine.exceptions import ValidationError
from tests.dbtemplate import apply_schema

DOC = "a" * 32
OTHER = "b" * 32


def _insert_document(conn, doc_id: str = DOC, *, not_invoice: int = 0) -> None:
    """Insert a minimal purchase document (money as strings — never floats)."""
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, "
        "is_void, not_invoice_or_assimilated) "
        "VALUES (?, ?, 'purchase_invoice', 'Theta Works NV', ?, '2023-06-14', "
        "'1000.00', '210.00', '1210.00', ?, 0, ?)",
        (doc_id, f"hash-{doc_id}", f"DOC-{doc_id[:4]}", f"{doc_id}.pdf", not_invoice),
    )
    conn.commit()


def _insert_bank_tx(conn, tx_id: int = 1) -> None:
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, currency, bank_ref, import_batch) "
        "VALUES (?, 'BE00000000000000', '2023-06-20', '2023-06-20', "
        "'-1210.00', 'EUR', ?, 'test')",
        (tx_id, f"REF-{tx_id}"),
    )
    conn.commit()


def _allocate(conn, doc_id: str = DOC, tx_id: int = 1) -> None:
    _insert_bank_tx(conn, tx_id)
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '1210.00')",
        (tx_id, doc_id),
    )
    conn.commit()


def _vat_line(conn, doc_id: str = DOC, *, grid: str = "82", vat: str = "210.00") -> None:
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, '21', '1000.00', ?, ?)",
        (doc_id, vat, grid),
    )
    conn.commit()


def _link_entry(conn, doc_id: str = DOC) -> None:
    """Attach the document to an OD entry via entry_document_links."""
    conn.execute(
        "INSERT INTO journal_entries (id, entry_date, journal_code, description) "
        "VALUES (1, '2023-06-30', 'OD', 'Facture à recevoir')"
    )
    conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (1, ?, '1210.00', '2023-06-14')",
        (doc_id,),
    )
    conn.commit()


def _flag(conn, doc_id: str = DOC) -> int:
    return conn.execute(
        "SELECT not_invoice_or_assimilated FROM documents WHERE id = ?", (doc_id,)
    ).fetchone()[0]


def _audit_rows(conn) -> list:
    return conn.execute(
        "SELECT username, action, entity_type, entity_id, changes FROM audit_log ORDER BY id"
    ).fetchall()


# ---------------------------------------------------------------------------
# The setter
# ---------------------------------------------------------------------------


def test_sets_flag_and_audits_with_reason(db_conn):
    _insert_document(db_conn)
    changed = set_not_invoice_or_assimilated(
        db_conn, DOC, value=True, username="tester", reason="vorderingsstaat, not an invoice"
    )
    assert changed is True
    assert _flag(db_conn) == 1

    (row,) = _audit_rows(db_conn)
    assert (row["username"], row["action"], row["entity_type"]) == ("tester", "update", "document")
    changes = json.loads(row["changes"])
    assert changes["not_invoice_or_assimilated"] == {"old": 0, "new": 1}
    assert changes["reason"]["new"] == "vorderingsstaat, not an invoice"


def test_flag_is_visible_through_get_document(db_conn):
    _insert_document(db_conn)
    set_not_invoice_or_assimilated(db_conn, DOC, value=True, username="tester", reason="offerte")
    assert get_document(db_conn, DOC).not_invoice_or_assimilated is True


def test_clearing_the_flag_is_audited(db_conn):
    _insert_document(db_conn, not_invoice=1)
    changed = set_not_invoice_or_assimilated(
        db_conn, DOC, value=False, username="tester", reason="it is a real invoice after all"
    )
    assert changed is True
    assert _flag(db_conn) == 0
    assert len(_audit_rows(db_conn)) == 1


def test_no_op_writes_nothing(db_conn):
    _insert_document(db_conn)
    assert (
        set_not_invoice_or_assimilated(
            db_conn, DOC, value=False, username="tester", reason="already off"
        )
        is False
    )
    assert _audit_rows(db_conn) == []


def test_refuses_to_exclude_an_allocated_document_carrying_vat(db_conn):
    """Excluding it would drop real VAT while the payment reads as documented."""
    _insert_document(db_conn)
    _vat_line(db_conn, grid="82", vat="210.00")
    _allocate(db_conn)
    with pytest.raises(ValidationError, match="1 allocation"):
        set_not_invoice_or_assimilated(
            db_conn, DOC, value=True, username="tester", reason="offerte"
        )
    assert _flag(db_conn) == 0
    assert _audit_rows(db_conn) == []


def test_refuses_to_exclude_an_entry_linked_document_carrying_vat(db_conn):
    """entry_document_links is the second way a document funds a booking."""
    _insert_document(db_conn)
    _vat_line(db_conn, grid="82", vat="210.00")
    _link_entry(db_conn)
    with pytest.raises(ValidationError, match="1 entry link"):
        set_not_invoice_or_assimilated(
            db_conn, DOC, value=True, username="tester", reason="offerte"
        )
    assert _flag(db_conn) == 0


def test_a_zero_vat_real_grid_is_still_refused(db_conn):
    """A 0-VAT grid-82 line is not neutral: its base feeds the return."""
    _insert_document(db_conn)
    _vat_line(db_conn, grid="82", vat="0.00")
    _allocate(db_conn)
    with pytest.raises(ValidationError, match="VAT-return grids"):
        set_not_invoice_or_assimilated(
            db_conn, DOC, value=True, username="tester", reason="offerte"
        )


def test_allows_excluding_a_linked_vat_neutral_document(db_conn):
    """A tax demand is not an invoice, yet is genuinely the pièce for its payment.

    The usual case is an SPF Finances demand on a TAX/OTHER grid at vat 0.
    Excluding it moves no figure, so the guard must not stand in the way.
    """
    _insert_document(db_conn)
    _vat_line(db_conn, grid="TAX", vat="0.00")
    _allocate(db_conn)
    assert (
        set_not_invoice_or_assimilated(
            db_conn, DOC, value=True, username="tester", reason="avertissement-extrait de rôle"
        )
        is True
    )
    assert _flag(db_conn) == 1


def test_allows_excluding_a_linked_document_with_no_vat_lines(db_conn):
    """No VAT lines = expands to nothing = neutral."""
    _insert_document(db_conn)
    _allocate(db_conn)
    assert (
        set_not_invoice_or_assimilated(db_conn, DOC, value=True, username="tester", reason="bon")
        is True
    )


def test_clearing_is_allowed_even_when_linked(db_conn):
    """A wrong exclusion must always be undoable, VAT lines or not."""
    _insert_document(db_conn, not_invoice=1)
    _vat_line(db_conn)
    _allocate(db_conn)
    _link_entry(db_conn)
    assert (
        set_not_invoice_or_assimilated(
            db_conn, DOC, value=False, username="tester", reason="real invoice"
        )
        is True
    )
    assert _flag(db_conn) == 0


def test_unknown_document_raises(db_conn):
    with pytest.raises(ValidationError, match="not found"):
        set_not_invoice_or_assimilated(db_conn, "z" * 32, value=True, username="tester", reason="r")


@pytest.mark.parametrize(("username", "reason"), [("", "r"), ("   ", "r"), (None, "r")])
def test_username_is_required(db_conn, username, reason):
    _insert_document(db_conn)
    with pytest.raises(ValidationError, match="requires a username"):
        set_not_invoice_or_assimilated(db_conn, DOC, value=True, username=username, reason=reason)
    assert _flag(db_conn) == 0


@pytest.mark.parametrize("reason", ["", "   ", None])
def test_reason_is_required(db_conn, reason):
    _insert_document(db_conn)
    with pytest.raises(ValidationError, match="requires a reason"):
        set_not_invoice_or_assimilated(db_conn, DOC, value=True, username="tester", reason=reason)
    assert _flag(db_conn) == 0


def test_username_and_reason_are_stripped(db_conn):
    _insert_document(db_conn)
    set_not_invoice_or_assimilated(db_conn, DOC, value=True, username="  tester ", reason="  bon  ")
    (row,) = _audit_rows(db_conn)
    assert row["username"] == "tester"
    assert json.loads(row["changes"])["reason"]["new"] == "bon"


# ---------------------------------------------------------------------------
# The flag is what matching and VAT read
# ---------------------------------------------------------------------------


def test_excluded_document_leaves_the_matching_pool(db_conn):
    """The point of the flag: the document stops being a match candidate."""
    from komptine.matching import find_match_candidates

    # Strategy 5 (amount + date) needs an entity on at least one side.
    db_conn.execute("INSERT INTO entities (id, name, entity_type) VALUES (5, 'Theta', 'supplier')")
    _insert_document(db_conn)
    _insert_bank_tx(db_conn, tx_id=7)
    db_conn.execute("UPDATE documents SET entity_id = 5 WHERE id = ?", (DOC,))
    db_conn.execute("UPDATE bank_transactions SET entity_id = 5 WHERE id = 7")
    db_conn.commit()
    candidates, _amb, _amb_rev, _warn = find_match_candidates(db_conn)
    assert [c.document_id for c in candidates] == [DOC]

    set_not_invoice_or_assimilated(
        db_conn, DOC, value=True, username="tester", reason="vorderingsstaat"
    )
    db_conn.commit()
    candidates, _amb, _amb_rev, _warn = find_match_candidates(db_conn)
    assert candidates == []


# ---------------------------------------------------------------------------
# The audit check over legacy rows
# ---------------------------------------------------------------------------


def _linked_check(conn):
    from komptine.audit import run_audit

    result = run_audit(conn, year=2023)
    (check,) = [c for c in result.checks if c.name == "Excluded documents still funding a payment"]
    return check


def test_audit_check_passes_on_a_clean_ledger(db_conn):
    _insert_document(db_conn)
    _vat_line(db_conn)
    _allocate(db_conn)
    assert _linked_check(db_conn).passed


def test_audit_check_flags_a_legacy_excluded_but_allocated_document(db_conn):
    """Rows written before the guard (or by raw SQL) must surface, not hide."""
    _insert_document(db_conn, not_invoice=1)
    _vat_line(db_conn)
    _allocate(db_conn)
    check = _linked_check(db_conn)
    assert not check.passed
    assert check.severity == "warning"
    assert DOC[:8] in check.details


def test_audit_check_flags_an_entry_linked_excluded_document(db_conn):
    _insert_document(db_conn, not_invoice=1)
    _vat_line(db_conn)
    _link_entry(db_conn)
    assert not _linked_check(db_conn).passed


def test_audit_check_accepts_an_attached_vat_neutral_document(db_conn):
    """The SPF-demand pattern is legitimate — reported, never failed."""
    _insert_document(db_conn, not_invoice=1)
    _vat_line(db_conn, grid="TAX", vat="0.00")
    _allocate(db_conn)
    check = _linked_check(db_conn)
    assert check.passed
    assert "1 attached but VAT-neutral" in check.details


def test_audit_check_ignores_a_voided_excluded_document(db_conn):
    _insert_document(db_conn, not_invoice=1)
    _vat_line(db_conn)
    _allocate(db_conn)
    db_conn.execute("UPDATE documents SET is_void = 1 WHERE id = ?", (DOC,))
    db_conn.commit()
    assert _linked_check(db_conn).passed


# ---------------------------------------------------------------------------
# API surface — PATCH /documents/{id}
# ---------------------------------------------------------------------------


@pytest.fixture
def api_client(tmp_path, monkeypatch):
    """A TestClient over a temporary on-disk SQLite DB holding one document."""
    import sqlite3

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    for key in ("TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN"):
        monkeypatch.delenv(key, raising=False)

    db_file: Path = tmp_path / "not_invoice.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    apply_schema(conn)
    _insert_document(conn)
    conn.close()

    def _open(*_args, **_kwargs):
        c = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c

    monkeypatch.setattr("komptine.db.get_connection", _open)
    monkeypatch.setattr("komptine.api.get_connection", _open)
    with TestClient(create_app()) as client:
        client.db_path = db_file  # type: ignore[attr-defined]
        client.open_db = _open  # type: ignore[attr-defined]
        yield client


def test_patch_sets_the_flag_with_a_reason(api_client):
    resp = api_client.patch(
        f"/documents/{DOC}",
        json={"not_invoice_or_assimilated": True, "not_invoice_reason": "bon de livraison"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["not_invoice_or_assimilated"] is True

    conn = api_client.open_db()
    (row,) = _audit_rows(conn)
    assert json.loads(row["changes"])["reason"]["new"] == "bon de livraison"
    conn.close()


def test_patch_without_a_reason_is_refused(api_client):
    resp = api_client.patch(f"/documents/{DOC}", json={"not_invoice_or_assimilated": True})
    assert resp.status_code == 400
    assert "not_invoice_reason" in resp.json()["detail"]

    conn = api_client.open_db()
    assert _flag(conn) == 0
    assert _audit_rows(conn) == []
    conn.close()


def test_patch_with_a_blank_reason_is_refused(api_client):
    resp = api_client.patch(
        f"/documents/{DOC}",
        json={"not_invoice_or_assimilated": True, "not_invoice_reason": "   "},
    )
    assert resp.status_code == 400


def test_patch_is_refused_while_the_document_funds_a_payment(api_client):
    conn = api_client.open_db()
    _vat_line(conn)
    _allocate(conn)
    conn.close()

    resp = api_client.patch(
        f"/documents/{DOC}",
        json={"not_invoice_or_assimilated": True, "not_invoice_reason": "offerte"},
    )
    assert resp.status_code == 400
    assert "allocation" in resp.json()["detail"]

    conn = api_client.open_db()
    assert _flag(conn) == 0
    conn.close()


def test_patch_combines_the_flag_with_other_fields(api_client):
    resp = api_client.patch(
        f"/documents/{DOC}",
        json={
            "not_invoice_or_assimilated": True,
            "not_invoice_reason": "offerte EXEMPLE-1",
            "description": "Quote, restates amounts invoiced separately",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["not_invoice_or_assimilated"] is True
    assert body["description"] == "Quote, restates amounts invoiced separately"


def test_patch_clears_the_flag_with_a_reason(api_client):
    conn = api_client.open_db()
    conn.execute("UPDATE documents SET not_invoice_or_assimilated = 1 WHERE id = ?", (DOC,))
    conn.commit()
    conn.close()

    resp = api_client.patch(
        f"/documents/{DOC}",
        json={"not_invoice_or_assimilated": False, "not_invoice_reason": "it is the invoice"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["not_invoice_or_assimilated"] is False


def test_mark_duplicate_endpoint(api_client):
    conn = api_client.open_db()
    _insert_document(conn, OTHER)
    conn.close()

    resp = api_client.post(
        f"/documents/{DOC}/mark-duplicate",
        json={"original_id": OTHER, "reason": "same pièce, date read one day apart"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "marked"

    conn = api_client.open_db()
    row = conn.execute(
        "SELECT duplicate_of, is_void FROM documents WHERE id = ?", (DOC,)
    ).fetchone()
    assert (row["duplicate_of"], row["is_void"]) == (OTHER, 0)
    (row,) = _audit_rows(conn)
    assert json.loads(row["changes"])["reason"]["new"] == "same pièce, date read one day apart"
    conn.close()


def test_mark_duplicate_endpoint_is_idempotent(api_client):
    conn = api_client.open_db()
    _insert_document(conn, OTHER)
    conn.close()

    body = {"original_id": OTHER, "reason": "rescan"}
    assert api_client.post(f"/documents/{DOC}/mark-duplicate", json=body).json()["status"] == (
        "marked"
    )
    assert api_client.post(f"/documents/{DOC}/mark-duplicate", json=body).json()["status"] == (
        "unchanged"
    )

    conn = api_client.open_db()
    assert len(_audit_rows(conn)) == 1
    conn.close()


def test_mark_duplicate_endpoint_refuses_an_allocated_copy(api_client):
    conn = api_client.open_db()
    _insert_document(conn, OTHER)
    _allocate(conn)
    conn.close()

    resp = api_client.post(
        f"/documents/{DOC}/mark-duplicate", json={"original_id": OTHER, "reason": "rescan"}
    )
    assert resp.status_code == 400
    assert "allocation" in resp.json()["detail"]


def test_unvoid_requires_a_reason(api_client):
    conn = api_client.open_db()
    conn.execute("UPDATE documents SET is_void = 1 WHERE id = ?", (DOC,))
    conn.commit()
    conn.close()

    assert api_client.post(f"/documents/{DOC}/unvoid", json={}).status_code == 422

    resp = api_client.post(f"/documents/{DOC}/unvoid", json={"reason": "pièce found again"})
    assert resp.status_code == 200, resp.text

    conn = api_client.open_db()
    (row,) = _audit_rows(conn)
    assert row["action"] == "unvoid"
    assert json.loads(row["changes"])["reason"]["new"] == "pièce found again"
    conn.close()


# ---------------------------------------------------------------------------
# CLI surface
# ---------------------------------------------------------------------------


class _NoCloseConn:
    """Pass-through wrapper: the CLI closes its connection, the test keeps it."""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def close(self):
        pass


def _run_cli(monkeypatch, conn, args):
    from click.testing import CliRunner

    from komptine.cli import main

    monkeypatch.setattr("komptine.cli._get_conn", lambda _ctx: _NoCloseConn(conn))
    return CliRunner().invoke(main, args)


def test_cli_sets_and_clears_the_flag(db_conn, monkeypatch):
    _insert_document(db_conn)

    result = _run_cli(
        monkeypatch, db_conn, ["doc", "set-not-invoice", DOC, "--reason", "vorderingsstaat"]
    )
    assert result.exit_code == 0, result.output
    assert _flag(db_conn) == 1

    result = _run_cli(
        monkeypatch,
        db_conn,
        ["doc", "set-not-invoice", DOC, "--clear", "--reason", "real invoice"],
    )
    assert result.exit_code == 0, result.output
    assert _flag(db_conn) == 0
    assert len(_audit_rows(db_conn)) == 2


def test_cli_reports_a_no_op(db_conn, monkeypatch):
    _insert_document(db_conn)
    result = _run_cli(
        monkeypatch, db_conn, ["doc", "set-not-invoice", DOC, "--clear", "--reason", "already off"]
    )
    assert result.exit_code == 0
    assert "no change" in result.output
    assert _audit_rows(db_conn) == []


def test_cli_mark_duplicate(db_conn, monkeypatch):
    _insert_document(db_conn)
    _insert_document(db_conn, OTHER)
    result = _run_cli(
        monkeypatch, db_conn, ["doc", "mark-duplicate", DOC, OTHER, "--reason", "rescan"]
    )
    assert result.exit_code == 0, result.output
    assert (
        db_conn.execute("SELECT duplicate_of FROM documents WHERE id = ?", (DOC,)).fetchone()[0]
        == OTHER
    )
