"""Tests for the accountant purchase-journal parser + VAT-deduction import."""

from decimal import Decimal

import pytest

from komptine import accountant_journal
from komptine.accountant_journal import (
    JournalBooking,
    import_journal_deductions,
    parse_journal_text,
)

# A synthetic purchase journal mirroring the real ``pdftotext -layout`` shape:
# a booking-header line (booking no. + far-right invoice number), a date line,
# a 440000 supplier line, an expense line, and VAT lines. Covers a deducted
# purchase, a 0% purchase, a reverse-charge booking and a credit note.
# Column widths are compressed vs the real PDF (the parser is token/regex-based,
# not column-position based); only the ≥2-space gaps and the last number per
# line carry meaning.
JOURNAL_2024 = """\
maandag 14 april 2025 09:41      00000000001 - ALPHA      Pagina 1 van 3
        Dagboek: ACH - JOURNAL D'ACHATS - Periode: 8 / 2024
 Grootboekrekening   Naam leverancier   Debet   Btw   Grondslag   Btw-bedrag

* 24600211                                              00000358
        09-08-2024
        440000 23 - EXEMPLE ACCOUNTANCY BV   786,50        EXEMPLE BV - 00000358
        613000 Erelonen   650,00   5   650,00    EXEMPLE BV
        411000 Aftrekbare BTW op aankopen   136,50   5   136,50   EXEMPLE BV

  24600212                                              V24/00000417
        22-08-2024
        440000 61 - Verzekeringen Exemple   173,40        Polis 08/2024
        613500 Verzekeringen   173,40   0%   173,40   Polis 08/2024

  24600213                                              2024-017
        06-08-2024
        440000 48 - Dakwerken Marie Exemple   8.400,00        Herstelling dak
        611000 Onderhoud terreinen en gebouwen   8.400,00   A1   8.400,00   dak
        451000 Verschuldigde BTW   1.764,00   A1   -1.764,00   Herstelling dak
        611000 Onderhoud terreinen en gebouwen   1.764,00   A1   1.764,00   Niet-aftr

  24600214                                              CN-2024-31
        28-08-2024              CN
        440000 75 - Energie Exemple   145,20        Refund
        612000 Elektriciteit   120,00   5   -120,00   Refund
        411000 Aftrekbare BTW op aankopen   25,20   5   -25,20   Refund
                Maandelijkse totalen   ...   ...   Aankoopfactuur   ...   ...
"""


def test_parse_deducted_and_nondeducted():
    bookings = parse_journal_text(JOURNAL_2024, 2024)
    by_doc = {b.document_number: b for b in bookings}
    assert set(by_doc) == {"00000358", "V24/00000417", "2024-017", "CN-2024-31"}

    accountant_bk = by_doc["00000358"]
    assert accountant_bk.deducted is True
    assert accountant_bk.deducted_vat == Decimal("136.50")
    assert accountant_bk.date == "2024-08-09"
    assert accountant_bk.total == Decimal("786.50")
    assert "EXEMPLE" in (accountant_bk.supplier or "")

    exempt_bk = by_doc["V24/00000417"]
    assert exempt_bk.deducted is False  # 0% purchase, no 411 line
    assert exempt_bk.deducted_vat == Decimal("0")


def test_parse_reverse_charge_not_deducted():
    """A co-contractor booking self-assesses on 451 but books no 411 → not deducted."""
    bookings = parse_journal_text(JOURNAL_2024, 2024)
    works = next(b for b in bookings if b.document_number == "2024-017")
    assert works.has_reverse_charge is True
    assert works.deducted is False
    assert works.deducted_vat == Decimal("0")


def test_parse_credit_note_negative_deduction():
    bookings = parse_journal_text(JOURNAL_2024, 2024)
    cn = next(b for b in bookings if b.document_number == "CN-2024-31")
    assert cn.is_credit_note is True
    assert cn.deducted_vat == Decimal("-25.20")  # reverses a deduction
    assert cn.deducted is True  # it carries a (signed) 411 line


def test_parse_ignores_monthly_totals_and_headers():
    bookings = parse_journal_text(JOURNAL_2024, 2024)
    # Exactly four real bookings — the "Maandelijkse totalen" row is not one.
    assert len(bookings) == 4


def _insert_doc(conn, doc_id, number, date, incl, supplier="Sup", dtype="purchase_invoice"):
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, '0', '0', ?, 'f.pdf')",
        (doc_id, f"ch_{doc_id}", dtype, supplier, number, date, str(incl)),
    )


def test_import_records_the_booking_against_the_matched_document(db_conn, monkeypatch):
    """The import writes the archive; the deduction fact is derived from it."""
    _insert_doc(db_conn, "d_acc", "00000358", "2024-08-09", "786.50", "EXEMPLE ACCOUNTANCY BV")
    _insert_doc(db_conn, "d_ins", "V24/00000417", "2024-08-22", "173.40", "Verzekeringen Exemple")
    db_conn.commit()

    monkeypatch.setattr(
        accountant_journal,
        "parse_purchase_journal",
        lambda p: parse_journal_text(JOURNAL_2024, 2024),
    )
    report = import_journal_deductions(db_conn, ["dummy.pdf"], dry_run=False)

    acc = db_conn.execute(
        "SELECT deducted_vat, year, period, source FROM accountant_journal_bookings "
        "WHERE matched_document_id = 'd_acc'"
    ).fetchone()
    assert Decimal(acc["deducted_vat"]) == Decimal("136.50")
    assert (acc["year"], acc["period"], acc["source"]) == (2024, "2024-Q3", "accountant_journal")

    ins = db_conn.execute(
        "SELECT deducted_vat FROM accountant_journal_bookings WHERE matched_document_id = 'd_ins'"
    ).fetchone()
    assert Decimal(ins["deducted_vat"]) == Decimal("0")  # booked, not deducted

    assert report.applied is True
    assert len(report.matched) >= 2


def test_import_archives_all_bookings(db_conn, monkeypatch):
    """Every parsed booking is archived (journal numbers saved), matched or not."""
    _insert_doc(db_conn, "d_acc", "00000358", "2024-08-09", "786.50", "EXEMPLE ACCOUNTANCY BV")
    db_conn.commit()
    monkeypatch.setattr(
        accountant_journal,
        "parse_purchase_journal",
        lambda p: parse_journal_text(JOURNAL_2024, 2024),
    )
    import_journal_deductions(db_conn, ["dummy.pdf"], dry_run=False)

    rows = db_conn.execute(
        "SELECT document_number, period, matched_document_id, match_method, deducted_vat "
        "FROM accountant_journal_bookings ORDER BY document_number"
    ).fetchall()
    assert len(rows) == 4  # all four bookings archived
    by_doc = {r["document_number"]: r for r in rows}
    assert by_doc["00000358"]["matched_document_id"] == "d_acc"
    assert by_doc["00000358"]["period"] == "2024-Q3"
    # An unmatched booking is archived with NULL matched_document_id.
    assert by_doc["2024-017"]["matched_document_id"] is None

    # Re-import is idempotent (delete + repopulate, not duplicate).
    import_journal_deductions(db_conn, ["dummy.pdf"], dry_run=False)
    assert db_conn.execute("SELECT COUNT(*) FROM accountant_journal_bookings").fetchone()[0] == 4


def test_import_dry_run_writes_nothing(db_conn, monkeypatch):
    _insert_doc(db_conn, "d_acc", "00000358", "2024-08-09", "786.50")
    db_conn.commit()
    monkeypatch.setattr(
        accountant_journal,
        "parse_purchase_journal",
        lambda p: parse_journal_text(JOURNAL_2024, 2024),
    )
    report = import_journal_deductions(db_conn, ["dummy.pdf"], dry_run=True)
    n = db_conn.execute("SELECT COUNT(*) c FROM accountant_journal_bookings").fetchone()["c"]
    assert n == 0  # nothing written
    assert report.applied is False
    assert any(m.booking.document_number == "00000358" and m.document_ids for m in report.matches)


def test_a_shared_invoice_number_records_the_first_matched_row(db_conn, monkeypatch):
    """Duplicate imports of one pièce: the archive keeps the row it matched."""
    _insert_doc(db_conn, "dup_a", "00000358", "2024-08-09", "786.50")
    _insert_doc(db_conn, "dup_b", "00000358", "2024-08-09", "786.50")  # duplicate import
    db_conn.commit()
    monkeypatch.setattr(
        accountant_journal,
        "parse_purchase_journal",
        lambda p: parse_journal_text(JOURNAL_2024, 2024),
    )
    import_journal_deductions(db_conn, ["dummy.pdf"], dry_run=False)
    row = db_conn.execute(
        "SELECT matched_document_id FROM accountant_journal_bookings "
        "WHERE document_number = '00000358'"
    ).fetchone()
    assert row["matched_document_id"] in {"dup_a", "dup_b"}


def test_import_fallback_by_amount_when_number_differs(db_conn, monkeypatch):
    """A booking whose number is absent matches on supplier+amount+date."""
    # komptine stored a different number but same supplier/amount/date.
    _insert_doc(db_conn, "d_alt", "ACC-INV-777", "2024-08-09", "786.50", "EXEMPLE ACCOUNTANCY BV")
    db_conn.commit()
    monkeypatch.setattr(
        accountant_journal,
        "parse_purchase_journal",
        lambda p: parse_journal_text(JOURNAL_2024, 2024),
    )
    report = import_journal_deductions(db_conn, ["dummy.pdf"], dry_run=False)
    row = db_conn.execute(
        "SELECT deducted_vat FROM accountant_journal_bookings WHERE matched_document_id='d_alt'"
    ).fetchone()
    assert Decimal(row["deducted_vat"]) == Decimal("136.50")
    assert any(m.method == "supplier_amount_date" for m in report.matched)


def test_the_archived_year_is_the_journal_year_not_the_invoice_date(db_conn, monkeypatch):
    """An invoice dated 2022 but booked in the 2024 journal → deducted in 2024."""
    _insert_doc(db_conn, "d_old", "00000358", "2022-03-01", "786.50")
    db_conn.commit()
    monkeypatch.setattr(
        accountant_journal,
        "parse_purchase_journal",
        lambda p: parse_journal_text(JOURNAL_2024, 2024),
    )
    import_journal_deductions(db_conn, ["dummy.pdf"], dry_run=False)
    row = db_conn.execute(
        "SELECT year, period FROM accountant_journal_bookings WHERE matched_document_id = 'd_old'"
    ).fetchone()
    assert (row["year"], row["period"]) == (2024, "2024-Q3")


def test_reconcile_vs_submitted_filed_matches(db_conn, monkeypatch):
    import json

    from komptine.accountant_journal import reconcile_deductions_vs_submitted

    # The journal nets 136.50 + (-25.20) = 111.30 of deducted VAT in 2024-Q3.
    db_conn.execute(
        "INSERT INTO vat_submissions (year, period, period_type, submission_date, grid_data) "
        "VALUES (2024, 3, 'quarter', '2024-10-20', ?)",
        (json.dumps({"59": "111.30"}),),
    )
    db_conn.commit()
    monkeypatch.setattr(
        accountant_journal,
        "parse_purchase_journal",
        lambda p: parse_journal_text(JOURNAL_2024, 2024),
    )
    rows = reconcile_deductions_vs_submitted(db_conn, ["dummy.pdf"])
    assert len(rows) == 1
    r = rows[0]
    assert (r.year, r.quarter) == (2024, 3)
    assert r.filed is True
    assert r.journal_deducted == Decimal("111.30")
    assert r.submitted_grid59 == Decimal("111.30")
    assert r.diff == Decimal("0")
    assert r.recoverable == Decimal("0")


def test_reconcile_unfiled_period_is_recoverable(db_conn, monkeypatch):
    """A deduction booked into a period with no filed return is recoverable."""
    from komptine.accountant_journal import (
        reconcile_deductions_vs_submitted,
        recoverable_deductions,
    )

    # No vat_submissions row for 2024-Q3 → the period was never filed.
    _insert_doc(db_conn, "d_acc", "00000358", "2024-08-09", "786.50")
    db_conn.commit()
    monkeypatch.setattr(
        accountant_journal,
        "parse_purchase_journal",
        lambda p: parse_journal_text(JOURNAL_2024, 2024),
    )
    rows = reconcile_deductions_vs_submitted(db_conn, ["dummy.pdf"])
    r = rows[0]
    assert r.filed is False
    assert r.recoverable == Decimal("111.30")  # booked, never submitted

    rec = recoverable_deductions(db_conn, ["dummy.pdf"])
    # the accountants' own booking (deducted, unfiled period) is recoverable and matched
    assert any(m.booking.document_number == "00000358" and m.document_ids for m in rec)


def test_period_filed_reads_a_dated_nil_return_as_filed(db_conn):
    """vat.submission_is_filed: a dated row without grids is a filed nil return;
    only the undated, grid-less marker row is a period never filed."""
    from komptine.accountant_journal import _period_is_filed

    db_conn.execute(
        "INSERT INTO vat_submissions (year, period, period_type, submission_date, grid_data) "
        "VALUES (2024, 2, 'quarter', '2024-07-19', '{}'), (2024, 3, 'quarter', '', '{}')"
    )
    assert _period_is_filed(db_conn, 2024, 2) == (True, Decimal("0"))
    assert _period_is_filed(db_conn, 2024, 3) == (False, Decimal("0"))


def test_booking_deducted_property():
    b = JournalBooking(
        2024, "1", "X", "2024-01-01", False, "S", Decimal("10"), Decimal("2.1"), Decimal("0"), False
    )
    assert b.deducted is True
    b0 = JournalBooking(
        2024, "1", "X", "2024-01-01", False, "S", Decimal("10"), Decimal("0"), Decimal("0"), False
    )
    assert b0.deducted is False


def test_parenthetical_period_overrides_index_and_filename():
    """A combined first exercise numbers Nov-2013 as 'Periode: 1 / 2014';
    the parenthetical calendar date is authoritative, and the export-date
    filename year (2025) must be ignored."""
    journal = """\
        Dagboek: 700 - Diensten - Periode: 1 / 2014 (15-11-2013 - 30-11-2013)
 Grootboekrekening   Naam leverancier   Debet   Btw   Grondslag   Btw-bedrag
        31000007                                              2013/0042
        20-11-2013
        440000 71 - DRUKKERIJ EXEMPLE   1.210,00        Drukkerij
        613000 Drukwerk   1.000,00   5   1.000,00   Drukkerij
        411000 Aftrekbare BTW op aankopen   210,00   5   210,00   Drukkerij
"""
    bookings = parse_journal_text(journal, 2025)  # 2025 = export-date filename year
    assert len(bookings) == 1
    b = bookings[0]
    assert b.year == 2013  # from the parenthetical start date, not "/2014" or 2025
    assert b.quarter == 4  # November 2013 = Q4
    assert b.period == "2013-Q4"
    assert b.document_number == "2013/0042"
    assert b.deducted_vat == Decimal("210.00")


def test_parse_purchase_journal_missing_file():
    with pytest.raises(FileNotFoundError):
        accountant_journal.parse_purchase_journal("/nonexistent/journal.PDF", year=2024)


# --- matching the journal's number to komptine's (issue: the missing-invoice alarm) ---


def _doc_with_alloc(conn, doc_id, number, date, incl, supplier="Sup", *, allocated=False):
    _insert_doc(conn, doc_id, number, date, incl, supplier)
    if allocated:
        conn.execute(
            "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
            "currency, counterparty_name, bank_ref, import_batch) "
            "VALUES ('BE00', ?, ?, ?, 'EUR', ?, ?, 'test')",
            (date, date, f"-{incl}", supplier, f"ref-{doc_id}"),
        )
        tx = conn.execute("SELECT id FROM bank_transactions ORDER BY id DESC LIMIT 1").fetchone()[0]
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
            "VALUES (?, ?, ?)",
            (tx, doc_id, str(incl)),
        )


def _match(conn, booking):
    from komptine.accountant_journal import _load_document_index, _match_booking

    by_number, all_rows = _load_document_index(conn)
    return _match_booking(
        booking, by_number, all_rows, amount_tol=Decimal("0.02"), date_window_days=7
    )


def _bk(number, *, total="786.50", date="2024-08-09", supplier="ACME", vat="136.50"):
    return JournalBooking(
        2024,
        "24600211",
        number,
        date,
        False,
        supplier,
        Decimal(total) if total is not None else None,
        Decimal(vat),
        Decimal("0"),
        False,
        quarter=3,
    )


def test_a_leading_zero_does_not_hide_the_invoice(db_conn):
    """The journal writes 0240001 where komptine holds 240001."""
    _doc_with_alloc(db_conn, "d1", "240001", "2024-08-09", "786.50")
    db_conn.commit()
    assert _match(db_conn, _bk("0240001")) == (["d1"], "document_number_relaxed")


def test_a_bracketed_internal_reference_does_not_hide_the_invoice(db_conn):
    """An audit firm's bookings carry '3400000001 [8000000001]'; komptine holds the first."""
    _doc_with_alloc(db_conn, "d1", "3400000001", "2024-08-09", "786.50")
    db_conn.commit()
    assert _match(db_conn, _bk("3400000001 [8000000001]")) == (["d1"], "document_number_relaxed")


def test_a_missing_office_prefix_does_not_hide_the_invoice(db_conn):
    """The journal writes 1000001; komptine holds the social secretariat's own '306/1000001'."""
    _doc_with_alloc(db_conn, "d1", "306/1000001", "2024-08-09", "786.50")
    db_conn.commit()
    assert _match(db_conn, _bk("1000001")) == (["d1"], "document_number_relaxed")


def test_a_short_number_is_never_matched_by_containment(db_conn):
    """Containment on a 3-digit number would be a coincidence, not a match."""
    _doc_with_alloc(db_conn, "d1", "999364", "2023-01-05", "12.00", "Tau BV")
    db_conn.commit()
    assert _match(db_conn, _bk("364")) == ([], "unmatched")


def test_the_allocated_copy_decides_when_one_number_has_several_rows(db_conn):
    """Re-scans share the number; the copy tied to a payment is the pièce."""
    _doc_with_alloc(db_conn, "paid", "INV-7", "2024-08-09", "786.50", allocated=True)
    _doc_with_alloc(db_conn, "scan", "INV-7", "2024-08-09", "786.50")
    db_conn.commit()
    # No amount on the journal line, so amount narrowing cannot run at all.
    assert _match(db_conn, _bk("INV-7", total=None)) == (["paid"], "document_number")


def test_without_an_amount_the_date_still_narrows(db_conn):
    """A booking can carry no 440000 amount; its date is still evidence."""
    _doc_with_alloc(db_conn, "same_day", "INV-7", "2024-08-09", "786.50")
    _doc_with_alloc(db_conn, "months_off", "INV-7", "2024-01-05", "786.50")
    db_conn.commit()
    assert _match(db_conn, _bk("INV-7", total=None)) == (["same_day"], "document_number")


def test_two_indistinguishable_rows_with_one_number_are_both_flagged(db_conn):
    """Same number, same day, neither paid: they are re-scans of one pièce.

    Flagging both is the long-standing behaviour — the stamp is a fact about
    the invoice, and nothing here says which row is the one to keep.
    """
    _doc_with_alloc(db_conn, "a", "INV-7", "2024-08-09", "786.50")
    _doc_with_alloc(db_conn, "b", "INV-7", "2024-08-09", "786.50")
    db_conn.commit()
    ids, method = _match(db_conn, _bk("INV-7", total=None))
    assert sorted(ids) == ["a", "b"]
    assert method == "document_number"


def test_an_unhelpful_number_falls_through_to_amount_and_date(db_conn):
    """Not every 'number' is an invoice number.

    A social secretariat's bookings carry the affiliate reference '38/1 00001', shared by
    three unrelated invoices. Stopping at "ambiguous" threw away a row that
    matches the journal on supplier, amount and date exactly.
    """
    _doc_with_alloc(db_conn, "shared_a", "38/1 00001", "2022-01-28", "16000.00", "OMEGA")
    _doc_with_alloc(db_conn, "shared_b", "38/1 00001", "2025-04-04", "1800.00", "OMEGA")
    _doc_with_alloc(db_conn, "real", "212/1000002", "2024-08-09", "786.50", "OMEGA")
    db_conn.commit()
    assert _match(db_conn, _bk("38/1 00001", supplier="OMEGA")) == (
        ["real"],
        "supplier_amount_date",
    )


def test_a_containment_hit_the_amount_contradicts_is_not_a_match(db_conn):
    """A contractor's invoice 202302001 contains another document's number,
    '2023-02'.

    Nothing in the digits separates them, so an uncorroborated containment hit
    would silently claim a large unrelated document for a small booking —
    and that wrong match would let the missing-invoice alarm pass while the real
    pièce sits in komptine under a copy carrying no number at all.
    """
    _doc_with_alloc(db_conn, "wrong", "2023-02", "2024-08-09", "9000.00", "Beta SRL")
    _doc_with_alloc(db_conn, "real", "", "2024-08-11", "786.50", "Phi SA")
    db_conn.commit()
    assert _match(db_conn, _bk("202302001", supplier="Phi SA")) == (
        ["real"],
        "supplier_amount_date",
    )


def test_a_containment_hit_survives_when_the_journal_carries_no_amount(db_conn):
    """With no 440000 amount there is nothing to corroborate against."""
    _doc_with_alloc(db_conn, "d1", "306/1000001", "2024-08-09", "786.50")
    db_conn.commit()
    assert _match(db_conn, _bk("1000001", total=None)) == (["d1"], "document_number_relaxed")


def test_a_leading_zero_match_needs_no_amount_corroboration(db_conn):
    """Zero-stripped equality is equality; only containment is a guess.

    The journal's 440000 line can legitimately differ from the pièce total —
    a social-secretariat fragment, a two-month telecom invoice booked in halves — so the
    strong number tiers must not start demanding the amounts agree.
    """
    _doc_with_alloc(db_conn, "d1", "240001", "2024-08-09", "3400.00")
    db_conn.commit()
    assert _match(db_conn, _bk("0240001", total="78.00")) == (["d1"], "document_number_relaxed")


def test_the_cent_exact_row_beats_a_merely_close_one(db_conn):
    """Two rides on one day, two cents apart — the tolerance covers both."""
    _doc_with_alloc(db_conn, "close", "RIDE-1", "2024-08-09", "786.48", "Taxi Exemple")
    _doc_with_alloc(db_conn, "exact", "RIDE-2", "2024-08-09", "786.50", "Taxi Exemple")
    db_conn.commit()
    assert _match(db_conn, _bk("Jean Exemple", supplier="Taxi Exemple")) == (
        ["exact"],
        "supplier_amount_date",
    )


def test_duplicate_marked_copies_do_not_defeat_the_exactly_one_rules(db_conn):
    """A small social-secretariat fee sits in komptine as one pièce + 5 marked copies.

    The affiliate reference the journal carries ('403/1000001') names a different
    invoice (present twice, so that tier falls through on contradicted evidence)
    — but the amount+date fallback then found six rows for one pièce and stopped
    at "ambiguous". Duplicate-marked copies are one document, exactly as in the
    auto-matcher's pool.
    """
    _doc_with_alloc(db_conn, "other", "403/1000001", "2024-03-12", "250.00", "Omega ASBL")
    _doc_with_alloc(db_conn, "other2", "403/1000001", "2024-03-12", "250.00", "Omega")
    _doc_with_alloc(
        db_conn, "piece", "405/1000002", "2024-05-06", "2.50", "SECRETARIAT SOCIAL OMEGA"
    )
    for i in range(5):
        _doc_with_alloc(db_conn, f"copy{i}", "405/1000002", "2024-05-06", "2.50", "Omega")
        db_conn.execute("UPDATE documents SET duplicate_of = 'piece' WHERE id = ?", (f"copy{i}",))
    db_conn.commit()
    assert _match(
        db_conn,
        _bk("403/1000001", total="2.50", date="2024-05-06", supplier="Sociaal Secretariaat Omega"),
    ) == (["piece"], "supplier_amount_date")


def test_the_journals_own_day_beats_an_equal_amount_nearby(db_conn):
    """Two €17.80 taxi rides four days apart, both inside the ±7d window.

    Both are allocated, so the sole-allocated rule cannot decide either — but the
    journal books the invoice's own date, and only one row carries that day.
    """
    _doc_with_alloc(
        db_conn,
        "ride_may13",
        "R-0513-001",
        "2024-05-13",
        "17.80",
        "Taxi Exemple S.R.L.",
        allocated=True,
    )
    _doc_with_alloc(
        db_conn,
        "ride_may17",
        "R-0517-002",
        "2024-05-17",
        "17.80",
        "Taxi Exemple S.R.L.",
        allocated=True,
    )
    db_conn.commit()
    assert _match(
        db_conn, _bk("Jean Exemple", total="17.80", date="2024-05-13", supplier="Taxi Exemple srl")
    ) == (
        ["ride_may13"],
        "supplier_amount_date",
    )


def test_a_number_that_resolves_to_nothing_defensible_stays_ambiguous(db_conn):
    """When neither route can decide, say so — the alarm is the point."""
    _doc_with_alloc(db_conn, "a", "INV-7", "2020-01-01", "10.00", "Other")
    _doc_with_alloc(db_conn, "b", "INV-7", "2020-01-01", "20.00", "Other")
    db_conn.commit()
    assert _match(db_conn, _bk("INV-7", total="999.99", date="2024-08-09")) == ([], "ambiguous")


def test_a_foreign_currency_invoice_matches_on_supplier_and_day(db_conn):
    """Omicron bills 40.00 USD; the journal books the EUR equivalent, 36.91.

    No amount rule can bridge that, so the last tier drops the amount — guarded
    by requiring a single candidate for that supplier on that exact day.
    """
    _doc_with_alloc(db_conn, "usd", "", "2024-08-09", "40.00", "Omicron, Inc.")
    db_conn.commit()
    assert _match(db_conn, _bk("", total="36.91", supplier="Omicron Inc.")) == (
        ["usd"],
        "supplier_date",
    )


def test_several_same_day_invoices_from_one_supplier_stay_unmatched(db_conn):
    """Four Omicron invoices dated the same day — nothing picks one."""
    _doc_with_alloc(db_conn, "a", "", "2024-08-09", "40.00", "Omicron, Inc.")
    _doc_with_alloc(db_conn, "b", "", "2024-08-09", "40.00", "Omicron, Inc.")
    db_conn.commit()
    assert _match(db_conn, _bk("", total="36.91", supplier="Omicron Inc.")) == ([], "unmatched")


def _monthly_returns(conn, year, months, grid59="0"):
    import json

    for month in months:
        conn.execute(
            "INSERT INTO vat_submissions (year, period, period_type, submission_date, grid_data) "
            "VALUES (?, ?, 'month', ?, ?)",
            (year, month, f"{year}-{month:02d}-20", json.dumps({"59": grid59})),
        )


def test_period_filed_counts_monthly_returns(db_conn):
    """A monthly filer's quarter is filed once any of its months is."""
    from komptine.accountant_journal import _period_is_filed

    _monthly_returns(db_conn, 2024, (4, 5, 6), grid59="10.00")
    _monthly_returns(db_conn, 2024, (8,), grid59="5.00")
    assert _period_is_filed(db_conn, 2024, 2) == (True, Decimal("30.00"))
    assert _period_is_filed(db_conn, 2024, 3) == (True, Decimal("5.00"))
    assert _period_is_filed(db_conn, 2024, 4) == (False, Decimal("0"))


def _archived_booking(conn, period, booking_no, vat):
    quarter = int(period[-1])
    conn.execute(
        "INSERT INTO accountant_journal_bookings "
        "(source, year, quarter, period, booking_no, document_number, booking_date, "
        "deducted_vat, matched_document_id, match_method) "
        "VALUES ('accountant_journal', ?, ?, ?, ?, ?, ?, ?, NULL, 'unmatched')",
        (
            int(period[:4]),
            quarter,
            period,
            booking_no,
            f"INV-{booking_no}",
            f"{period[:4]}-{3 * quarter - 1:02d}-10",
            vat,
        ),
    )


def test_reclaimable_excludes_months_filed_and_flags_partial_quarters(db_conn):
    """Months filed cover their quarter; a partly filed quarter is to reconcile."""
    import datetime

    from komptine.accountant_journal import journal_reclaimable_from_archive

    _monthly_returns(db_conn, 2023, (1, 2, 3), grid59="210.00")
    _monthly_returns(db_conn, 2023, (5,), grid59="21.00")
    _archived_booking(db_conn, "2023-Q1", "1", "210.00")
    _archived_booking(db_conn, "2023-Q2", "2", "21.00")
    _archived_booking(db_conn, "2023-Q3", "3", "7.00")
    _monthly_returns(db_conn, 2023, (10, 11, 12), grid59="0.00")
    _archived_booking(db_conn, "2023-Q4", "4", "11.00")
    report = journal_reclaimable_from_archive(db_conn, today=datetime.date(2026, 7, 1))

    assert sorted((i["booking_no"], i["to_reconcile"]) for i in report["invoices"]) == [
        ("2", True),
        ("3", False),
        ("4", True),
    ]
    (group,) = report["by_year"]
    assert group["reclaimable"] == Decimal("7.00") and group["n_invoices"] == 1
    assert group["to_reconcile"] == Decimal("32.00") and group["n_to_reconcile"] == 2
    assert report["total_open"] == Decimal("7.00")
