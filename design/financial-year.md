# A financial year that does not close on 31 December

A Belgian company chooses its closing date in its statutes: 30 June and 30 September are common.
This note says what an « exercise » is in komptine, what follows it, what stays on the calendar
year, and what is refused for now.

## The rule

- `company_info.financial_year_end` holds the closing date as `MM-DD`, always the last day of a
  month. **Absent means 31 December**: a calendar company sets nothing and nothing changes for it.
- An exercise is named after the **calendar year it closes in**. For a company closing on 30 June,
  exercise 2026 runs from 2025-07-01 to 2026-06-30. Every stored `year` that names an exercise
  (snapshots, filings, tax decisions, accruals) keeps its column and its type.
- `exercise.Closing` is the only place that turns an exercise into dates and a date into its
  exercise. Never write `f"{year}-12-31"`, `date.year` or `date[:4]` for an exercise: use
  `closing.bounds(year)`, `closing.year_of(date)`, and `closing.sql_year(column)` in SQL.
- The six closed-year triggers read the setting themselves (migration 507), so that raw SQL is
  refused on the right side of the closing date too. They compare **months** only: since a closing
  date is the last day of a month, 29 February needs no special case.

## Setting it

`komptine company set --year-end 06-30 --basis "art. 10 of the statutes" --username …`

- The basis is mandatory and audited.
- The setting is **refused once data exists by exercise**: a closed year (one that was reopened
  too: its superseded snapshot stays), a filed year, an accepted integrity difference, recorded
  filing data (275 F included), a corporate tax write-off, tax advice, accruals, wage
  redistributions and the answers about the wages (« no staff », a waiver), a long first exercise,
  an asset with earlier depreciation or a whole first annuity. Those rows name an exercise by its
  number, or are valued by it, and changing the closing date would silently move them to other
  dates. It is a setting to make at setup.
- `company._HELD_PER_EXERCISE` is that list. **A new table with a `year` that names an exercise
  goes in it**; one whose `year` is a calendar year (VAT, 281.xx, the accountant's journal) does
  not. The AI review's runs are left out on purpose: a log, which nobody could delete to correct
  a closing date recorded wrongly.

## What follows the exercise

The result, the balance sheet, retained earnings, depreciation (pro rata in days of the exercise),
the corporate tax computation and its loss carryforward, year-close snapshots, the integrity check,
closed-year locks, accruals, write-downs, the audit checks, the doctor and the dashboard's periods.

- **The year end** (`design/year-end.md`): the invoices unpaid at the closing date are booked on
  that date and settled in the next exercise; the stock, the provisions and the write-downs on
  customer invoices are answered for the closing date, and the taxed reserve of an exercise starts
  on the eve of its first day. Those answers, write-downs and settlements are held by exercise, so
  they refuse a change of closing date too.

- **The hold on locked years** (`locked_years.py`): the dates a write reaches are read as
  exercises, and so are the years a caller answers for (`exempt`). VAT years stay calendar years
  there: a calendar year is never later than the exercise of its dates, and the hold watches every
  locked year from the earliest one named, so none is missed.
- **A whole first annuity** (`design/sole-proprietors.md`): one per exercise; « the year the
  activity starts » is the exercise of the start date, whole only from its first month.

- **Assessment year**: the closing year for a closing before 31 December, the year after it for a
  31 December closing (`Closing.assessment_year`).
- **Advance payments** (`biztax.va_deadlines`): the 10th day of the 4th, 7th and 10th month of the
  exercise and the 20th of its last month (art. 218 §1 → art. 157 CIR92). Closing on 30 June:
  10 October, 10 January, 10 April and 20 June, shown with their year because the exercise runs
  over two.
- **The tax forms**: the computation as a PDF, the 275 U and the 275 F cover the exercise and
  carry its assessment year. The €100,000 of the 275 F is counted over the payments of the
  taxable period (art. 307 §1/2 CIR92), so over the exercise; a payment without a rate near its
  day falls back on the closing date's. An exercise closing before 31 December 2025 files the
  275 U of EI 2025, which has codes of its own for the purchases from 1 January 2025
  (`design/biztax.md`).
- **The cars** (`design/biztax.md`): the costs, the depreciation and the disposals of the
  exercise, at the rate of the calendar year the exercise starts in — the one each step of the
  law of 25 November 2021 names. The benefit in kind (1206) is recorded for the months of the
  exercise.
- **The BizTax fill sheet and the facts for the tax advice**: the same figures as a 31 December
  company with the same books, for the assessment year of the exercise. The lost VAT of an expiry
  year is declared in the exercise that holds its 31 December. A linked company that closes on
  another date gives, for codes 1872 to 1874, its last exercise closed by this company's closing
  date; the sheet says so.
- **Positions in other currencies** (`design/positions-and-fx.md`): revalued at the rate of the
  closing date, which the company records or imports: komptine ships those of 31 December only.
  The size check that suggests a match between two currencies keeps the last rate of the calendar
  year; it feeds no booked figure.
- **The SAF-T file**: the entries, the balances and the selection dates of the exercise.
  `Period` is the month of the exercise (`Closing.month_of`: July is 1 when closing on 30 June)
  and `PeriodYear` the year it closes in.
- **VAT quarters in a snapshot**: the four quarters that end inside the exercise.
- **The annual accounts for the BNB**: figures, comparatives and notes of the exercise; every fact
  is stated at the closing date, and the taxonomy version goes by it (NBB technical guide 26.0.15,
  2.4.1 and 3.1.4). Checked with the NBB's package 26.0.15 in Arelle: a synthetic 30 June deposit
  gives the same messages as the same books closed on 31 December. A filed deposit is imported only
  when it closes on the company's date: the comparatives of other months are not the year before,
  and the opening it drafts is dated the day after the closing.

## What stays on the calendar year

VAT returns and listings, the 281.xx slips, and the time limit to deduct input VAT: the law sets
them on the calendar year whatever the statutes say.

The write-off of the input VAT lost at that limit is booked on 31 December of its expiry year, so
it lands in the exercise that holds that day: for a company closing on 30 June, the pool of 2025
is in exercise 2026. The handover (`design/doctor.md`) watches the pools of its exercise that way.

## What is refused

A part that was not converted calls `require_calendar_year(conn, what)` and raises. A refusal is
better than a figure over the wrong twelve months. **What records data tied to those twelve
months refuses too**, not only what computes them. Refused today:

- **A long first exercise** (`pnl_year_groups`). Merged, its figures already come out as those of
  a 31 December company, except its cars: each member year takes the rate of its own start, where
  the law goes by the start of the whole taxable period. A 31 December company has the same gap,
  so it is to be settled for both.
- **A transitional exercise**, shorter or longer than twelve months, when a company changes its
  closing date. An exercise is named after the year it closes in, and two can then close in the
  same year: 30 June and 31 December 2026.

## Tests

`tests/test_exercise.py`: a synthetic company closing on 30 June, on both sides of the date, in
Python, in SQL and under the raw triggers; its year end (unpaid invoices, stock, write-downs);
every dashboard page answers for it as for a 31 December company. The documents of a year end are
checked on « twins »: the same books in two companies, one closing on 30 June and one on
31 December, each date moved to the same place in its exercise. Every figure must be the same, and
the files must differ by those dates only.
