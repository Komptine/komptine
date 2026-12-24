"""The rate of one asset's investment deduction, by year, category and company size.

Regime of assets acquired from 1 January 2025 (law of 12 May 2024, amended by the law of
18 December 2025, art. 32):

* basic deduction 10 %, 20 % for digital assets: a small company only (art. 201 CIR92);
* thematic deduction (energy, transport, environment), on an attestation: 40 % for a small
  company; 30 % for any other company up to assessment year 2026, 40 % from 2027;
* technology deduction (patents): 13,5 % for every company, no attestation.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.biztax import resolve_deduction_rate


@pytest.mark.parametrize(
    ("year", "category", "small", "attestation", "expected"),
    [
        # a small company
        (2025, "standard", True, None, (Decimal("10"), "ordinaire")),
        (2025, "digital", True, None, (Decimal("20"), "digital")),
        (2025, "energy", True, "attestation 1", (Decimal("40"), "energy")),
        (2025, "energy", True, None, (Decimal("10"), "ordinaire")),  # no attestation: basic column
        (2025, "patent", True, None, (Decimal("13.5"), "patent")),
        # any other company: no basic deduction, digital included
        (2025, "standard", False, None, (Decimal("0"), "ordinaire")),
        (2025, "digital", False, None, (Decimal("0"), "ordinaire")),
        (2026, "digital", False, None, (Decimal("0"), "ordinaire")),
        # ... 30 % on thematic assets up to assessment year 2026, 40 % from 2027
        (2025, "energy", False, "attestation 1", (Decimal("30"), "energy")),
        (2026, "energy", False, "attestation 1", (Decimal("40"), "energy")),
        (2025, "energy", False, None, (Decimal("0"), "ordinaire")),
        # ... and the technology deduction like everyone
        (2025, "patent", False, None, (Decimal("13.5"), "patent")),
        # never assessed: the small company's rates stand, and the 275U refuses to be emitted
        (2025, "digital", None, None, (Decimal("20"), "digital")),
        (2025, "energy", None, "attestation 1", (Decimal("40"), "energy")),
        # the years before the reform are not touched by it
        (2024, "digital", False, None, (Decimal("15.5"), "digital")),
        (2024, "energy", False, "attestation 1", (Decimal("15.5"), "energy")),
    ],
)
def test_the_rate_follows_the_size_of_the_company(year, category, small, attestation, expected):
    assert (
        resolve_deduction_rate(
            year,
            category,
            acquisition_date=f"{year}-05-01",
            attestation=attestation,
            small_company=small,
        )
        == expected
    )
