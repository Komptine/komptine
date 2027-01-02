# 02 — Last year: comparatives, opening balance, asset register

**Goal:** the books start on 1 January (the day after the closing date, for a company that closes
on another one) from last year's closing position; last year's figures are available as comparatives
for this year's annual accounts; the fixed-asset register matches the balance sheet.

For **PP**, skip BNB documents and comparatives. For the first year, use the business
start date in the command below. Otherwise carry over the previous books or load the
[opening balance](#opening-balance) from the accountant's closing trial balance and
reconcile the asset register.

## First financial year

A company in its first financial year has no previous year: no filed accounts, no comparatives,
no opening balance. Record its constitution date, with what shows it (step 01 may have done so):

```bash
uv run compta <slug> biztax set-constitution-date YYYY-MM-DD --basis "<the deed, or the KBO>" \
    --username agent
```

`doctor` then shows this step as not applicable, and the rest of this page does not apply: the
first annual accounts have no N-1 column, and the books start from the bank statements and the
deed of constitution (steps 03 to 05). A first financial year longer than twelve months is one
exercise (step 01). Record in `decisions.md` where the constitution date comes from.

## An SNC/VOF or SComm/CommV that deposited nothing

A partnership that owes no deposit of its annual accounts (art. 3:9 CSA, step 00) has no
filed XBRL: nothing to import as comparatives, no draft to make from it. Its opening balance
comes from last year's **closing trial balance** (« From a trial balance » below), or from
the annual accounts the partners approved. Record that the year owes no deposit as soon as
it is established — `doctor` then stops asking for comparatives:

```bash
uv run compta <slug> bnb set-no-deposit --year <year> --ground natural-persons \
    --basis "<who the partners with unlimited liability are, from which document>" --username agent
```

`--ground small` instead when the partnership is small (art. 3:9, 1° CSA; the size test of
art. 1:24 CSA) and a company is among those partners. The partners' contributions are booked
like an SRL's, on `1109` / `1119`: their heading in the annual accounts is « Avoir social »
for a partnership (art. 3:89 §2 of the royal decree of 29 April 2019).

## Sources, from best to weakest

1. The accountant's **closing trial balance** (one balance per account) and **depreciation
   table** — exact, use them when you have them.
2. The **filed annual accounts in XBRL** (National Bank, CBSO) — exact per rubric, but a rubric
   groups several accounts, so the split between accounts is an assumption.
3. The PDF of the filed accounts — same information as the XBRL, typed by hand.

## Comparatives and identity from the filed XBRL

The company's VAT number and legal form must already be recorded (step 01). Then:

```bash
uv run compta <slug> bnb import-prior <file>.xbrl --username agent --dry-run   # checks, writes nothing
uv run compta <slug> bnb import-prior <file>.xbrl --username agent
```

It reads the current CBSO format (micro and abridged, SA/NV and SRL/BV) and records, for a filing
of year Y:

- Y's balance sheet, income statement, appropriation and notes as the comparatives of Y+1's annual
  accounts — the N-1 column Y+1 prints is the filing's;
- Y's identification (registered office, court, deed dates), directors and annex texts — Y+1
  inherits them, so only the general meeting's approval date is left to enter each year;
- Y's valuation rules as Y+1's starting point (they stay the same unless the board changes them).

It refuses a filing of another enterprise, a model that does not match the recorded legal form
(fix the legal form first), for a company with another closing date than 31 December a filing that
does not close on it, amounts in another currency than the euro, a file whose balance sheet
it could not read whole (both totals, equal), a year already filed from komptine, and sections already
recorded. `--replace` replaces them: the result is then the new filing's alone (a corrected filing).
Every fact it could not read is printed as `! not read:` — copy those lines into `decisions.md`; a
valuation-rules page filed as a document is one of them: type the rules with `bnb set-text`.
The company's name comes from its settings: the import fills it only when it is empty and notes a
difference. When the comparatives lack the appropriation and notes, the year's
export says so: import the filing again with `--replace`.

A filing in the old pre-2022 "pfs" format: the dashboard's export page imports its comparatives
(the same checks: this company, the year before the page's year); the identification is then entered
by hand (step 07). That format gives no appropriation: the next deposit cannot show its N-1 column
identical to the filing and its export says so.

## Opening balance

The opening balance is one journal entry (journal `OUV`) dated the first day of the financial
year, 1 January or the day after the closing date (`opening draft` prints it):

```bash
uv run compta <slug> opening load opening.csv --date <year>-01-01
```

`opening.csv` has the columns `account_code,debit,credit` (extra columns such as a note are
ignored). It must balance: if it does not, komptine posts the difference to `499` with a warning —
treat that as an error to fix, never as a result.

A company constituted last year whose first year was kept elsewhere: until this opening is
loaded, `doctor` reads last year as kept in komptine (the constitution is in it) as soon as the
first statement brings in a few of its December lines. Load the opening; those lines then show
as entries to remove, since the opening already counts them.

### From a trial balance

One line per account with a balance. Use the accounts of komptine's chart (create the missing ones
with `komptine accounts add`).

### From the filed accounts (rubric level)

```bash
uv run compta <slug> opening draft <file>.xbrl --output opening.csv --assumptions opening-assumptions.md
```

The draft books each rubric of the filed balance sheet on one default account, checks that it
reproduces every filed rubric and balances, and lists:

- the **assumptions to confirm** — every lump sum that could hide several accounts (copy them into
  `decisions.md`, with what the documents later confirm or correct);
- the **accounts the chart lacks**, with the `komptine accounts add …` command for each: run them
  before loading.

The bank statements tell what several lump sums hide — a VAT refund, a director's
repayments, a tax refund: import them first (step 03 needs no opening entry).

Then review the CSV: when a document tells better (a vehicle on 241 rather than 240, a VAT refund
on 411 rather than 416), change the account in the CSV and say so in `decisions.md`. Load it with
the `opening load` command above (the draft prints it, with the date).

The defaults, and what to check behind each rubric:

| Rubric | Default account | What to check / record |
|---|---|---|
| 21 intangible assets | 21x, depreciation on 21x9 | gross and depreciation from note 6.1.1 |
| 22–27 tangible assets | 22x/23x/24x/26x/27x, depreciation on the matching 2x9 | gross and accumulated depreciation from note 6.1.2; furniture (240) or vehicle (241) |
| 28 financial fixed assets | 280–288 (`288` for cash guarantees) | nature of the asset |
| 3 stocks and work in progress | 30–37 | — |
| 40 trade receivables | 400 | the open invoices behind the total |
| 41 other receivables | 411 VAT to recover / 412 tax prepayments / 416 sundry | refunds received early in the year usually tell which |
| 50/53 investments | 51–53 | — |
| 54/58 cash | the bank's GL account (`550`, …) | one line per bank account, equal to the first statement's opening balance |
| 490/1 deferred charges, accrued income | 490 / 491 | — |
| 10 capital (SA/NV) | 100 (101 for uncalled capital) | — |
| 11 contribution (SRL/BV) | 110x available / 111x unavailable, e.g. `1109` / `1119` | what the statutes say |
| 13 reserves | 130 legal / 133 available (and 131/132) | — |
| 14 result carried forward | 140 profit / 141 loss | — |
| 16 provisions, 17 long-term debts | 16x, 17x | contracts and repayment tables |
| 42 long-term debts due within the year | 423 credit institutions (420 is subordinated loans, 422 leasing, 424 other loans) | the loan contracts and repayment tables |
| 43 financial debts | 43x | — |
| 44 trade debts | 440, 444 invoices to receive | the unpaid supplier invoices |
| 45 tax and social debts | 450 tax estimate, 451 VAT due, 453 withholding taxes, 454–459 social | — |
| 46 advances received | 46 | — |
| 47/48 other debts | 471/472 dividends and directors' shares still to pay, 489 sundry (e.g. a director's current account) | the appropriation note and the first payments of the year |
| 492/3 accrued charges, deferred income | 492 / 493 | — |

### Check the opening balance

- `uv run compta <slug> report balance-sheet --date <year>-01-01` must give, rubric by rubric, the
  balance sheet that was filed (same totals, same rubrics). A difference is a mapping error.
- **Rubric 14 (result carried forward) is the filed one.** The year's annual accounts open on the
  filed 14; an opening whose 14x accounts state another amount moves the difference into the tax
  debts (450/3), and the export page warns about it above the download buttons (it compares the
  filed 14 with the 14x balance on 1 January, the opening entry included). When you load the
  accountant's closing balance instead of the draft, check its 14x total against the filing and
  correct the opening entry if it differs. A movement of last year booked in komptine (a December
  line of the first statement) is no part of that check: `doctor` lists it, in step 02, as an
  entry to remove.
- Each bank account's opening balance equals the opening balance on its first statement of the year.

## Fixed-asset register

Register every asset of the depreciation table so that this year's depreciation is computed:

```bash
uv run compta <slug> fa add --label "Van" --asset-account 241 --depreciation-account 6302 \
    --accumulated-account 2419 --acquisition-date 2024-10-01 --cost 40000 --life 5 \
    --prior-accumulated 2000 --prior-through-year 2024 --deduction-category none
```

The register's net values must add up to rubrics 21–27 of the opening balance. Without a
depreciation table, register the main assets with the parameters you can justify and mark them
provisional in `decisions.md`.

## Record in `decisions.md`

The source used (trial balance or rubrics), every account chosen for a lump-sum rubric, the asset
parameters you inferred.

Next: [`03-bank.md`](03-bank.md).
