"""The entry page's VAT split agrees with the single resolver.

``vat_expansion_atoms`` is the deductible-VAT resolver; ``expand_entry_vat``
builds the per-entry view the entry page, the expanded journal API and the
accrual base show. The view ignored the fixed-asset register's
``recoverable_vat_override``, so an asset whose VAT was never recovered still
showed a 411 line. The resolver's own dates and exclusions were untested too.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.fixed_assets import add_asset, update_asset
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    expand_entries_vat,
    expand_entry_vat,
    get_journal_entry,
    update_journal_entry,
    vat_expansion_atoms,
)


@pytest.fixture
def books(db_conn):
    for code, label, kind in (
        ("240", "Mobilier", "asset"),
        ("2490", "Amortissements mobilier", "asset"),
        ("411", "TVA à récupérer", "asset"),
        ("440", "Fournisseurs", "liability"),
        ("550", "Banque", "asset"),
        ("6110", "Entretien", "expense"),
        ("6304", "Dotations", "expense"),
        ("62", "Rémunérations", "expense"),
    ):
        add_account(db_conn, code, label, kind)
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE00', 'EUR', '550')"
    )
    db_conn.commit()
    return db_conn


def _entity(conn, name: str) -> int:
    return conn.execute("INSERT INTO entities (name) VALUES (?)", (name,)).lastrowid


def _document(
    conn, doc_id: str, *, base: str, vat: str, date: str = "2025-01-15", grid: str = "82"
) -> None:
    total = str(Decimal(base) + Decimal(vat))
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file) VALUES (?, ?, 'purchase_invoice', 'Alpha NV', ?, ?, ?, ?, ?, "
        "'EUR', 'f.pdf')",
        (doc_id, "c-" + doc_id, "F-" + doc_id, date, base, vat, total),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES (?, '0.21', ?, ?, ?)",
        (doc_id, base, vat, grid),
    )


def _paid(conn, account: str, doc_id: str, amount: str, *, entity_id=None, date="2025-01-15"):
    """A bank payment of ``amount`` booked gross on ``account`` and documented by ``doc_id``."""
    tx = conn.execute(
        "INSERT INTO bank_transactions (bank_account, currency, tx_date, booking_date, amount, "
        "counterparty_name, account_code, import_batch, entity_id) "
        "VALUES ('BE00', 'EUR', ?, ?, ?, 'Alpha NV', '550', 't', ?)",
        (date, date, f"-{amount}", entity_id),
    ).lastrowid
    entry_id = create_journal_entry(
        conn,
        date,
        "ACH",
        "payment",
        [
            JournalEntryLine(account, Decimal(amount), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal(amount)),
        ],
        bank_transaction_id=tx,
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount, "
        "journal_entry_id) VALUES (?, ?, ?, ?)",
        (tx, doc_id, f"-{amount}", entry_id),
    )
    conn.commit()
    return tx, entry_id


def _furniture(conn, tx: int) -> int:
    return add_asset(
        conn,
        label="Bureau",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-01-15",
        acquisition_cost=Decimal("1210.00"),
        useful_life_years=5,
        bank_transaction_id=tx,
    )


def _lines(conn, entry_id: int) -> dict[str, Decimal]:
    expanded = expand_entry_vat(conn, get_journal_entry(conn, entry_id))
    assert sum((ln.debit - ln.credit for ln in expanded.lines), Decimal("0")) == 0
    amounts: dict[str, Decimal] = {}
    for line in expanded.lines:
        amounts[line.account_code] = (
            amounts.get(line.account_code, Decimal("0")) + line.debit - line.credit
        )
    return amounts


def _atom_vat(conn, entry_id: int, **window) -> Decimal:
    return sum(
        (a.deductible_vat for a in vat_expansion_atoms(conn, **window) if a.entry_id == entry_id),
        Decimal("0"),
    )


# --- the register override, in the entry view as in the atoms ------------------------


def test_vat_the_register_says_was_never_recovered_stays_in_the_asset(books):
    _document(books, "d1", base="1000.00", vat="210.00", grid="83")
    tx, entry_id = _paid(books, "240", "d1", "1210.00")
    asset_id = _furniture(books, tx)
    assert _lines(books, entry_id) == {
        "240": Decimal("1000.00"),
        "411": Decimal("210.00"),
        "550": Decimal("-1210.00"),
    }

    update_asset(books, asset_id, recoverable_vat_override="0")
    assert _atom_vat(books, entry_id) == Decimal("0")
    assert _lines(books, entry_id) == {"240": Decimal("1210.00"), "550": Decimal("-1210.00")}


def test_a_partial_override_scales_the_entry_like_the_atoms(books):
    _document(books, "d1", base="1000.00", vat="210.00", grid="83")
    tx, entry_id = _paid(books, "240", "d1", "1210.00")
    update_asset(books, _furniture(books, tx), recoverable_vat_override="84.00")
    assert _atom_vat(books, entry_id) == Decimal("84.00")
    assert _lines(books, entry_id) == {
        "240": Decimal("1126.00"),
        "411": Decimal("84.00"),
        "550": Decimal("-1210.00"),
    }


@pytest.mark.parametrize(("stated", "kept"), [("0", "0"), ("84", "84"), ("315", "210")])
def test_an_override_is_shared_by_all_lines_on_the_asset_account(books, stated, kept):
    _document(books, "d1", base="1000.00", vat="210.00", grid="83")
    tx, entry_id = _paid(books, "240", "d1", "1210.00")
    update_journal_entry(
        books,
        entry_id,
        "2025-01-15",
        "ACH",
        "payment",
        [
            JournalEntryLine("240", Decimal("605"), Decimal("0")),
            JournalEntryLine("240", Decimal("605"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("1210")),
        ],
    )
    update_asset(books, _furniture(books, tx), recoverable_vat_override=stated)

    expected = {"240": Decimal("1210.00") - Decimal(kept), "550": Decimal("-1210.00")}
    if Decimal(kept):
        expected["411"] = Decimal(kept)
    assert _atom_vat(books, entry_id) == Decimal(kept)
    assert _lines(books, entry_id) == expected


def test_an_override_rounds_each_vat_atom_before_grouping_by_rate(books):
    _document(books, "d1", base="1000.00", vat="210.00", grid="83")
    books.execute(
        "UPDATE document_vat_lines SET base_amount = '500', vat_amount = '105' "
        "WHERE document_id = 'd1'"
    )
    books.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('d1', '0.21', '500', '105', '83')"
    )
    tx, entry_id = _paid(books, "240", "d1", "1210.00")
    update_asset(books, _furniture(books, tx), recoverable_vat_override="0.01")

    assert _atom_vat(books, entry_id) == 0
    assert _lines(books, entry_id) == {"240": Decimal("1210.00"), "550": Decimal("-1210.00")}


def test_scoped_atoms_match_the_full_ledger_and_keep_cross_year_vat(books):
    # 2024 is a year of the books: an invoice dated before them is counted with its payment.
    create_journal_entry(
        books,
        "2024-01-02",
        "OD",
        "2024",
        [
            JournalEntryLine("6110", Decimal("1"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("1")),
        ],
    )
    _document(books, "other", base="100", vat="21")
    _, other_id = _paid(books, "6110", "other", "121")
    _document(books, "asset", base="1000", vat="210", date="2024-12-20", grid="83")
    tx, entry_id = _paid(books, "240", "asset", "1210")
    update_asset(books, _furniture(books, tx), recoverable_vat_override="84")

    scoped = vat_expansion_atoms(books, entry_id=entry_id)
    assert scoped == [a for a in vat_expansion_atoms(books) if a.entry_id == entry_id]
    assert {a.recognition_date for a in scoped} == {"2024-12-20"}
    entries = [get_journal_entry(books, eid) for eid in (entry_id, other_id)]
    assert [
        next(line.debit for line in e.lines if line.account_code == "411")
        for e in expand_entries_vat(books, entries)
    ] == [Decimal("84"), Decimal("21")]
    assert vat_expansion_atoms(books, from_date="2025-01-01", entry_id=entry_id) == []


@pytest.mark.parametrize("filed_at", ["2026-06-30", "2026-11-20"])
def test_rate_metadata_keeps_both_equal_amount_atoms_in_a_filed_year(books, filed_at):
    _document(books, "d1", base="1375", vat="210")
    books.execute(
        "UPDATE document_vat_lines SET base_amount = '500', vat_amount = '105' "
        "WHERE document_id = 'd1'"
    )
    books.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('d1', '0.12', '875', '105', '82')"
    )
    _tx, entry_id = _paid(books, "6110", "d1", "1585")
    books.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) VALUES (2025, ?, 'tester')",
        (filed_at,),
    )
    books.commit()

    atoms = vat_expansion_atoms(books, entry_id=entry_id)
    assert sorted((a.vat_rate, a.deductible_vat) for a in atoms) == [
        ("0.12", Decimal("105")),
        ("0.21", Decimal("105")),
    ]
    assert _lines(books, entry_id) == {
        "6110": Decimal("1375"),
        "411": Decimal("210"),
        "550": Decimal("-1585"),
    }


# --- the payroll entity, the recognition dates, the opening ----------------------------


def test_a_payroll_payment_derives_no_vat_in_either_view(books):
    """A payroll provider's payment bundles wages and a fee: its VAT goes through the
    wage breakdown, never through the payment's own entry."""
    payroll = _entity(books, "Social Secretariat")
    books.execute(
        "INSERT INTO company_info (key, value) VALUES ('payroll_entity_id', ?)", (str(payroll),)
    )
    _document(books, "d2", base="500.00", vat="105.00")
    _tx, entry_id = _paid(books, "62", "d2", "605.00", entity_id=payroll)
    assert _lines(books, entry_id) == {"62": Decimal("605.00"), "550": Decimal("-605.00")}
    assert _atom_vat(books, entry_id) == Decimal("0")


@pytest.mark.parametrize(
    ("filed_at", "vat"), [(None, "105"), ("2026-06-30", "0"), ("2026-11-20", "105")]
)
def test_the_entry_view_keeps_the_resolvers_filed_year_payroll_rule(books, filed_at, vat):
    payroll = _entity(books, "Social Secretariat")
    books.execute(
        "INSERT INTO company_info (key, value) VALUES ('payroll_entity_id', ?)", (str(payroll),)
    )
    _document(books, "d2", base="500", vat="105")
    _tx, entry_id = _paid(books, "6110", "d2", "605")
    if filed_at:
        books.execute(
            "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
            "VALUES (2025, ?, 'tester')",
            (filed_at,),
        )
        books.commit()
    assert _atom_vat(books, entry_id) == Decimal(vat)
    assert _lines(books, entry_id).get("411", Decimal("0")) == Decimal(vat)


def test_an_entry_link_recognises_its_vat_at_its_vat_date(books):
    """An OD of 31 March whose document's VAT belongs to 15 April counts in Q2."""
    _document(books, "d3", base="500.00", vat="105.00", date="2025-04-15")
    entry_id = create_journal_entry(
        books,
        "2025-03-31",
        "OD",
        "maintenance invoice",
        [
            JournalEntryLine("6110", Decimal("605"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("605")),
        ],
    )
    books.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, 'd3', '605.00', '2025-04-15')",
        (entry_id,),
    )
    books.commit()
    assert _atom_vat(books, entry_id, from_date="2025-01-01", to_date="2025-03-31") == 0
    q2 = _atom_vat(books, entry_id, from_date="2025-04-01", to_date="2025-06-30")
    assert q2 == Decimal("105.00")
    _document(books, "paid", base="100", vat="21")
    _, paid_id = _paid(books, "6110", "paid", "121")
    entries = [get_journal_entry(books, eid) for eid in (paid_id, entry_id)]
    assert [
        next(line.debit for line in e.lines if line.account_code == "411")
        for e in expand_entries_vat(books, entries)
    ] == [Decimal("21"), q2]


def test_an_opening_entry_carries_no_vat_atom(books):
    _document(books, "d4", base="500.00", vat="105.00", date="2024-12-20")
    entry_id = create_journal_entry(
        books,
        "2025-01-01",
        "OUV",
        "opening",
        [
            JournalEntryLine("6110", Decimal("605"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("605")),
        ],
    )
    books.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, 'd4', '605.00', '2025-01-01')",
        (entry_id,),
    )
    books.commit()
    assert _atom_vat(books, entry_id) == 0
    assert _atom_vat(books, entry_id, exclude_ouv=False) == Decimal("105.00")
    assert _lines(books, entry_id) == {"6110": Decimal("605"), "440": Decimal("-605")}
