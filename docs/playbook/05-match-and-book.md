# 05 — Match payments to documents and book them

**Goal:** every bank movement booked on the right account, and every movement that needs a
supporting document linked to one.

## Match

```bash
uv run compta <slug> match auto --year <year> --dry-run   # preview
uv run compta <slug> match auto --year <year> --yes       # apply
uv run compta <slug> match manual <bank_tx_id> <document_id>
uv run compta <slug> match report
uv run compta <slug> report unmatched   # movements not booked, documents allocated to no payment
```

The automatic matcher uses, in order: structured communication, payment reference, document
number, then amount with entity and date windows; it only matches when exactly one candidate fits
(see `design/bank-and-matching.md`). A candidate it cannot apply is skipped and printed with its
reason. Most often the movement has no party yet: give it its document's party
(`uv run compta <slug> bank set-entity <tx_id> <entity_id> --username agent`) and run it again. Look at what remains
with `report unmatched`: the movements not booked yet and the documents allocated to no payment. A
booked payment still waiting for its document is not in it: `doctor` counts them (step 05) and the
coverage page lists them (`/dashboard/coverage?year=<year>`). A customer paying several invoices at
once, or one invoice in several payments, is matched by hand.

## Book

- **Rules first:** `uv run compta <slug> rules add <entity_id> <account_code>` for recurring
  counterparties (fuel cards, insurers, telecom, social insurance fund…); `--incoming` /
  `--outgoing` give the money received from a party, or paid to it, an account of its own. Then
  `uv run compta <slug> journal auto-book-bank-to-account --year <year> --dry-run`, then without
  `--dry-run`. It refuses while a movement of that year carries a counterparty name no entity
  has: give each one its party first (`entity add-alias`, then `entity backfill`, or
  `bank set-entity`). A movement without a counterparty name (a bank's own fee) never blocks it:
  it is listed `NO PARTY` and left unbooked. Give it a party with `bank set-entity`, or — for a
  fee that comes back every month — add to the bank's entity an alias its communication carries
  (`entity add-alias <id> "Frais de tenue de compte"`) and run `entity backfill`.
- **One movement at a time** (a contribution: an SRL's apport on `1109`, an SA's capital on
  `100`; a one-off purchase): `uv run compta <slug> bank book <tx_id> <account_code> --username agent`, with
  `--document <document_id>` to link the document it pays. A rule would book that party's
  later movements the same way: keep rules for the recurring ones.
- **Entries without a bank movement** (depreciation, accruals, corrections, cash):
  `POST /journal/entries`; link their documents with `POST /journal/entries/{id}/link-document`
  (the playbook's README, « Using the API »).
- **Two movements that cancel each other** (a refund of a double payment):
  `uv run compta <slug> bank offset <tx_id> <offset_tx_id>`.

## Choosing accounts (Belgian PCMN)

| Kind | Account |
|---|---|
| Goods for resale, raw materials | 60x |
| Services, rent, fees, insurance, telecom, fuel | 61x (fees to the accountant 6180, lawyers 6181…) |
| Director's remuneration (and social contributions the company pays for them) | 6185 |
| Employees' wages and social charges | 62x (documented through the payroll ventilation, `komptine wage status`) |
| Depreciation | 630x |
| Taxes other than income tax, fines | 640–643 (fines are not deductible) |
| Bank charges and interest | 65x |
| Corporate income tax | 670 (prepayments on 412 during the year) |
| Sales | 70x |
| Customers / suppliers | 400 / 440 |
| VAT | read from the documents; never booked by hand |
| Dividends and directors' shares to pay | 471 / 472 |
| Director's current account | 489 (or a dedicated 48x) |
| Fixed assets | 2x; the register entry is created from the booking (`POST /fixed-assets/from-booking`) |

A purchase booked in class 2 is declared on VAT grid 83, whatever it cost: the register refuses
an asset whose invoice line is on another grid, and its message says what to change. Whether
small equipment is capitalised or charged to the year is the company's own valuation rule, not a
VAT threshold: follow last year's accounts, or the human's answer. Charged to a 61 account, it
keeps grid 81 or 82 and needs no register entry. One payment may do both (a laptop on 240, paper
on a 61 account): split the booking, and only the laptop's line must be on 83.

Accounts that never need a document (transfers, taxes paid to the administration, loan
repayments) are exempt from the coverage checks by komptine's rules; a single movement that has no
document and never will is marked with a written reason:
`uv run compta <slug> bank set-doc-not-required <tx_id> --reason "…" --username agent` (`--clear`
withdraws the mark).

## Owner movements

In PP books, use equity account `109` (*Compte de l'exploitant*) for the owner.
For a contribution to the business bank account, debit bank and credit `109`. For
a private withdrawal, debit `109` and credit bank. In both cases use
`uv run compta <slug> bank book <tx_id> 109 --username agent`. Neither changes the result.
Keep wholly private purchases out of the business invoice register. A linked invoice
can still affect the purchase grids even when its deductible VAT is zero.

For a mixed purchase paid from the business account, split the **gross** payment on
the linked bank entry. Debit the business share to the expense and the private share
to `109`. Record the evidence in `decisions.md`. For example, half business use on
a €121 service (€21 VAT) gives two debits of €60.50 against the €121 bank credit.
With fully deductible business use the reports show €50 expense, €10.50 recoverable
VAT and €60.50 drawn by the owner. Never apply the same private percentage twice.

If the invoice stays entirely on an expense account, use the dated decision below
on a dedicated account. Move the gross private part to `109` in a separate OD
(credit the expense, no second invoice link). The OD alone does not reduce VAT.
Check the result and the VAT return against the supporting documents.

## Mixed-use purchases

Use the company's documented share of use for taxable transactions (art. 45 §1 CTVA).
If the share or its start date is unclear, record the question in `decisions.md` for the
human to confirm. Never guess a percentage. A decision covers the **whole account**.
Use separate purchase accounts when two purchases have different deductible shares.

For example, suppose a subscription on account `612900` has 50% documented taxable use
from 1 April 2026. A €121.00 invoice (€100.00 plus €21.00 VAT) then gives €10.50
deductible VAT and €110.50 expense for a company entitled to deduct.

```bash
uv run compta <slug> accounts list-vat-deductibility
uv run compta <slug> accounts set-vat-deductibility 612900 0.50 --effective-from 2026-04-01 \
  --basis "Usage log shows 50% taxable use, art. 45 §1 CTVA" --username agent
```

For each purchase, komptine uses the latest decision in force on its VAT recognition
date (normally the invoice date). A March invoice paid in April keeps its March rate.
The writer refuses dates in or before a closed or filed period. The company’s VAT
eligibility still governs whether it may deduct anything. Income tax deductibility
is separate.

## Known limits

- komptine counts an invoice once it is linked to a booked payment or a journal entry. Invoices
  unpaid at 31 December are therefore not yet in the books: step 07 books them
  (`year-end book-unpaid`).
- **The payment of an invoice booked unpaid last year** settles it on `400` / `440`:
  `journal auto-book-bank-to-account` does that before any rule when the movement names the
  invoice or is the only one of that amount. A movement of a counterparty with such invoices
  open, where it is not clear which one it pays, is left unbooked and listed: say which with
  `uv run compta <slug> year-end settle <tx_id> <document_id> --username agent`, or book it by
  hand (`bank book`) when it pays something else.
- **Card settlements:** a credit card's monthly debit pays many purchases. With the card's
  detailed statement, link each purchase's document to that one movement (`match manual`, once
  per document). Without it, book the debit on `499` and ask the human for the statement.
- **An invoice paid net of a credit note** in one transfer: link the invoice only. A credit note
  allocated to an outgoing payment is an audit error (sign mismatch) and shrinks the invoice's
  share. Write it down in `decisions.md`.
- **A cash discount** (escompte: the total less 1–2 % of the base) never matches automatically:
  match it by hand.

## Checks

- `uv run compta <slug> report unmatched` (movements not booked, documents allocated to no
  payment) and `uv run compta <slug> doctor --year <year>`, step 05 (booked movements still
  without their document): what is left is understood and written down.
- `uv run compta <slug> audit`: no error-level finding left unexplained.
- Bank coverage by month: every movement booked; every movement needing a document has one.

Next: [`06-review.md`](06-review.md).
