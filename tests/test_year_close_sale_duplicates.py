"""Unresolved duplicate sales must not be frozen into a new annual VAT snapshot."""

from __future__ import annotations

from contextlib import closing
from decimal import Decimal

import pytest

from komptine.documents import clear_duplicate_mark, mark_duplicate
from komptine.exceptions import KomptineError
from komptine.vat import compute_vat_return
from komptine.vat_filing import prepare_return
from komptine.year_close import close_year, integrity_check, is_year_closed
from tests import test_duplicate_rule as sales

connect = sales.connect


@pytest.fixture(params=[None, "2026-001"], ids=["missing-number", "same-number"])
def live_pair(connect, request):
    """Two live sales of the same amount on the same day, pending review."""
    sales._read_sale(connect, sales.FIRST, document_number="2026-001")
    sales._read_sale(connect, sales.SECOND, document_number=request.param)
    with closing(connect()) as conn:
        sales._enable_filing(conn)
        clear_duplicate_mark(conn, sales.SECOND, username="tester", reason="review both scans")
        conn.commit()
        yield conn


@pytest.mark.parametrize("force_warnings", [False, True])
def test_sale_ambiguity_prevents_a_new_snapshot(live_pair, force_warnings):
    with pytest.raises(KomptineError, match="2026-Q3"):
        close_year(live_pair, 2026, force_warnings=force_warnings)
    assert not is_year_closed(live_pair, 2026)


def test_recompute_keeps_both_live_sales_and_close_accepts_the_resolved_pair(live_pair):
    # Integrity checks need the same figures used for existing annual snapshots.
    assert compute_vat_return(live_pair, 2026, 3).grids["54"] == Decimal("420.00")
    mark_duplicate(
        live_pair, sales.SECOND, sales.FIRST, username="tester", reason="confirmed same sale"
    )
    assert compute_vat_return(live_pair, 2026, 3).grids["54"] == Decimal("210.00")
    # Q3 is still unfiled. That blocks a Q4 filing, but not the annual snapshot.
    assert "earlier_quarter_open" in {b.code for b in prepare_return(live_pair, 2026, 4).blockers}
    close_year(live_pair, 2026)
    assert integrity_check(live_pair, 2026)["is_clean"]
