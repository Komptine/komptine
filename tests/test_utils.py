"""Tests for utility functions."""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.exceptions import ValidationError
from komptine.utils import (
    StructuredComm,
    VatNumber,
    compute_composite_hash,
    compute_md5,
    parse_date,
    parse_decimal,
    parse_structured_comm,
)
from tests.synthetic import fake_vat

# --- parse_decimal ---


def test_parse_decimal_normal():
    assert parse_decimal("1234.56") == Decimal("1234.56")


def test_parse_decimal_negative():
    assert parse_decimal("-42.00") == Decimal("-42.00")


def test_parse_decimal_comma_separator():
    assert parse_decimal("1234,56") == Decimal("1234.56")


def test_parse_decimal_whitespace():
    assert parse_decimal("  100.00  ") == Decimal("100.00")


def test_parse_decimal_none():
    assert parse_decimal(None) == Decimal("0")


def test_parse_decimal_empty():
    assert parse_decimal("") == Decimal("0")


def test_parse_decimal_invalid():
    with pytest.raises(ValidationError):
        parse_decimal("not-a-number")


def test_parse_decimal_zero():
    assert parse_decimal("0") == Decimal("0")


# --- parse_date ---


def test_parse_date_dd_mm_yyyy():
    assert parse_date("15/03/2023") == "2023-03-15"


def test_parse_date_already_iso():
    assert parse_date("2023-03-15") == "2023-03-15"


def test_parse_date_whitespace():
    assert parse_date("  15/03/2023  ") == "2023-03-15"


def test_parse_date_invalid():
    with pytest.raises(ValidationError):
        parse_date("32/13/2023")


def test_parse_date_empty():
    with pytest.raises(ValidationError):
        parse_date("")


def test_parse_date_day_month_year_format():
    """Dates from the example CSV: 12/11/2021."""
    assert parse_date("12/11/2021") == "2021-11-12"


# --- compute_md5 ---


def test_compute_md5_string():
    result = compute_md5("test")
    assert isinstance(result, str)
    assert len(result) == 32


def test_compute_md5_bytes():
    result = compute_md5(b"test")
    assert result == compute_md5("test")


def test_compute_md5_deterministic():
    assert compute_md5("hello") == compute_md5("hello")


def test_compute_md5_different_inputs():
    assert compute_md5("a") != compute_md5("b")


# --- compute_composite_hash ---


def test_composite_hash_format():
    result = compute_composite_hash("Acme SPRL", "2023-001", "2023-03-15")
    assert isinstance(result, str)
    assert len(result) == 32


def test_composite_hash_deterministic():
    h1 = compute_composite_hash("Acme", "001", "2023-01-01")
    h2 = compute_composite_hash("Acme", "001", "2023-01-01")
    assert h1 == h2


def test_composite_hash_different_inputs():
    h1 = compute_composite_hash("Acme", "001", "2023-01-01")
    h2 = compute_composite_hash("Acme", "002", "2023-01-01")
    assert h1 != h2


# --- structured communication ---


def test_parse_structured_comm_valid():
    assert parse_structured_comm("+++123/4567/89002+++") == "+++123/4567/89002+++"


def test_parse_structured_comm_embedded():
    text = "Payment ref: +++100/0001/00097+++ for invoice"
    assert parse_structured_comm(text) == "+++100/0001/00097+++"


def test_parse_structured_comm_none():
    assert parse_structured_comm(None) is None


def test_parse_structured_comm_no_match():
    assert parse_structured_comm("no structured comm here") is None


def test_parse_structured_comm_empty():
    assert parse_structured_comm("") is None


def test_structured_comm_checksum_valid():
    # 123/4567/89002: 1234567890 % 97 = 2 → check digits = 02
    assert StructuredComm.parse("+++123/4567/89002+++").is_valid


def test_structured_comm_checksum_invalid_check():
    assert not StructuredComm.parse("+++123/4567/89099+++").is_valid


def test_structured_comm_checksum_slashed_format():
    # Now accepted: slashed format without delimiters is parseable
    assert StructuredComm.parse("123/4567/89002").is_valid


def test_structured_comm_checksum_bad_format():
    assert StructuredComm.parse("not a structured comm") is None


# --- StructuredComm value object ---


class TestStructuredComm:
    """Tests for the StructuredComm value object."""

    def test_parse_plus_delimited(self):
        sc = StructuredComm.parse("+++111/2223/33491+++")
        assert sc is not None
        assert sc.digits == "111222333491"
        assert sc.formatted == "+++111/2223/33491+++"

    def test_parse_star_delimited(self):
        sc = StructuredComm.parse("***111/2223/33491***")
        assert sc is not None
        assert sc.digits == "111222333491"
        assert sc.formatted == "+++111/2223/33491+++"

    def test_parse_slashed_only(self):
        sc = StructuredComm.parse("111/2223/33491")
        assert sc is not None
        assert sc.digits == "111222333491"

    def test_parse_bare_digits(self):
        sc = StructuredComm.parse("111222333491")
        assert sc is not None
        assert sc.digits == "111222333491"
        assert sc.formatted == "+++111/2223/33491+++"

    def test_parse_embedded_in_text(self):
        sc = StructuredComm.parse("Payment ref: +++100/0001/00097+++ for invoice")
        assert sc is not None
        assert sc.formatted == "+++100/0001/00097+++"

    def test_parse_none(self):
        assert StructuredComm.parse(None) is None

    def test_parse_empty(self):
        assert StructuredComm.parse("") is None

    def test_parse_no_match(self):
        assert StructuredComm.parse("no structured comm here") is None

    def test_equality_across_formats(self):
        """All formats of the same communication compare equal."""
        plus = StructuredComm.parse("+++111/2223/33491+++")
        star = StructuredComm.parse("***111/2223/33491***")
        slash = StructuredComm.parse("111/2223/33491")
        bare = StructuredComm.parse("111222333491")
        assert plus == star == slash == bare

    def test_inequality(self):
        a = StructuredComm.parse("+++111/2223/33491+++")
        b = StructuredComm.parse("+++100/0001/00097+++")
        assert a != b

    def test_hash_consistent(self):
        """Same communication in different formats has same hash."""
        plus = StructuredComm.parse("+++111/2223/33491+++")
        bare = StructuredComm.parse("111222333491")
        assert hash(plus) == hash(bare)

    def test_usable_in_set(self):
        s = {StructuredComm.parse("+++111/2223/33491+++")}
        assert StructuredComm.parse("111222333491") in s

    def test_usable_as_dict_key(self):
        d = {StructuredComm.parse("+++111/2223/33491+++"): "found"}
        assert d[StructuredComm.parse("111222333491")] == "found"

    def test_str_returns_formatted(self):
        sc = StructuredComm.parse("111222333491")
        assert str(sc) == "+++111/2223/33491+++"

    def test_is_valid_correct_checksum(self):
        sc = StructuredComm.parse("+++123/4567/89002+++")
        assert sc.is_valid

    def test_is_valid_incorrect_checksum(self):
        sc = StructuredComm.parse("+++123/4567/89099+++")
        assert not sc.is_valid

    def test_constructor_rejects_non_digits(self):
        with pytest.raises(ValueError):
            StructuredComm("abc")

    def test_constructor_rejects_wrong_length(self):
        with pytest.raises(ValueError):
            StructuredComm("12345")

    def test_parse_structured_comm_still_works(self):
        """The legacy function delegates to StructuredComm and returns str."""
        assert parse_structured_comm("***111/2223/33491***") == "+++111/2223/33491+++"
        assert parse_structured_comm("111222333491") == "+++111/2223/33491+++"
        assert parse_structured_comm("111/2223/33491") == "+++111/2223/33491+++"

    def test_parse_does_not_match_partial_digits(self):
        """11 or 13 digits should not parse."""
        assert StructuredComm.parse("12345678901") is None
        assert StructuredComm.parse("1234567890123") is None


# --- VatNumber value object ---

#: A synthetic Belgian VAT number (VatNumber does not check the modulo 97, so
#: ``fake_vat``: wrong check digits), its enterprise number with the leading
#: zero, and its nine core digits.
VAT = fake_vat(23)
DIGITS = VAT[2:]
CORE = DIGITS[1:]


def _dotted(vat: str) -> str:
    """The form an invoice prints: BE0000000023 -> BE0000.000.023."""
    return f"{vat[:6]}.{vat[6:9]}.{vat[9:]}"


class TestVatNumber:
    """Tests for the VatNumber value object."""

    def test_parse_full_belgian(self):
        vn = VatNumber.parse(_dotted(VAT))
        assert vn is not None
        assert vn.normalized == VAT
        assert vn.digits_only == DIGITS
        assert vn.core == CORE

    def test_parse_no_dots(self):
        vn = VatNumber.parse(VAT)
        assert vn.core == CORE

    def test_parse_digits_with_leading_zero(self):
        vn = VatNumber.parse(DIGITS)
        assert vn.core == CORE

    def test_parse_digits_without_leading_zero(self):
        vn = VatNumber.parse(CORE)
        assert vn.core == CORE

    def test_parse_with_spaces(self):
        vn = VatNumber.parse(f"BE {DIGITS[:4]} {DIGITS[4:7]} {DIGITS[7:]}")
        assert vn.core == CORE

    def test_parse_with_dashes(self):
        vn = VatNumber.parse(f"BE{DIGITS[:4]}-{DIGITS[4:7]}-{DIGITS[7:]}")
        assert vn.core == CORE

    def test_equality_across_formats(self):
        """All formats of the same VAT number compare equal."""
        full = VatNumber.parse(_dotted(VAT))
        nodots = VatNumber.parse(VAT)
        with_zero = VatNumber.parse(DIGITS)
        bare = VatNumber.parse(CORE)
        assert full == nodots == with_zero == bare

    def test_inequality(self):
        a = VatNumber.parse(_dotted(VAT))
        b = VatNumber.parse(_dotted(fake_vat(51)))
        assert a != b

    def test_hash_consistent(self):
        full = VatNumber.parse(_dotted(VAT))
        bare = VatNumber.parse(CORE)
        assert hash(full) == hash(bare)

    def test_usable_in_set(self):
        s = {VatNumber.parse(_dotted(VAT))}
        assert VatNumber.parse(CORE) in s

    def test_usable_as_dict_key(self):
        d = {VatNumber.parse(_dotted(VAT)): "found"}
        assert d[VatNumber.parse(DIGITS)] == "found"

    def test_parse_none(self):
        assert VatNumber.parse(None) is None

    def test_parse_empty(self):
        assert VatNumber.parse("") is None

    def test_parse_blank(self):
        assert VatNumber.parse("   ") is None

    def test_str_returns_normalized(self):
        vn = VatNumber.parse(_dotted(VAT))
        assert str(vn) == VAT

    def test_search_forms_full_belgian(self):
        vn = VatNumber.parse(_dotted(VAT))
        forms = vn.search_forms()
        assert CORE in forms
        assert DIGITS in forms
        assert VAT in forms
        assert "BE" + CORE in forms

    def test_search_forms_bare_digits(self):
        vn = VatNumber.parse(CORE)
        forms = vn.search_forms()
        assert CORE in forms
        assert DIGITS in forms

    def test_non_belgian_vat(self):
        """French VAT numbers should not strip leading zero."""
        vn = VatNumber.parse("FR12345678901")
        assert vn.normalized == "FR12345678901"
        assert vn.digits_only == "12345678901"
        # No leading zero to strip, so core == digits
        assert vn.core == "12345678901"

    def test_lowercase_country_code(self):
        vn = VatNumber.parse(VAT.lower())
        assert vn.normalized == VAT
        assert vn.core == CORE

    def test_canonical_is_core_digits(self):
        """Canonical is just the core digits — no prefix, no leading zero."""
        assert VatNumber.parse(_dotted(VAT)).canonical == CORE
        assert VatNumber.parse(DIGITS).canonical == CORE
        assert VatNumber.parse(VAT).canonical == CORE
        assert VatNumber.parse(CORE).canonical == CORE
        other_core = fake_vat(52)[3:]
        assert VatNumber.parse("BE" + other_core).canonical == other_core

    def test_canonical_non_belgian(self):
        assert VatNumber.parse("FR12345678901").canonical == "12345678901"

    def test_canonical_all_forms_equal(self):
        """All input forms for the same VAT number produce the same canonical."""
        vat = fake_vat(26)
        core = vat[3:]
        forms = [f"{core[:3]}.{core[3:6]}.{core[6:]}", vat[2:], _dotted(vat), "BE" + core]
        canonicals = {VatNumber.parse(f).canonical for f in forms}
        assert canonicals == {core}

    def test_formatted_belgian(self):
        other = fake_vat(52)
        assert VatNumber.parse(VAT).formatted == _dotted(VAT)
        assert VatNumber.parse("BE" + other[3:]).formatted == _dotted(other)
        assert VatNumber.parse(CORE).formatted == _dotted(VAT)

    def test_formatted_non_belgian(self):
        assert VatNumber.parse("FR12345678901").formatted == "FR12345678901"

    def test_country_property(self):
        assert VatNumber.parse(VAT).country == "BE"
        assert VatNumber.parse("FR12345678901").country == "FR"
        assert VatNumber.parse(CORE).country is None


def test_structured_comm_value_semantics():
    a = StructuredComm(digits="111222333491")
    b = StructuredComm("111222333491")
    assert a == b
    assert hash(a) == hash(b)
    assert a.digits == "111222333491"
    assert repr(a) == "StructuredComm('111222333491')"
    assert str(a) == "+++111/2223/33491+++"
