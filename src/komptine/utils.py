"""Utility functions: hashing, date parsing, decimal helpers, value objects."""

from __future__ import annotations

import atexit
import hashlib
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

# Types a browser displays without running anything of the file's own: only
# these open inline on komptine's origin; every other stored file is an attachment.
_INLINE_FILE_TYPES = frozenset(
    {"application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp"}
)


_export_dir: Path | None = None


def export_file(suffix: str) -> Path:
    """Where one export is written before it is sent: a new name, no file yet.

    The folder belongs to this process and only its user can read it (``mkdtemp``), so the
    books never sit under a guessable name in the shared temporary folder.
    :func:`export_response` deletes the file once it is sent; the folder goes with the
    process, and with it whatever a failed export left there.
    """
    global _export_dir
    if _export_dir is None or not _export_dir.is_dir():
        _export_dir = Path(tempfile.mkdtemp(prefix="komptine-export-"))
        atexit.register(shutil.rmtree, _export_dir, ignore_errors=True)
    return _export_dir / f"{uuid.uuid4().hex}{suffix}"


def export_response(path: Path, *, media_type: str, filename: str):
    """``path`` (an :func:`export_file`) as a download, deleted once it is sent."""
    from starlette.background import BackgroundTask
    from starlette.responses import FileResponse

    return FileResponse(
        path,
        media_type=media_type,
        filename=filename,
        background=BackgroundTask(path.unlink, missing_ok=True),
    )


def stored_file_headers(filename: str, content_type: str | None) -> dict[str, str]:
    """Response headers for a stored file (a pièce).

    Stored files are written by third parties (suppliers, banks) and served on
    komptine's own origin.  Only passive types (PDF, raster images) open inline;
    anything else -- HTML, SVG, XML, office files -- downloads as an attachment
    under a sandbox policy, so it can never run as a komptine page.  The name goes
    out twice, an ASCII fallback and RFC 5987 UTF-8, so a name such as
    « d’acompte » does not break the response; and the file is not kept in
    the browser's cache.
    """
    from urllib.parse import quote

    base_type = (content_type or "").split(";")[0].strip().lower()
    disposition = "inline" if base_type in _INLINE_FILE_TYPES else "attachment"
    ascii_name = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in filename)
    headers = {
        "Content-Disposition": (
            f'{disposition}; filename="{ascii_name or "file"}"; '
            f"filename*=UTF-8''{quote(filename, safe='')}"
        ),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if disposition == "attachment":
        headers["Content-Security-Policy"] = "sandbox"
    return headers


def decimal_or_zero(value: object) -> Decimal:
    """``value`` as a Decimal; None and "" are zero.

    Anything else that is not a finite number raises ValidationError instead of
    reading as zero: malformed text, and NaN, Infinity or sNaN, which Decimal
    reads but no amount is (as :func:`parse_decimal`).
    """
    from komptine.exceptions import ValidationError

    if value is None or value == "":
        return Decimal(0)
    try:
        number = Decimal(str(value))
    except InvalidOperation as e:
        raise ValidationError(f"Invalid decimal value: {value!r}") from e
    if not number.is_finite():
        raise ValidationError(f"Invalid decimal value: {value!r} is not a number")
    return number


def parse_decimal(value: str | None) -> Decimal:
    """Parse a string into Decimal. Raises ValidationError on failure.

    ``NaN``, ``Infinity`` and ``sNaN`` are refused: Decimal reads them, but no
    amount is one, and a NaN compares unequal to everything.
    """
    from komptine.exceptions import ValidationError

    if value is None or (isinstance(value, str) and value.strip() == ""):
        return Decimal("0")
    try:
        parsed = Decimal(str(value).strip().replace(",", "."))
    except InvalidOperation as e:
        msg = f"Invalid decimal value: {value!r}"
        raise ValidationError(msg) from e
    if not parsed.is_finite():
        msg = f"Invalid decimal value: {value!r} is not a number"
        raise ValidationError(msg)
    return parsed


def parse_date(value: str, fmt: str = "dd/mm/yyyy") -> str:
    """Parse a date string and return ISO 8601 (YYYY-MM-DD).

    Supports:
        - dd/mm/yyyy (the documents CSV's format)
        - yyyy-mm-dd (already ISO)
    """
    from komptine.exceptions import ValidationError

    value = value.strip()
    if not value:
        msg = "Empty date string"
        raise ValidationError(msg)

    # Already ISO format
    if re.match(r"^\d{4}-\d{2}-\d{2}$", value):
        try:
            datetime.strptime(value, "%Y-%m-%d")
        except ValueError as exc:
            msg = f"Invalid date: {value!r} ({exc})"
            raise ValidationError(msg) from exc
        return value

    # DD/MM/YYYY
    if fmt == "dd/mm/yyyy":
        try:
            dt = datetime.strptime(value, "%d/%m/%Y")
            return dt.strftime("%Y-%m-%d")
        except ValueError as e:
            msg = f"Invalid date: {value!r} (expected DD/MM/YYYY)"
            raise ValidationError(msg) from e

    msg = f"Unsupported date format: {fmt}"
    raise ValidationError(msg)


def compute_md5(data: str | bytes) -> str:
    """Compute MD5 hex digest of the given data."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.md5(data).hexdigest()


def compute_composite_hash(supplier: str, doc_number: str, doc_date: str) -> str:
    """Compute the composite hash for document duplicate detection.

    composite_hash = md5(supplier_or_customer + '|' + document_number + '|' + document_date)
    """
    raw = f"{supplier}|{doc_number}|{doc_date}"
    return compute_md5(raw)


# ---------------------------------------------------------------------------
# Counterparty account identifiers
# ---------------------------------------------------------------------------

# Country code + 2 check digits + 10-30 alphanumerics. The 14-char minimum
# means a BIC (8 or 11 chars) can never satisfy this shape.
_IBAN_SHAPE_RE = re.compile(r"[A-Z]{2}\d{2}[A-Z0-9]{10,30}")
_BARE_ACCOUNT_RE = re.compile(r"\d{6,20}")


def looks_like_iban(value: str) -> bool:
    """Whether a separator-free uppercase value has the shape of an IBAN."""
    return bool(_IBAN_SHAPE_RE.fullmatch(value))


def looks_like_account_number(value: str) -> bool:
    """Whether a separator-free uppercase value is a plausible account identifier.

    Accepts IBANs and bare digits-only account numbers (non-IBAN countries:
    US, Australia, ...). Rejects names, attachment filenames, and free text
    that bank exports sometimes carry in their counterparty-account column.
    """
    return bool(_IBAN_SHAPE_RE.fullmatch(value) or _BARE_ACCOUNT_RE.fullmatch(value))


# ---------------------------------------------------------------------------
# StructuredComm — Belgian structured communication value object
# ---------------------------------------------------------------------------

_SC_DELIMITED = re.compile(r"[+*]{3}(\d{3})/(\d{4})/(\d{5})[+*]{3}")
_SC_SLASHED = re.compile(r"(?<!\d)(\d{3})/(\d{4})/(\d{5})(?!\d)")


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class StructuredComm:
    """Belgian structured communication — format-independent matching.

    All of these are the same communication and compare equal:
        +++111/2223/33491+++
        ***111/2223/33491***
        111/2223/33491
        111222333491
    """

    digits: str

    def __post_init__(self) -> None:
        """Require exactly 12 digits; use parse() for arbitrary input."""
        if len(self.digits) != 12 or not self.digits.isdigit():
            raise ValueError(f"StructuredComm requires exactly 12 digits, got {self.digits!r}")

    @classmethod
    def parse(cls, text: str | None) -> StructuredComm | None:
        """Parse a structured communication from any format. Returns None if not found."""
        if not text:
            return None
        m = _SC_DELIMITED.search(text)
        if m:
            return cls(m.group(1) + m.group(2) + m.group(3))
        m = _SC_SLASHED.search(text)
        if m:
            return cls(m.group(1) + m.group(2) + m.group(3))
        digits = re.sub(r"\D", "", text)
        if len(digits) == 12:
            return cls(digits)
        return None

    @property
    def formatted(self) -> str:
        """Canonical display/storage form: +++NNN/NNNN/NNNNN+++"""
        d = self.digits
        return f"+++{d[:3]}/{d[3:7]}/{d[7:12]}+++"

    @property
    def is_valid(self) -> bool:
        """Check modulo-97 checksum."""
        number = int(self.digits[:10])
        check = int(self.digits[10:])
        expected = number % 97
        if expected == 0:
            expected = 97
        return check == expected

    def __eq__(self, other: object) -> bool:
        if isinstance(other, StructuredComm):
            return self.digits == other.digits
        return NotImplemented

    def __ne__(self, other: object) -> bool:
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __hash__(self) -> int:
        return hash(self.digits)

    def __str__(self) -> str:
        return self.formatted

    def __repr__(self) -> str:
        return f"StructuredComm({self.digits!r})"


def parse_structured_comm(text: str | None) -> str | None:
    """Extract a Belgian structured communication from text.

    Returns the normalized form +++NNN/NNNN/NNNNN+++ or None if not found.
    """
    sc = StructuredComm.parse(text)
    return sc.formatted if sc else None


# ---------------------------------------------------------------------------
# VatNumber — EU VAT number value object
# ---------------------------------------------------------------------------


class VatNumber:
    """EU VAT number — format-independent matching.

    All of these are the same number and compare equal:
        BE0123.456.789
        BE0123456789
        0123456789
        123456789
    """

    __slots__ = ("_raw", "_normalized")

    def __init__(self, raw: str) -> None:
        self._raw = raw
        self._normalized = re.sub(r"[^A-Z0-9]", "", raw.upper())

    @classmethod
    def parse(cls, text: str | None) -> VatNumber | None:
        """Parse a VAT number. Returns None for empty/blank input."""
        if not text or not text.strip():
            return None
        return cls(text.strip())

    @property
    def normalized(self) -> str:
        """Uppercase, no separators: BE0123456789"""
        return self._normalized

    @property
    def digits_only(self) -> str:
        """Digits without country prefix: 0123456789"""
        n = self._normalized
        if len(n) >= 2 and n[:2].isalpha():
            return n[2:]
        return n

    @property
    def core(self) -> str:
        """Core comparison key — strips country prefix and Belgian leading zero: 123456789"""
        d = self.digits_only
        if d.startswith("0") and len(d) == 10:
            return d[1:]
        return d

    @property
    def country(self) -> str | None:
        """Two-letter country prefix, or None if absent."""
        if len(self._normalized) >= 2 and self._normalized[:2].isalpha():
            return self._normalized[:2]
        return None

    @property
    def canonical(self) -> str:
        """Canonical storage form: just the core digits, no country prefix.

        Belgian leading zero is stripped: BE0987.654.321 → 987654321.
        Country is tracked separately via ``country`` (and stored on
        ``entity_vat_numbers.country_code``).
        """
        return self.core

    @property
    def formatted(self) -> str:
        """Human-readable display form: BE0987.654.321 for Belgian numbers."""
        country = self.country
        d = self.digits_only
        if country is None and len(d) in (9, 10):
            country = "BE"
        if country == "BE":
            if len(d) == 9:
                d = "0" + d
            if len(d) == 10:
                return f"{country}{d[:4]}.{d[4:7]}.{d[7:]}"
        if country:
            return country + d
        return d

    def search_forms(self) -> tuple[str, ...]:
        """All normalized forms for SQL matching against stored values.

        The stored value is cleaned with REPLACE (dots, spaces, dashes stripped)
        then compared against these forms.
        """
        forms: set[str] = set()
        c = self.core
        forms.add(c)

        if len(c) == 9:
            forms.add("0" + c)

        if len(self._normalized) >= 2 and self._normalized[:2].isalpha():
            country = self._normalized[:2]
            forms.add(country + c)
            if len(c) == 9:
                forms.add(country + "0" + c)

        forms.add(self._normalized)
        forms.add(self.digits_only)
        forms.add(self.canonical)
        return tuple(sorted(forms))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, VatNumber):
            return self.core == other.core
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.core)

    def __str__(self) -> str:
        return self._normalized

    def __repr__(self) -> str:
        return f"VatNumber({self._raw!r})"


def normalize_vat_number(raw: str | None) -> str | None:
    """Normalize a VAT number to canonical storage form, or None if blank."""
    vn = VatNumber.parse(raw)
    if vn is None:
        return None
    return vn.canonical


def utf8_output() -> None:
    """Write the program's output and errors in UTF-8, whatever the platform's code page.

    Help pages and messages hold « ↔ » and « → », which a Windows pipe's code page (cp1252)
    lacks: printing one raised UnicodeEncodeError, and the command stopped half-way. The
    entry points (``komptine``, ``compta``) call this first. A stream already in UTF-8, or
    that is not a text stream (none under pythonw), is left as it is; each keeps its own
    way with errors.
    """
    import codecs
    import sys

    for stream in (sys.stdout, sys.stderr):
        if not hasattr(stream, "reconfigure"):
            continue
        if codecs.lookup(stream.encoding).name != "utf-8":
            stream.reconfigure(encoding="utf-8", errors=stream.errors)
