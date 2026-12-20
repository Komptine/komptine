"""The journal archive's tag: a company setting, never guessed from the rows.

The import of the accountants' purchase journals tags its rows with the archive's source.
The company records that tag (``journal_source``), and the import and the reclamation
page use it. A tag passed with ``--source`` is never renamed, and a mixed archive keeps
both tags, each replaced only by its own re-import.
"""

from __future__ import annotations

import pytest

from komptine.accountant_journal import (
    DEFAULT_SOURCE,
    archive_source,
    import_journal_deductions,
    journal_reclaimable_from_archive,
)
from komptine.company import set_company
from komptine.exceptions import ValidationError
from tests.test_accountant_journal_import_stamping import JOURNAL_2023, _insert_doc, _journals


@pytest.fixture
def books(db_conn, monkeypatch):
    _insert_doc(db_conn, "d_acme", "REBOOK-1", "2023-03-05", "121.00")
    db_conn.commit()
    _journals(monkeypatch, {"j2023.pdf": (JOURNAL_2023, 2023)})
    return db_conn


def _tags(conn) -> list[tuple[str, int]]:
    rows = conn.execute(
        "SELECT source, COUNT(*) AS n FROM accountant_journal_bookings GROUP BY source"
        " ORDER BY source"
    ).fetchall()
    return [(r["source"], r["n"]) for r in rows]


def _import(conn, source=None) -> None:
    import_journal_deductions(conn, ["j2023.pdf"], dry_run=False, source_prefix=source)


def test_without_a_setting_the_default_tag_is_written_and_read(books):
    assert archive_source(books) == DEFAULT_SOURCE == "accountant_journal"
    _import(books)
    assert _tags(books) == [("accountant_journal", 2)]
    assert journal_reclaimable_from_archive(books)["has_data"] is True


def test_an_archive_keeps_its_former_tag_once_the_company_records_it(books):
    """Rows written under the former default stay readable, and a re-import replaces them."""
    _import(books, "former-default")
    assert journal_reclaimable_from_archive(books)["has_data"] is False  # not recorded yet

    set_company(books, {"journal_source": "former-default"}, username="tester")
    books.commit()
    assert archive_source(books) == "former-default"
    assert journal_reclaimable_from_archive(books)["has_data"] is True
    _import(books)  # the default is the recorded tag: the year is replaced, not doubled
    assert _tags(books) == [("former-default", 2)]


def test_a_tag_given_with_source_is_never_renamed(books):
    _import(books, "source_custom")
    _import(books, "source_custom")
    assert _tags(books) == [("source_custom", 2)]
    assert journal_reclaimable_from_archive(books)["has_data"] is False
    assert journal_reclaimable_from_archive(books, source="source_custom")["has_data"] is True


def test_a_mixed_archive_keeps_both_tags(books):
    _import(books, "former-default")
    _import(books, "source_custom")
    set_company(books, {"journal_source": "former-default"}, username="tester")
    books.commit()
    _import(books)
    assert _tags(books) == [("former-default", 2), ("source_custom", 2)]
    report = journal_reclaimable_from_archive(books)
    assert [i["booking_no"] for i in report["invoices"]] == ["23600001"]


def test_a_tag_that_is_no_tag_is_refused(books):
    with pytest.raises(ValidationError, match="journal_source"):
        set_company(books, {"journal_source": "former default; DROP"}, username="tester")
