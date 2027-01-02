"""The company's financial year: the closing date, and the dates of each exercise.

An exercise is named after the calendar year it CLOSES in: for a company closing on
30 June, exercise 2026 runs from 1 July 2025 to 30 June 2026. For a company closing on
31 December, the default, exercise and calendar year are the same thing.

This module is the one place that turns an exercise into dates and a date into an exercise
(``f"{year}-12-31"`` and ``int(date[:4])`` are right for a calendar year only). The closed-year
triggers of ``schema.sql`` say the same in SQL. What komptine does not compute for another
closing date yet calls :func:`require_calendar_year` and refuses: a refusal can be worked
around, a figure over the wrong twelve months cannot.

VAT periods, the 281.xx slips and the deduction time bar follow the CALENDAR year whatever
the closing date: they never go through here.

See ``design/financial-year.md``.
"""

from __future__ import annotations

import calendar
import datetime
import re
from dataclasses import dataclass

from komptine.db import Connection
from komptine.exceptions import ValidationError

#: ``company_info`` key: the closing date as ``MM-DD``. Absent = 31 December.
FINANCIAL_YEAR_END_KEY = "financial_year_end"

_MONTH_DAY = re.compile(r"(\d{2})-(\d{2})")

#: In English whatever the process locale (``calendar.month_name`` follows it).
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


@dataclass(frozen=True)
class Closing:
    """The month a company's financial year closes in, always on its last day."""

    month: int = 12

    def __post_init__(self) -> None:
        if not 1 <= self.month <= 12:
            raise ValueError(f"not a month: {self.month}")

    @property
    def is_calendar(self) -> bool:
        return self.month == 12

    @property
    def month_day(self) -> str:
        """``MM-DD``, as recorded: 28 February stands for the last day of February."""
        return f"{self.month:02d}-{calendar.monthrange(2001, self.month)[1]:02d}"

    def end(self, year: int) -> str:
        """The last day of the exercise closing in ``year`` (ISO)."""
        return f"{year}-{self.month:02d}-{calendar.monthrange(year, self.month)[1]:02d}"

    def start(self, year: int) -> str:
        """The first day of the exercise closing in ``year`` (ISO)."""
        if self.is_calendar:
            return f"{year}-01-01"
        return f"{year - 1}-{self.month + 1:02d}-01"

    def sql_start(self, column: str) -> str:
        """``start(year_of(column))`` as a SQL expression: the first day of its exercise."""
        if self.is_calendar:
            return f"(SUBSTR({column}, 1, 4) || '-01-01')"
        day = f"printf('%04d-%02d-01', {self.sql_year(column)} - 1, {self.month % 12 + 1})"
        return f"(CASE WHEN {column} IS NULL THEN NULL ELSE {day} END)"

    def end_label(self, year: int) -> str:
        """The last day of the exercise closing in ``year``, in words: ``30 June 2026``."""
        day = datetime.date.fromisoformat(self.end(year))
        return f"{day.day} {_MONTHS[day.month - 1]} {day.year}"

    def bounds(self, year: int) -> tuple[str, str]:
        return self.start(year), self.end(year)

    def year_of(self, date: str) -> int:
        """The exercise an ISO date falls in, by the year it closes in."""
        return int(date[:4]) + (int(date[5:7]) > self.month if not self.is_calendar else 0)

    def sql_year(self, column: str) -> str:
        """:meth:`year_of` as a SQL expression over an ISO date ``column``."""
        year = f"CAST(SUBSTR({column}, 1, 4) AS INTEGER)"
        if self.is_calendar:
            return year
        return f"({year} + (SUBSTR({column}, 6, 2) > '{self.month:02d}'))"

    def days(self, year: int) -> int:
        start, end = (datetime.date.fromisoformat(d) for d in self.bounds(year))
        return (end - start).days + 1

    def exercises_within(self, from_date: str, to_date: str) -> range:
        """The exercises that lie WHOLLY inside ``[from_date, to_date]``."""
        first = self.year_of(from_date)
        if self.start(first) < from_date:
            first += 1
        last = self.year_of(to_date)
        if self.end(last) > to_date:
            last -= 1
        return range(first, last + 1)

    def exercises_touched(self, from_date: str, to_date: str) -> range:
        """Every exercise with at least one day inside ``[from_date, to_date]``."""
        return range(self.year_of(from_date), self.year_of(to_date) + 1)

    def quarters_ending_in(self, year: int) -> list[tuple[int, int]]:
        """The calendar quarters ``(year, quarter)`` whose last day falls in the exercise."""
        return [
            (y, q)
            for y in (year - 1, year)
            for q in range(1, 5)
            if self.year_of(f"{y}-{q * 3:02d}-28") == year
        ]

    def assessment_year(self, year: int) -> int:
        """The assessment year (exercice d'imposition, aanslagjaar) of an exercise.

        The year after the closing one for an exercise closing on 31 December; the closing
        year itself for any other date (art. 200 AR/CIR92).
        """
        return year + 1 if self.is_calendar else year


#: 31 December: the closing date of a company that recorded none.
CALENDAR = Closing()


def parse_closing(value: str) -> Closing:
    """``MM-DD`` read as a closing date: the last day of a month, or ValidationError."""
    text = value.strip()
    match = _MONTH_DAY.fullmatch(text)
    month = int(match.group(1)) if match else 0
    if not match or not 1 <= month <= 12:
        raise ValidationError(f"financial_year_end {value!r}: a month and a day, as 06-30")
    last_days = {28, 29} if month == 2 else {calendar.monthrange(2001, month)[1]}
    if int(match.group(2)) not in last_days:
        raise ValidationError(
            f"financial_year_end {value!r}: the last day of a month, "
            f"as {Closing(month).month_day}; another day is not supported"
        )
    return Closing(month)


def load_closing(conn: Connection) -> Closing:
    """The company's closing date; 31 December when none is recorded."""
    row = conn.execute(
        "SELECT value FROM company_info WHERE key = ?", (FINANCIAL_YEAR_END_KEY,)
    ).fetchone()
    return parse_closing(row["value"]) if row is not None else CALENDAR


def exercise_of(conn: Connection, date: str) -> int:
    """The exercise an ISO date falls in, for this company."""
    return load_closing(conn).year_of(date)


def require_calendar_year(conn: Connection, what: str) -> None:
    """Refuse ``what`` for a company that does not close on 31 December.

    For the computations that still read an exercise as a calendar year.
    """
    closing = load_closing(conn)
    if not closing.is_calendar:
        raise ValidationError(
            f"{what}: not supported yet for a financial year closing on {closing.month_day}"
            " (only 31 December)"
        )


def exercise_start(conn: Connection, year: int) -> str:
    """The first day of the exercise closing in ``year``, for this company."""
    return load_closing(conn).start(int(year))


def closing_label(conn: Connection, year: int) -> str:
    """The closing date of the exercise ``year`` in words, for a message: ``30 June 2026``."""
    return load_closing(conn).end_label(int(year))


def exercise_end(conn: Connection, year: int) -> str:
    """The last day of the exercise closing in ``year``, for this company."""
    return load_closing(conn).end(int(year))
