"""Three small rules, each with its test.

- ``parse_decimal`` refuses ``NaN`` and ``Infinity`` as amounts, and ``parse_date``
  refuses an impossible ISO date with a ``ValidationError``;
- ``enable_vat_filing`` does not count the explicit not-filed marker as a filed
  return, so it can move its start earlier;
- ``vat_detail`` and ``vat_date_discrepancies`` read a monthly period as a month,
  not as a quarter.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.exceptions import ValidationError
from komptine.utils import parse_date, parse_decimal
from tests.test_vat_filing import Books, _filed_elsewhere


@pytest.mark.parametrize("raw", ["NaN", "nan", "Infinity", "-inf", "sNaN"])
def test_a_number_that_is_not_one_is_refused(raw):
    with pytest.raises(ValidationError, match="not a number"):
        parse_decimal(raw)


def test_ordinary_amounts_still_parse():
    assert parse_decimal("1.234,50".replace(".", "")) == Decimal("1234.50")
    assert parse_decimal("-12.5") == Decimal("-12.5")
    assert parse_decimal("") == Decimal("0")


def test_an_impossible_iso_date_is_a_validation_error():
    with pytest.raises(ValidationError, match="2025-02-30"):
        parse_date("2025-02-30")
    assert parse_date("2025-02-28") == "2025-02-28"


def test_the_not_filed_marker_does_not_hold_the_start_back(db_conn):
    from komptine.vat_filing import enable_vat_filing

    Books(db_conn)
    enable_vat_filing(db_conn, start="2026-Q4", basis="takes over", username="tester")
    _filed_elsewhere(db_conn, 2026, 4, grids="{}", filed_on="")  # explicitly not filed
    mode = enable_vat_filing(db_conn, start="2026-Q3", basis="earlier after all", username="t")
    assert mode.start == (2026, 3)


def test_a_filed_return_still_holds_the_start_back(db_conn):
    from komptine.vat_filing import enable_vat_filing

    Books(db_conn)
    enable_vat_filing(db_conn, start="2026-Q4", basis="takes over", username="tester")
    _filed_elsewhere(db_conn, 2026, 4)
    with pytest.raises(ValidationError, match="filed outside Komptine|cannot move earlier"):
        enable_vat_filing(db_conn, start="2026-Q3", basis="earlier after all", username="t")


def test_a_month_is_a_month_in_the_vat_views(db_conn):
    """A February payment belongs to month 2, not to month 1 read as the first quarter."""
    from komptine.vat import vat_date_discrepancies, vat_detail

    db_conn.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES ('550', 'Banque', 'asset')"
    )
    db_conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, currency, tx_date, booking_date, "
        "amount, counterparty_name, account_code, import_batch) VALUES (1, 'BE00', 'EUR', "
        "'2025-02-10', '2025-02-10', '-121.00', 'Alpha NV', '550', 't')"
    )
    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file) VALUES ('d1', 'c1', 'purchase_invoice', 'Alpha NV', 'F-1', "
        "'2024-12-20', '100.00', '21.00', '121.00', 'EUR', 'f.pdf')"
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('d1', '0.21', '100.00', '21.00', '82')"
    )
    db_conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (1, 'd1', '-121.00')"
    )
    db_conn.commit()
    for view in (vat_detail, vat_date_discrepancies):
        assert view(db_conn, 2025, 1, "month") == [], view.__name__
        assert [r.document_id for r in view(db_conn, 2025, 2, "month")] == ["d1"], view.__name__
