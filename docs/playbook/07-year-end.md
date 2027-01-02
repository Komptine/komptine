# 07 — Year end: closing entries, annual accounts, tax

**Goal:** the year's figures complete (including what is not yet paid), the annual accounts ready
to export, the corporate tax computed, the slips prepared. Nothing is filed: the human or their
accountant files.

**Sole proprietor (PP).** Complete the accounting entries, reconcile the bank and owner
account, check coverage, VAT and audit, and prepare the Excel and SAF-T exports.
Record provisions with kind, label and amount only. Omit `tax`, `tax_basis`,
`--opening-taxed` and `--opening-basis`. For write-downs omit `--tax` and `--tax-basis`.
Skip corporate income tax, BNB, 275U, 275F and the CSA alarm bell. There is no derived
670/450 provision. Continue to [handover](09-handover.md) without step 08.
Personal income tax, social contributions and personal pension deductions are outside
the calculation.

## Complete the year

- **Invoices unpaid at 31 December** (komptine counts an invoice once it is linked to a payment or an
  entry):

  ```bash
  uv run compta <slug> year-end unpaid --year <year>          # the list, and what each would get
  uv run compta <slug> year-end book-unpaid --year <year> --username agent
  ```

  Each invoice is booked on 31 December for what is unpaid, gross: `400 ↔ 70x` for a customer's,
  `6x ↔ 440` for a supplier's, on the account of the counterparty's rule, linked to the invoice
  (its VAT is read from it, at the invoice's date). An invoice paid since, whose payment is
  already matched, is brought back into the year: the match becomes the settlement of that entry.
  What the command leaves, it lists with the reason:
  - no rule for the counterparty: give the account, `--account <document_id>=<account>`;
  - a movement of the year has the same amount and counterparty and is matched to nothing: match
    it (`match manual <tx_id> <document_id> --username agent`) if it pays the invoice, or state
    the invoice is unpaid with `--document <document_id>`;
  - an invoice not in euro, or for a fixed asset: book it by hand (`POST /journal/entries`, then
    `POST /journal/entries/{id}/link-document`, whose `vat_date` sets the VAT period).

  Next year's payment settles the invoice on `400` / `440`, never on the result a second time:
  `journal auto-book-bank-to-account` does it when the movement names the invoice (structured
  communication, invoice number) or is the only one of that amount and names no other invoice,
  and lists the others for `year-end settle <tx_id> <document_id> --username agent`.
  `year-end open-items` shows what is still open, with its age. An invoice booked unpaid is
  neither voided nor marked as no invoice while that entry holds it: the refusal lists what to
  undo first (its write-down, its settlements, then the entry). What `settle` and `book-unpaid`
  refuse, with the way out in the message:
  - a movement dated on or before the day the invoice was booked unpaid: it did not pay an
    invoice unpaid that day. If it did, delete the closing entry and match the movement;
  - a movement larger than what is open (one payment for an invoice booked unpaid and another
    document): book the other invoice on `400` / `440` too (`POST /journal/entries`, then
    `POST /journal/entries/{id}/link-document`) and settle both, or split the movement's entry
    by hand (`PUT /journal/entries/{id}`): `settle` then keeps it;
  - a later payment whose implied VAT another movement reads: keep the match, and move the cost
    or income to the year with an accrual (`POST /accruals`).

  The entry of a year-end answer, and a closing entry that a settlement or a write-down rests
  on, are never deleted or rewritten by hand: withdraw or record the answer again, and its
  entry follows. The 281.50 slips count the payment of a fee invoice booked unpaid in the year
  it is paid; one closed without a bank movement (`settle-without-payment`) is named in the
  computation's warnings: add it by hand when it was a set-off or a payment in cash.
- **Costs of the year paid next year** — social contributions for the last quarter, withholding
  tax, utilities, the accountant's fee: accrue them (`POST /journal/entries`, `45x`/`444`).
- **Prepaid or accrued items** spanning two years: `POST /accruals` (deferral accounts 490–493).
- **Stock at 31 December** (goods, materials, work in progress). Nothing in the payments shows
  a stock: the human gives the count, valued at acquisition cost, or at the market value at the
  closing date where that is lower (art. 3:47 of the royal decree of 29 April 2019 implementing
  the CSA; the yearly inventory of art. 3:1 CSA). `doctor` asks for it once the books show
  purchases of goods (class 60) or a stock (class 3). Record the answer, and komptine books it:

  ```bash
  uv run compta <slug> year-end set-stock --year <year> --goods <value> \
      --basis "<the inventory: who counted, when, valued how>" --username agent
  uv run compta <slug> year-end set-stock --year <year> --none --basis "<why>" --username agent
  ```

  One value per kind held (`--raw-materials`, `--supplies`, `--work-in-progress`,
  `--finished-goods`, `--goods`); a kind already in the books needs its value, 0 included. The
  entry brings each stock account to its count: materials and goods against `609`, work in
  progress and finished goods against `71`. Orders in progress (`37`) and a write-down of the
  stock (`6310`) stay entries by hand. Without a count, never estimate one: the accounts are not
  complete, so tell the human and list it in the handover.
- **Provisions.** A provision covers a loss or a cost clearly identified, probable or certain at
  the closing date, whose amount is not yet known (art. 3:28 and 3:32 of the same decree): a
  dispute, a guarantee given, a large repair to come. `doctor` asks the question every year; the
  answer is the human's, with the paper that supports each amount:

  ```bash
  uv run compta <slug> year-end set-provisions --year <year> \
      --file ~/komptine/<slug>/provisions-<year>.json \
      --basis "<who was asked, when>" --username agent
  uv run compta <slug> year-end set-provisions --year <year> --none --basis "<why>" --username agent
  ```

  Write the file in the company's workspace (`~/komptine/<slug>/`), never in the komptine
  checkout: it names the company's disputes and their amounts. It lists every provision standing
  at the closing date, the ones of earlier years included (amount 0 to reverse one): `kind`
  (`pensions`, `major_repairs`, `environmental`, `other`), `label`, `amount`, `tax` and
  `tax_basis`, each a text (a `null` is refused). komptine books the change `63x ↔ 16x` (`160`
  pensions, `162` major repairs, `163` environmental obligations, `164` other risks).
  `tax` is `exempt` or `taxed`. A company's provision is exempt only when it comes from an
  obligation the company contracted, or from a legal or regulatory obligation other than
  accounting law (art. 194 CIR92), and meets art. 48 CIR92 and art. 22 to 27 AR/CIR92, with the
  statement to attach to the return (form 204.3). A repair that is only planned, on a quotation,
  is not exempt. Otherwise the provision is taxed, and komptine adds it to the base (return code
  1009). The human or their accountant decides that: record their answer and its reason, never
  your own. A provision for taxes (`161`) or a deferred tax (`168`) stays an entry by hand, and
  keeps the fill sheet's blocker.

  Books that already carry a provision when the exercise starts (in the opening balance, or
  booked by hand in an earlier year) need one more answer with the first list, and `doctor` says
  so: how much of that provision was taxed when it was booked. Ask the human for the last
  corporate-tax return filed and read its code 1009, or its form 204.3 when the provision was
  exempt; never assume either.

  ```bash
  uv run compta <slug> year-end set-provisions --year <year> \
      --file ~/komptine/<slug>/provisions-<year>.json \
      --opening-taxed <amount> --opening-basis "<the return or form it is read from>" \
      --basis "<who was asked, when>" --username agent
  ```

  Without it komptine would add to the base a provision already taxed, and refuses the answer.
- **Correcting an answer of an earlier year.** Each of these entries is the difference between
  the answer and the books. Once the next year's answer is recorded, the earlier one no longer
  changes: withdraw the later one first, correct the earlier year, then record the later one
  again. Nothing changes under a later closed year.

  ```bash
  uv run compta <slug> year-end clear --year <later year> --provisions \
      --reason "<why>" --username agent        # or --stock, or --write-down <document_id>
  ```
- **A customer unlikely to pay.** A receivable is written down when its payment at maturity is
  uncertain or compromised, in whole or in part (art. 3:46 of the same decree). `doctor` puts to
  the human every customer invoice still open at the closing date more than 90 days after it
  fell due, and every one written down before:

  ```bash
  uv run compta <slug> year-end doubtful --year <year>
  uv run compta <slug> year-end write-down <document_id> --year <year> --amount <lost> \
      --reason "<what happened>" --tax taxed --tax-basis "<why>" --username agent
  ```

  `--amount` is the write-down standing at that date, `0` when nothing is lost (no `--tax`
  then); komptine books the change, `6340 ↔ 409`, a reversal through `6341`. `--tax exempt`
  needs circumstances of the year particular to that customer, receivable by receivable (art.
  48 CIR92, art. 22 AR/CIR92) and the form 204.3; `--tax taxed` adds it to the base (return
  code 1020). The human's decision as well. The invoice stays on `400`: `407` is a
  presentation the balance sheet does not need. A receivable lost for good (a closed
  bankruptcy) is an entry by hand, then `year-end settle-without-payment`. A write-down on an
  invoice the customer paid since is reported by the audit until the next closing date's
  decision, `--amount 0` to reverse it.
- **Depreciation** is computed from the asset register; check it with
  `uv run compta <slug> fa list` and `fa show <asset_id>`. The first annuity is pro rata
  temporis from the acquisition date. A sole proprietor may take whole annuities instead
  (a company may not, art. 196 §2 CIR92): a whole one in the year of acquisition, none in
  the year the asset is sold. Not for an asset of the year the activity started, where the
  first annuity is limited to the months of activity: komptine keeps the pro rata share
  there. The human's decision, asset by asset, with `fa add … --full-first-year`, or
  `fa set-first-year <asset_id> full --username <who>` on an asset already registered
  (audited). Never book the difference by hand: the register would charge it again in a
  later year.
- **A fixed asset sold in the year:** record the day with `PATCH /fixed-assets/{id}`
  (`{"disposal_date": "2025-07-01"}`), also when the year it was bought in is closed. Its
  depreciation stops the day before, and `fa show <asset_id>` gives the total. Then book the
  sale (`POST /journal/entries`): credit the asset at its cost less the VAT deducted, debit its
  `2x9` account for that **whole** total, booked or left to the register. The gain goes on
  `741` and the loss on `641` for an ordinary replacement, on `763` and `663` for a sale that
  does not recur. Several assets sold in one entry may share one `63x` line for their last
  months: each `2x9` account takes its own assets' share. The sale invoice itself goes in as a
  sales document (step 04, `sale_invoice`), so that its VAT reaches grids 03 and 54 of the
  return. « Fixed-asset register vs balance sheet » compares each account with the register,
  for a company and a sole proprietor alike: a sale date without its entry, or an entry that
  takes off another amount, fails it, and the year does not close until it passes.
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
- `uv run compta <slug> year-end show --year <year>`: the stock and the provisions are answered,
  each with its basis; `year-end doubtful` has nothing left to decide. An answer you recorded
  without the human's own words is provisional: list it in the handover.
- For companies, the ISoc fill sheet has no unresolved blocker.
- The year-end entries changed the books the review (step 06) was marked on: look at what they
  added and mark 06 again (`doctor` shows it as to do). The tax decisions alone leave it done.

Do not close the year (`/fiscal-periods/close-year`): closing freezes it, and that is the human's
decision once the figures are approved.

Next: [`08-tax-advice.md`](08-tax-advice.md).
