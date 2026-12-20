"""Domain-specific exceptions for komptine."""

from __future__ import annotations


class KomptineError(Exception):
    """Base exception for all komptine errors."""


class UnbalancedEntryError(KomptineError):
    """Raised when a journal entry's debits do not equal credits."""

    def __init__(self, total_debit: str, total_credit: str) -> None:
        super().__init__(
            f"Unbalanced entry: total debit={total_debit}, total credit={total_credit}"
        )
        self.total_debit = total_debit
        self.total_credit = total_credit


class YearClosedError(KomptineError):
    """Raised when attempting to modify data in a closed fiscal year."""

    def __init__(self, year: int) -> None:
        super().__init__(f"Fiscal year {year} is closed")
        self.year = year


class DuplicateImportError(KomptineError):
    """Raised when a duplicate record is detected during import."""

    def __init__(self, identifier: str) -> None:
        super().__init__(f"Duplicate record: {identifier}")
        self.identifier = identifier


class MissingRateError(KomptineError):
    """Raised when an exchange rate is not found."""

    def __init__(self, currency: str, fiscal_year: int) -> None:
        super().__init__(
            f"No exchange rate for {currency} → EUR at {fiscal_year}-12-31. "
            f"Run: komptine fx set {currency} EUR {fiscal_year}-12-31 <rate>"
        )
        self.currency = currency
        self.fiscal_year = fiscal_year


class AccountNotFoundError(KomptineError):
    """Raised when an account code does not exist or is inactive."""

    def __init__(self, code: str) -> None:
        super().__init__(f"Account not found or inactive: {code}")
        self.code = code


class AccountInactiveError(KomptineError):
    """Raised when attempting to post to an inactive account."""

    def __init__(self, code: str) -> None:
        super().__init__(f"Account is inactive: {code}")
        self.code = code


class EntryNotFoundError(KomptineError):
    """Raised when a journal entry is not found."""

    def __init__(self, entry_id: int) -> None:
        super().__init__(f"Journal entry not found: {entry_id}")
        self.entry_id = entry_id


class ValidationError(KomptineError):
    """Raised when input validation fails."""


class StorageError(KomptineError):
    """Raised when a file storage operation fails."""


class DocParseError(KomptineError):
    """Raised when AI document parsing fails.

    When the failure is *validation* of an otherwise-successful LLM parse
    (e.g. an incompatible VAT grid or a malformed amount), ``parsed`` carries
    the raw parsed dict so callers can retain it instead of discarding a parse
    we already paid for. ``None`` for failures with no usable parse (empty
    response, invalid JSON, API error).
    """

    def __init__(self, *args: object, parsed: dict | None = None) -> None:
        super().__init__(*args)
        self.parsed = parsed
