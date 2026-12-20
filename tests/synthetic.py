"""Synthetic identifiers for the tests: never a real company's, never a valid one by accident.

The privacy guard of the pull requests refuses any IBAN or Belgian enterprise number whose
check digits are valid. So a test:

* uses :func:`fake_iban` / :func:`fake_vat` when it does not care about check digits —
  well-formed values whose check digits are wrong on purpose;
* uses :func:`valid_vat` / :func:`valid_iban` when the code under test checks them — the
  value is computed here from obviously fake digits, so no valid number sits in a test
  file; or the two allowlisted synthetic numbers ``BE0123456749`` / ``BE0987654394`` and
  the public example IBAN ``BE68539007547034``.
"""

from __future__ import annotations

#: IBAN length per country (ISO 13616).
_LENGTHS = {"BE": 16, "NL": 18, "FR": 27, "DE": 22, "LU": 20}


def fake_iban(n: int, country: str = "BE") -> str:
    """A well-formed IBAN with the check digits ``00``, which no valid IBAN has."""
    return f"{country}00{n:0{_LENGTHS[country] - 4}d}"


def fake_vat(n: int) -> str:
    """A well-formed Belgian VAT number whose check digits are wrong (``BE00000000nn``)."""
    if not 1 <= n <= 96:
        raise ValueError("n from 1 to 96")
    return f"BE00000000{n:02d}"  # 00000000 would need the check 97


def valid_vat(n: int) -> str:
    """A Belgian VAT number that passes the modulo-97 check, from the fake digits 09nnnnnn."""
    first8 = f"09{n:06d}"
    return f"BE{first8}{97 - int(first8) % 97:02d}"


def valid_iban(n: int, country: str = "BE") -> str:
    """An IBAN that passes the ISO 13616 check, from the fake account number n."""
    bban = f"{n:0{_LENGTHS[country] - 4}d}"
    digits = "".join(str(int(ch, 36)) for ch in bban + country + "00")
    return f"{country}{98 - int(digits) % 97:02d}{bban}"
