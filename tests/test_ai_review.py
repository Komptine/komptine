"""Tests for the AI document<->entry review control (ai_review.py).

The model call is always stubbed — these tests cover the deterministic parts:
universe construction, reproducible sampling, context assembly, persistence,
verdict counting/ordering, and the cap/empty-universe edge cases.
"""

from __future__ import annotations

import pytest

from komptine import ai_review
from tests.synthetic import fake_vat


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
def _acct(conn, code, atype):
    conn.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
        (code, f"Acct {code}", atype),
    )


def _entity(conn, eid, name):
    conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (?, ?, 'supplier')", (eid, name)
    )


def _doc(
    conn,
    did,
    *,
    supplier="ACME",
    amount="1210.00",
    file_key=None,
    content_type="application/pdf",
    addressee=1,
):
    fk = file_key if file_key is not None else f"f-{did}"
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, file_key, addressee_entity_id) "
        "VALUES (?, ?, 'purchase_invoice', ?, ?, '2024-03-15', '1000.00', '210.00', ?, ?, ?, ?)",
        (did, f"ch-{did}", supplier, f"NUM-{did}", amount, f"{did}.pdf", fk, addressee),
    )
    if fk:
        conn.execute(
            "INSERT INTO document_files (id, filename, content_type, file_size, document_id) "
            "VALUES (?, ?, ?, 1000, ?)",
            (fk, f"{did}.pdf", content_type, did),
        )


def _bank_pair(conn, i, did):
    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
        "counterparty_name, import_batch) VALUES (?, 'BE0001', ?, ?, '-1210.00', 'ACME', 'b1')",
        (i, f"2024-03-{i:02d}", f"2024-03-{i:02d}"),
    )
    conn.execute(
        "INSERT INTO journal_entries "
        "(id, entry_date, journal_code, description, bank_transaction_id) "
        "VALUES (?, ?, 'ACH', 'Achat ACME', ?)",
        (i, f"2024-03-{i:02d}", i),
    )
    conn.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, '611000', '1000.00', '0')",
        (i,),
    )
    conn.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, '550000', '0', '1210.00')",
        (i,),
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '1210.00')",
        (i, did),
    )


def _od_pair(conn, eid, did):
    conn.execute(
        "INSERT INTO journal_entries (id, entry_date, journal_code, description) "
        "VALUES (?, ?, 'OD', 'Écriture OD')",
        (eid, f"2024-06-{eid % 28 + 1:02d}"),
    )
    conn.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, '611000', '500.00', '0')",
        (eid,),
    )
    conn.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, '440000', '0', '500.00')",
        (eid,),
    )
    conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, ?, '500.00', '2024-06-15')",
        (eid, did),
    )


def _setup(conn, n_alloc=10, n_edl=2):
    conn.execute("INSERT INTO company_info (key, value) VALUES ('name', 'Gamma SA')")
    conn.execute("INSERT INTO company_info (key, value) VALUES ('vat_number', ?)", (fake_vat(3),))
    _acct(conn, "611000", "expense")
    _acct(conn, "550000", "asset")
    _acct(conn, "440000", "liability")
    _entity(conn, 1, "Gamma SA")
    for i in range(1, n_alloc + 1):
        _doc(conn, f"doc{i}")
        _bank_pair(conn, i, f"doc{i}")
    for j in range(1, n_edl + 1):
        _doc(conn, f"docE{j}")
        _od_pair(conn, 100 + j, f"docE{j}")
    conn.commit()


def _stub_model(monkeypatch, verdict_map=None, default="ok"):
    """Replace the network-facing pieces so run_review is fully offline."""
    monkeypatch.setattr(ai_review, "is_configured", lambda: True)
    monkeypatch.setattr(ai_review, "_get_client", lambda: object())

    def fake_review(client, company_name, company_vat, ctx):
        did = ctx["pair"]["document_id"]
        verdict = (verdict_map or {}).get(did, default)
        errs = ["amount_mismatch"] if verdict == "wrong" else []
        return ai_review._res(ctx, verdict, "high", errs, f"canned {verdict}", {"amount": {}})

    monkeypatch.setattr(ai_review, "_review_pair", fake_review)


# --------------------------------------------------------------------------- #
# Universe + counts + sampling
# --------------------------------------------------------------------------- #
def test_counts(db_conn):
    _setup(db_conn, n_alloc=10, n_edl=2)
    assert ai_review.count_documented_pairs(db_conn, 2024) == 12
    assert ai_review.count_entries(db_conn, 2024) == 12
    # A year with no bookings is empty.
    assert ai_review.count_documented_pairs(db_conn, 2023) == 0


def test_universe_excludes_void_documents(db_conn):
    _setup(db_conn, n_alloc=3, n_edl=0)
    db_conn.execute("UPDATE documents SET is_void = 1 WHERE id = 'doc1'")
    db_conn.commit()
    universe = ai_review._universe(db_conn, 2024)
    ids = {p["document_id"] for p in universe}
    assert ids == {"doc2", "doc3"}
    assert ai_review.count_documented_pairs(db_conn, 2024) == 2


def test_sample_is_reproducible_for_a_seed(db_conn):
    _setup(db_conn, n_alloc=10, n_edl=2)
    universe = ai_review._universe(db_conn, 2024)
    a = ai_review._sample(universe, 5, seed=42)
    b = ai_review._sample(universe, 5, seed=42)
    assert [p["link_id"] for p in a] == [p["link_id"] for p in b]
    assert len(a) == 5
    # A different seed generally draws a different set.
    c = ai_review._sample(universe, 5, seed=99)
    assert [p["link_id"] for p in a] != [p["link_id"] for p in c]


def test_sample_caps_at_universe_size(db_conn):
    _setup(db_conn, n_alloc=3, n_edl=0)
    universe = ai_review._universe(db_conn, 2024)
    assert len(ai_review._sample(universe, 999, seed=1)) == 3


# --------------------------------------------------------------------------- #
# Context assembly
# --------------------------------------------------------------------------- #
def test_build_contexts_carries_booking_and_document(db_conn):
    _setup(db_conn, n_alloc=1, n_edl=0)
    universe = ai_review._universe(db_conn, 2024)
    ctxs = ai_review._build_contexts(db_conn, universe, "Gamma SA")
    assert len(ctxs) == 1
    ctx = ctxs[0]
    assert ctx["file_key"] == "f-doc1"
    assert ctx["content_type"] == "application/pdf"
    booked = ctx["booked"]
    assert booked["company"] == "Gamma SA"
    assert booked["bank_transaction"]["counterparty_name"] == "ACME"
    assert booked["document_as_recorded"]["amount_incl_vat"] == "1210.00"
    assert booked["addressee_recorded"] == "Gamma SA"
    assert any(line["account_code"] == "611000" for line in booked["accounts"])


# --------------------------------------------------------------------------- #
# run_review persistence + counting + ordering
# --------------------------------------------------------------------------- #
def test_run_review_persists_and_counts_ok(db_conn, monkeypatch):
    _setup(db_conn, n_alloc=10, n_edl=2)
    _stub_model(monkeypatch, default="ok")
    run_id = ai_review.run_review(db_conn, year=2024, n=5, seed=7)
    data = ai_review.get_run(db_conn, run_id)
    assert data["run"]["status"] == "completed"
    assert data["run"]["sampled_n"] == 5
    assert data["run"]["universe_size"] == 12
    assert data["run"]["ok_count"] == 5
    assert len(data["results"]) == 5
    assert {r["verdict"] for r in data["results"]} == {"ok"}


def test_run_review_mixed_verdicts_counts_and_ordering(db_conn, monkeypatch):
    # Exactly four pairs so all are drawn regardless of the seed.
    _setup(db_conn, n_alloc=3, n_edl=1)
    verdicts = {"doc1": "wrong", "doc2": "suspect", "doc3": "unverifiable", "docE1": "ok"}
    _stub_model(monkeypatch, verdict_map=verdicts)
    run_id = ai_review.run_review(db_conn, year=2024, n=50)
    data = ai_review.get_run(db_conn, run_id)
    run = data["run"]
    assert (
        run["wrong_count"],
        run["suspect_count"],
        run["unverifiable_count"],
        run["ok_count"],
    ) == (1, 1, 1, 1)
    # Worst-first ordering: wrong, suspect, unverifiable, ok.
    assert [r["verdict"] for r in data["results"]] == ["wrong", "suspect", "unverifiable", "ok"]
    wrong = data["results"][0]
    assert wrong["error_types"] == ["amount_mismatch"]
    assert wrong["document_id"] == "doc1"


def test_run_review_clamps_to_max_sample(db_conn, monkeypatch):
    _setup(db_conn, n_alloc=10, n_edl=2)
    _stub_model(monkeypatch)
    monkeypatch.setattr(ai_review, "MAX_SAMPLE", 4)
    run_id = ai_review.run_review(db_conn, year=2024, n=999)
    run = ai_review.get_run(db_conn, run_id)["run"]
    assert run["requested_n"] == 4  # clamped to MAX_SAMPLE
    assert run["sampled_n"] == 4


def test_run_review_empty_universe_completes(db_conn, monkeypatch):
    _setup(db_conn, n_alloc=2, n_edl=0)
    _stub_model(monkeypatch)
    run_id = ai_review.run_review(db_conn, year=2023, n=5)  # no 2023 bookings
    data = ai_review.get_run(db_conn, run_id)
    assert data["run"]["status"] == "completed"
    assert data["run"]["sampled_n"] == 0
    assert data["results"] == []


def test_run_review_rejects_when_not_configured(db_conn, monkeypatch):
    _setup(db_conn, n_alloc=1, n_edl=0)
    monkeypatch.setattr(ai_review, "is_configured", lambda: False)
    from komptine.exceptions import ValidationError

    with pytest.raises(ValidationError):
        ai_review.run_review(db_conn, year=2024, n=1)


def test_list_runs_orders_newest_first(db_conn, monkeypatch):
    _setup(db_conn, n_alloc=3, n_edl=0)
    _stub_model(monkeypatch)
    first = ai_review.run_review(db_conn, year=2024, n=1)
    second = ai_review.run_review(db_conn, year=2024, n=1)
    runs = ai_review.list_runs(db_conn, 2024)
    assert [r["id"] for r in runs[:2]] == [second, first]


# --------------------------------------------------------------------------- #
# Media-type resolution (the unverifiable gate)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "ctype,filename,expected",
    [
        ("application/pdf", "x.pdf", "application/pdf"),
        ("image/jpeg", "x.jpg", "image/jpeg"),
        ("image/png", "x.png", "image/png"),
        (None, "scan.PDF", "application/pdf"),
        (None, "photo.JPEG", "image/jpeg"),
        ("application/pdf; charset=binary", "x.pdf", "application/pdf"),
        ("application/vnd.ms-excel", "book.xlsx", None),
        (None, "book.xlsx", None),
        (None, None, None),
    ],
)
def test_media_type(ctype, filename, expected):
    assert ai_review._media_type(ctype, filename) == expected


def _count_union_params(node):
    """Count schema nodes with a union type (list-valued 'type' or 'anyOf')."""
    total = 0
    if isinstance(node, dict):
        if isinstance(node.get("type"), list) or "anyOf" in node:
            total += 1
        for value in node.values():
            total += _count_union_params(value)
    elif isinstance(node, list):
        for value in node:
            total += _count_union_params(value)
    return total


def test_review_schema_within_anthropic_union_limit():
    # Anthropic structured output rejects schemas with more than 16 union-typed
    # parameters (list 'type' / anyOf) — it compiles them at exponential cost.
    # The stubbed run_review tests never hit the real API, so this guards the
    # schema shape directly.
    assert _count_union_params(ai_review._REVIEW_SCHEMA) <= 16


def test_the_prompt_asks_every_check_of_any_company():
    """The reviewer's instructions describe the checks, never one company's structure."""
    prompt = ai_review._system_prompt("Alpha NV", fake_vat(1))
    assert f'"Alpha NV" (numéro de TVA {fake_vat(1)})' in prompt
    for check in ai_review._CHECK_FIELDS:
        assert f"- {check}:" in prompt
    # The addressee check still flags hard a document billed to someone else.
    assert 'billed to "Alpha NV"? Flag hard if it is billed to a DIFFERENT company' in prompt
    assert "or to a private individual" in prompt
    for structure in ("holding", "group"):
        assert structure not in prompt.lower()


class _FakeBlock:
    def __init__(self, block_type, text=None):
        self.type = block_type
        if text is not None:
            self.text = text


class _FakeResp:
    def __init__(self, content):
        self.content = content


_VALID_PAYLOAD = '{"verdict":"ok","confidence":"high","checks":{},"error_types":[],"summary":"ok"}'


def test_parse_response_finds_text_after_thinking_block():
    # claude-sonnet-5 emits a thinking block before the text answer — the parser
    # must locate the text block rather than assume content[0].
    resp = _FakeResp([_FakeBlock("thinking"), _FakeBlock("text", _VALID_PAYLOAD)])
    parsed = ai_review._parse_response(resp)
    assert parsed is not None and parsed["verdict"] == "ok"


def test_parse_response_none_when_no_text_block():
    resp = _FakeResp([_FakeBlock("thinking")])
    assert ai_review._parse_response(resp) is None


def test_parse_response_rejects_invalid_verdict():
    payload = '{"verdict":"maybe","confidence":"high","checks":{},"error_types":[],"summary":"x"}'
    resp = _FakeResp([_FakeBlock("text", payload)])
    assert ai_review._parse_response(resp) is None


def test_parse_response_strips_code_fences():
    resp = _FakeResp([_FakeBlock("text", "```json\n" + _VALID_PAYLOAD + "\n```")])
    parsed = ai_review._parse_response(resp)
    assert parsed is not None and parsed["verdict"] == "ok"
