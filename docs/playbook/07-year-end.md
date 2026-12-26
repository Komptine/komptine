# 07 — Year end: closing entries, annual accounts, tax

**Goal:** the year's figures complete (including what is not yet paid), the annual accounts ready
to export, the corporate tax computed, the slips prepared. Nothing is filed: the human or their
accountant files.

## Complete the year

- **Invoices unpaid at 31 December** (komptine counts an invoice once it is linked to a payment or an
  entry): book a journal entry `400 ↔ 70x` for each unpaid sales invoice and `6x ↔ 440` for each
  unpaid purchase invoice, for the gross amount, and link the invoice with
  `POST /journal/entries/{id}/link-document` (its `vat_date` sets the VAT period). Next year's
  payment is then booked against `400` / `440`.
- **Costs of the year paid next year** — social contributions for the last quarter, withholding
  tax, utilities, the accountant's fee: accrue them (`POST /journal/entries`, `45x`/`444`).
- **Prepaid or accrued items** spanning two years: `POST /accruals` (deferral accounts 490–493).
- **Stock at 31 December** (goods, materials, work in progress), where the intake says there is
  some. komptine has no stock module, and nothing in the payments shows a stock: the human gives
  the count, valued at acquisition cost, or at the market value at the closing date where that
  is lower (art. 3:47 of the royal decree of 29 April 2019 implementing the CSA; the yearly
  inventory of art. 3:1 CSA). Book the change since last year's closing stock (class 3 of the
  opening balance): materials and goods against `609` (stock up: debit `340`, credit `609`;
  stock down: the reverse), work in progress, finished goods and orders in progress against
  `71`. Add an account the chart lacks first (`komptine accounts add`). Without a count, never
  estimate one: the accounts are not complete, so tell the human and list it in the handover.
- **Provisions**, where the intake names a dispute, a guarantee given or a large repair to come.
  A provision covers a loss or a cost clearly identified, probable or certain at the closing
  date, whose amount is not yet known (art. 3:28 and 3:32 of the same decree). Book it only from
  a paper that supports the amount, `63x ↔ 16x` by its kind: `635`/`160` pensions, `636`/`162`
  major repairs, `637`/`163` environmental obligations, `638`/`164` other risks and charges
  (add the `63x` account first). The ISoc fill sheet then holds a blocker on class 16: a
  provision is exempt from tax only under art. 48 and 194 CIR92 and art. 22 to 27 AR/CIR92, with
  the statement to attach to the return (form 204.3); otherwise it is taxed. The human or their
  accountant decides that: report the blocker, and record their answer, never your own.
- **A customer unlikely to pay.** A receivable is written down when its payment at maturity is
  uncertain or compromised, in whole or in part (art. 3:46 of the same decree). Move it to `407`
  and book `6340 ↔ 409` for the part the human judges lost, with the reason and the paper behind
  it. The fill sheet holds a blocker here too: the write-down is exempt only receivable by
  receivable, on circumstances of the year particular to that customer (art. 48 CIR92, art. 22
  AR/CIR92). The human's decision as well.
- **Depreciation** is computed from the asset register; check it with
  `uv run compta <slug> fa list` and `fa show <asset_id>`.
- **Payroll:** `uv run compta <slug> wage status`. When it shows class 62 activity that is not
  gross payroll awaiting a split, record why with
  `uv run compta <slug> wage no-payroll --year <year> --reason "<why>"`. With no class 62 activity
  (a director paid on `6185` only, say) there is nothing to record: the command refuses.

## Corporate income tax (ISoc)

komptine computes the tax provision itself from the books. Record the decisions it cannot derive —
each with its legal basis — through the dedicated writers (never raw SQL). One that lowers the
tax (the reduced rate, small-company status, the surcharge exemption, opening losses, gifts) is
provisional until the human's yes: mark it in `decisions.md` and list it in the handover
(`AGENTS.md`, rule 3; step 09).

| Decision | How |
|---|---|
| Reduced rate (art. 215 CIR92) | `uv run compta <slug> biztax set-sme-rate --year <year> --applies --basis "<the conditions, on what facts>" --username agent` (`--not-applies` when it does not) |
| Small company (art. 1:24 CSA) — not the reduced rate | `uv run compta <slug> biztax set-small-company --year <year> --applies --basis "<which criteria, on what figures>" --username agent` (`--not-applies` when it is not), or `PUT /biztax/filing-data/small_company` |
| Advance payments made (Cadre X) | `PUT /biztax/filing-data/X?year=<year>` with `{"va1": "…", "va2": "…", "va3": "…", "va4": "…"}` (see `design/biztax.md`) |
| The art. 218 surcharge rate of the year, as published | `uv run compta <slug> biztax set-va-majoration --year <year> --rate-pct <rate> --basis "<the published rate>" --username agent`; in a small company's first three periods add `--exempt --exempt-basis "<the art. 1:24 CSA figures>"` |
| Car benefit in kind (code 1206) | `uv run compta <slug> biztax set-car-benefit --year <year> --atn <amount> --employer-pays-fuel --basis "<the pay slips>" --username agent` (`--employee-pays-fuel` when the employee bears the fuel) |
| Linked company (code 1871) | `uv run compta <slug> biztax set-linked --year <year> --with <enterprise number> --basis "<the link, art. 1:20 CSA>" --username agent` (`--not-linked` instead of `--with` when there is none) |
| Constitution date | `uv run compta <slug> biztax set-constitution-date YYYY-MM-DD --basis "<the deed, or the KBO>" --username agent` |
| Certified gifts (art. 199–200 CIR92) | `uv run compta <slug> biztax set-liberalites --year <year> --amount <total> --basis "<the attests 281.71>" --username agent` |
| Fiscal losses carried into the first exercise komptine keeps | `uv run compta <slug> biztax set-opening-losses --year <year> --amount <code 1730> --basis "<the last return filed elsewhere>" --username agent` |
| Prior-loss deduction barred (art. 206/3 §1 CIR92) | `uv run compta <slug> biztax set-loss-deduction --year <year> --blocked --basis "<the accroissement applied>" --reference <assessment> --username agent` |
| Enrolled assessment (avertissement-extrait de rôle) | `uv run compta <slug> biztax set-enrolled-tax --year <year> --amount <amount> --reference <reference> --dispatch-date YYYY-MM-DD --username agent` |
| Provision of an exercise already deposited | `uv run compta <slug> biztax set-filed-provision --year <year> --amount <amount> --basis "<the deposit's reference>" --username agent` |
| An acquisition without a 275U category | `uv run compta <slug> fa set-category <asset_id> <category> --reason "<invoice evidence>" --username agent`. Choose `standard`, `digital`, `energy`, `patent` or `none` (excluded). |
| An asset's art. 75, 3° verdict (use ceded to another) | `uv run compta <slug> fa set-art75 <asset_id> <verdict> --basis "<the pieces>" --username agent` |

Each `set-…` except `set-filed-provision` has its `clear-…`, which takes `--year` (an asset for
`fa clear-art75`), a `--reason` and a `--username`: all of them are audited.

Then:

```bash
uv run compta <slug> export biztax-fill-sheet --year <year>   # the figures to type into BizTax
uv run compta <slug> export biztax-pdf --year <year> --output isoc-<year>.pdf
```

The fill sheet lists what it could not map (`blockers`); each blocker is either resolved or
reported to the human.

## Annual accounts (National Bank)

```bash
uv run compta <slug> bnb status --year <year>     # what is missing for the filing
uv run compta <slug> bnb prepare --year <year> --schema <micro|abridged> --username agent
uv run compta <slug> bnb set-debt-maturity --year <year> ...   # debt maturity review (see --help)
uv run compta <slug> bnb set-turnover-disclosure --year <year> --no-disclose
```

- Choose the schema: micro or abridged, according to the size criteria (art. 1:24 and 1:25 CSA).
- The identification (registered office, court, deed dates), the directors and last year's
  comparatives come from last year's filing (step 02) and carry forward. The general meeting's
  approval date is annual and never carried; it is recorded once the meeting has approved the
  accounts — never a date still to come, which komptine refuses:

  ```bash
  uv run compta <slug> bnb identity show --year <year>      # inherited fields, what is missing
  uv run compta <slug> bnb identity set --year <year> --approval-date YYYY-MM-DD --username agent
  uv run compta <slug> bnb directors list --year <year>
  uv run compta <slug> bnb directors add --year <year> --first-name … --last-name … \
      --function zaakvoerder --street … --street-number … --postal-code … --city … --country BE \
      --username agent
  uv run compta <slug> bnb set-text --year <year> --section valuation --file rules.md --username agent
  ```

  Without an imported filing, set every identification field the same way (`--help` lists them).
  The valuation rules are a mandatory page of the annex.
- The iXBRL (`/dashboard/export/annual-accounts.html?year=<year>`) shows the accounts for the
  general meeting; it needs no approval date. The XBRL for the deposit
  (`/dashboard/export/annual-accounts.xbrl?year=<year>`) refuses an incomplete identity, the
  meeting's date included: it is downloaded after the meeting.
- The general meeting's decisions (approval date, appropriation of the result, dividends) are the
  human's: ask for them in the handover message if they are not yet known.

### An SNC/VOF or SComm/CommV that owes no deposit

**Indicative: no real partnership's year has been run through this path yet.** A small SNC/VOF
or SComm/CommV, and one whose partners with unlimited liability are all individuals, deposits
nothing with the National Bank (art. 3:9 CSA). It still draws up its annual accounts, and its
partners approve them within six months of the closing date (art. 3:1 CSA). Record the
decision, with the limb that applies and what shows it:

```bash
uv run compta <slug> bnb set-no-deposit --year <year> --ground natural-persons \
    --basis "<who the partners with unlimited liability are, from which document>" --username agent
```

- `--ground small` when the partnership is small (art. 3:9, 1°): the year's small-company
  decision above must then say the same. `--ground natural-persons` for limb 2°.
- It lowers no tax, but it decides that nothing is deposited: mark it provisional in
  `decisions.md` until the human's yes, like the decisions above.
- None of the commands of this section is needed then, except `bnb set-debt-maturity`: `doctor`
  no longer asks for the identification, the directors or last year's comparatives.
- komptine shows the balance sheet and the income statement (the dashboard,
  `export workbook`); it writes no annex and no document in the legal layout. The accounts the
  partners sign are drawn up from those figures by the human or their accountant.
- Once the partners have approved them, record the date
  (`bnb identity set --year <year> --approval-date YYYY-MM-DD --username agent`). After the
  year is closed, the human records the approval on the Year End page (stage 1, « Record the
  approval »): it locks the year as a deposit does, and the ISoc return follows as stage 2.
- A partnership that deposits anyway, or must (step 00), follows the section above instead:
  `bnb clear-no-deposit --year <year> --reason "…" --username agent` withdraws the decision.

## Slips and other exports

```bash
uv run compta <slug> export fiches --year <year> --reconcile-only   # 281.50 fees (Belcotax)
uv run compta <slug> export form-275u --year <year> --output 275u-<year>.pdf   # investment deduction
uv run compta <slug> export saft --year <year> --output saft-<year>.xml
uv run compta <slug> export workbook --year <year> --output books-<year>.xlsx
```

- **Which accounts are fees:** the 281.50 computation reads the `603x`, `615x` and `618x`
  accounts as fees, without `6185`: the director's remuneration goes on a 281.20. A chart that
  books a director elsewhere under those accounts says so
  (`uv run compta <slug> company set --fiche-non-fee-accounts <code> --username agent`), and one
  that books fees on other accounts names them with `--fiche-fee-accounts` the same way.
- **Which payments are exempt:** the ones linked to an invoice of a payee established in the
  EEA (art. 57 al. 3 CIR92), payment by payment. An invoice on file that is matched to no
  payment exempts nothing, and the reconciliation says so: finish step 05 before reading it.
  A payee outside the EEA gets a slip, invoice or not.
- **Which amount:** excluding VAT. The VAT of the invoice a payment settles is taken out; a
  payment without an invoice stands whole. No slip under €250 a year for one payee.
- The 281.20 (directors) and 281.10 (employees) slips come from the social secretariat; check that
  their totals match the books.

## Checks

- `uv run compta <slug> audit` without errors: doctor holds the next step on any of them.
- The balance sheet foots; the bank accounts equal the statements at 31 December.
- Where the intake named stock, a dispute, a guarantee or a customer unlikely to pay: its entry
  is booked, or the handover says why it is not.
- The ISoc fill sheet has no unresolved blocker.
- The year-end entries changed the books the review (step 06) was marked on: look at what they
  added and mark 06 again (`doctor` shows it as to do). The tax decisions alone leave it done.

Do not close the year (`/fiscal-periods/close-year`): closing freezes it, and that is the human's
decision once the figures are approved.

Next: [`08-tax-advice.md`](08-tax-advice.md).
