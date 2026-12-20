"""What the journal import writes: the booking archive, and only that.

The deduction fact is derived from that archive at read time, so
these tests pin the archive's own rules — chiefly that re-importing one year's
journals does not retract the years that were not re-parsed.
"""

from komptine import accountant_journal
from komptine.accountant_journal import (
    import_journal_deductions,
    parse_journal_text,
)

# One invoice booked twice: 23600001 deducts (a 411 line), 23600002 re-books it
# without deducting and is parsed LAST. Stamping in parse order would leave the
# pièce at "not deducted".
JOURNAL_2023 = """\
        Dagboek: ACH - JOURNAL D'ACHATS - Periode: 1 / 2023 (01-01-2023 - 31-03-2023)
 Grootboekrekening   Naam leverancier   Debet   Btw   Grondslag   Btw-bedrag

* 23600001                                              REBOOK-1
        05-03-2023
        440000 55 - ACME BV   121,00        ACME - REBOOK-1
        613920 Erelonen accountants   100,00   5   100,00    ACME
        411000 Aftrekbare BTW op aankopen   21,00   5   21,00   ACME

* 23600002                                              REBOOK-1
        06-03-2023
        440000 55 - ACME BV   121,00        ACME - REBOOK-1
        613920 Erelonen accountants   121,00   0%   121,00    ACME
"""

# A different year, a different pièce — checks the archive is replaced
# per re-parsed year, not wholesale.
JOURNAL_2024 = """\
        Dagboek: ACH - JOURNAL D'ACHATS - Periode: 3 / 2024 (01-07-2024 - 30-09-2024)
 Grootboekrekening   Naam leverancier   Debet   Btw   Grondslag   Btw-bedrag

* 24600001                                              ACME-2024-9
        12-07-2024
        440000 55 - ACME BV   242,00        ACME - ACME-2024-9
        613920 Erelonen accountants   200,00   5   200,00    ACME
        411000 Aftrekbare BTW op aankopen   42,00   5   42,00   ACME
"""


def _insert_doc(conn, doc_id, number, date, incl, *, duplicate_of=None, is_void=0):
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, "
        "duplicate_of, is_void) "
        "VALUES (?, ?, 'purchase_invoice', 'ACME BV', ?, ?, '0', '0', ?, 'f.pdf', ?, ?)",
        (doc_id, f"ch_{doc_id}", number, date, str(incl), duplicate_of, is_void),
    )


def _archived_vat(conn, doc_id):
    row = conn.execute(
        "SELECT deducted_vat FROM accountant_journal_bookings WHERE matched_document_id = ?",
        (doc_id,),
    ).fetchone()
    return row["deducted_vat"] if row else None


def _journals(monkeypatch, mapping):
    """Patch the PDF parser: each path yields the journal text mapped to it."""
    monkeypatch.setattr(
        accountant_journal,
        "parse_purchase_journal",
        lambda p: parse_journal_text(mapping[str(p)][0], mapping[str(p)][1]),
    )


def _archive_years(conn):
    return [
        (r["year"], r["booking_no"])
        for r in conn.execute(
            "SELECT year, booking_no FROM accountant_journal_bookings ORDER BY year, booking_no"
        ).fetchall()
    ]


def test_re_importing_one_year_keeps_the_other_years_archive(db_conn, monkeypatch):
    """Ingesting a new year's journals must not retract the earlier years.

    Turso auto-commits, so a wholesale delete on a run pointed at one year's
    exports silently strips the bookings the reclamation page reads.
    """
    _insert_doc(db_conn, "d_acme", "REBOOK-1", "2023-03-05", "121.00")
    _insert_doc(db_conn, "d_2024", "ACME-2024-9", "2024-07-12", "242.00")
    db_conn.commit()
    _journals(monkeypatch, {"j2023.pdf": (JOURNAL_2023, 2023), "j2024.pdf": (JOURNAL_2024, 2024)})

    import_journal_deductions(db_conn, ["j2023.pdf"], dry_run=False)
    assert _archive_years(db_conn) == [(2023, "23600001"), (2023, "23600002")]

    # A later run over the new year's journal only.
    import_journal_deductions(db_conn, ["j2024.pdf"], dry_run=False)

    assert _archive_years(db_conn) == [
        (2023, "23600001"),
        (2023, "23600002"),
        (2024, "24600001"),
    ]
    assert _archived_vat(db_conn, "d_acme") == "21.00"
    assert _archived_vat(db_conn, "d_2024") == "42.00"


def test_re_importing_a_year_replaces_that_years_bookings(db_conn, monkeypatch):
    """The re-parsed year is replaced, not appended to."""
    _insert_doc(db_conn, "d_acme", "REBOOK-1", "2023-03-05", "121.00")
    db_conn.commit()
    _journals(monkeypatch, {"j2023.pdf": (JOURNAL_2023, 2023)})

    import_journal_deductions(db_conn, ["j2023.pdf"], dry_run=False)
    import_journal_deductions(db_conn, ["j2023.pdf"], dry_run=False)

    assert _archive_years(db_conn) == [(2023, "23600001"), (2023, "23600002")]


def test_replace_whole_source_drops_years_absent_from_the_run(db_conn, monkeypatch):
    """The opt-out for retracting a bad ingest."""
    _insert_doc(db_conn, "d_acme", "REBOOK-1", "2023-03-05", "121.00")
    _insert_doc(db_conn, "d_2024", "ACME-2024-9", "2024-07-12", "242.00")
    db_conn.commit()
    _journals(monkeypatch, {"j2023.pdf": (JOURNAL_2023, 2023), "j2024.pdf": (JOURNAL_2024, 2024)})

    import_journal_deductions(db_conn, ["j2023.pdf"], dry_run=False)
    import_journal_deductions(db_conn, ["j2024.pdf"], dry_run=False, replace_whole_source=True)

    assert _archive_years(db_conn) == [(2024, "24600001")]


def test_scoped_replacement_leaves_another_source_alone(db_conn, monkeypatch):
    """A different accountant's archive is never touched by this source's run."""
    _insert_doc(db_conn, "d_acme", "REBOOK-1", "2023-03-05", "121.00")
    db_conn.execute(
        "INSERT INTO accountant_journal_bookings (source, year, period, booking_no, "
        "document_number, deducted_vat) VALUES ('another', 2023, '2023-Q1', 'D1', 'X-1', '5.00')"
    )
    db_conn.commit()
    _journals(monkeypatch, {"j2023.pdf": (JOURNAL_2023, 2023)})

    import_journal_deductions(db_conn, ["j2023.pdf"], dry_run=False)

    sources = db_conn.execute(
        "SELECT source, COUNT(*) c FROM accountant_journal_bookings GROUP BY source ORDER BY source"
    ).fetchall()
    assert [(r["source"], r["c"]) for r in sources] == [("accountant_journal", 2), ("another", 1)]
