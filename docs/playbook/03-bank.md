# 03 — Bank statements

**Goal:** every bank movement of the year in komptine, with opening and closing balances proven
against the bank's own statements.

## Register each account

Each IBAN maps to a general-ledger account (`550` for the first current account; create `5501`,
`5502`… for the others with `komptine accounts add 5501 "<Bank> current account" asset`). Use the
same code as in the opening balance (step 02).

```bash
uv run compta <slug> bank add-account BE00000000000000 550 --label "<Bank> current account"
```

Foreign-currency accounts need `--currency`, and their value comes from the position register
(see `design/positions-and-fx.md`) — tell the human if the company has any.

## Import

```bash
uv run compta <slug> import bank <file> --bank-account BE00000000000000 --format <format>
```

| Source | `--format` | Notes |
|---|---|---|
| **CODA** (every Belgian bank) | `coda` | the best source: each statement is checked, see below |
| **PDF statements of any bank** | `statement` | read them into a statement file first (next section) |
| AION / UniCredit CSV | `aion` | |
| BNP Paribas Fortis CSV (FR/NL) | `bnp` | |
| KBC CSV (French headers) | `kbc` | overlapping exports can duplicate rows — import non-overlapping periods |
| Belfius PDF statements (FR/NL) | `belfius` | Text PDFs in EUR. Check the movements against the opening and closing balances marked `SOLDE AU` or `SALDO OP`. |
| Pleo CSV/XLSX | `pleo` | or `import pleo-pack` to attach the receipts at the same time |
| IbanFirst CSV/XLSX | `ibanfirst` | |
| Stripe payouts | `import stripe-payouts` | books gross sales, refunds and fees through a clearing account, the sales on the income account you name (`--income-account 700`, or the company's own 70x); first record the prefix of its documents' numbers once: `company set --ticket-document-prefix <prefix> --username agent`. An item whose label holds none of komptine's words for access, accommodation or a donation is taxed at 21 %: name the event's own items once with `company set --ticket-item-natures "<words>=access" --username agent` |
| CAMT.053 (ISO 20022 XML) | 🚧 later | ask the bank for CODA instead |

Imports are atomic per file and idempotent: importing the same file twice adds nothing.

**One source per account and period.** Each export has its own references, so the same movement
imported from the CSV and from the CODA would be stored twice. Use CODA when the bank provides it,
otherwise its CSV export, otherwise the PDFs. Every import refuses a file holding movements the
account already has, same day and amount, from another kind of export, and lists them: import that
period from one export only. Only if you have checked, one by one, that the listed movements are
different ones, import again with `--allow-lookalikes`. CODA and statement-file imports also refuse
a statement whose period the account already holds from another export.

**Nothing before the opening.** An import cannot be undone, so every import refuses a file whose
movements are all dated before the opening of the books (the OUV entry of step 02): it is a
statement of the previous year. A file that straddles the opening imports. Use
`--allow-before-opening` only if you have checked that those movements belong in the books, and
record why in `decisions.md`.

For `coda` and `statement` imports, nothing is imported unless **every statement foots** (opening
balance + movements = closing balance, to the cent) and **consecutive statements chain** — each
opens on the day the previous one closed, at its closing balance, and its number comes next —
within the file **and with the statements imported before**; the command then prints each
statement it checked, with its balances. When a statement is missing, import it first (from the
CODA, or from its PDF through a statement file). Only when it cannot be had at all, import with
`--allow-gap`, and record in `decisions.md` which period is missing and where its movements come
from. Each of these overrides (`--allow-lookalikes`, `--allow-before-opening`, `--allow-gap`) is
provisional: mark it so in `decisions.md`, for the human's yes at the handover (`AGENTS.md`,
rule 3). A day without movement may come in the CODA as an empty statement: it is checked like the
others.

## PDF statements: the statement file

When the bank's PDFs are all there is, read them yourself and write **one JSON file per account**
with all its statements of the year, then import it with `--format statement`. This works for any
bank and for scanned statements: you read the page, komptine checks what you read.

```json
{
  "format": "komptine-statement/1",
  "bank": "Example Bank",
  "account": {"iban": "BE68 5390 0754 7034", "currency": "EUR"},
  "statements": [
    {
      "number": "001",
      "opening": {"date": "2024-12-31", "balance": "1000.00"},
      "closing": {"date": "2025-01-31", "balance": "1249.50"},
      "transactions": [
        {"date": "2025-01-02", "value_date": "2025-01-02", "amount": "1500.00",
         "counterparty_name": "Customer SRL", "counterparty_iban": "BE.. as printed",
         "structured_comm": "+++000/0000/00101+++"},
        {"date": "2025-01-15", "amount": "-1250.50", "counterparty_name": "Landlord",
         "communication": "Rent January"}
      ]
    }
  ]
}
```

- **Copy, never compute.** Every date and amount exactly as printed. Amounts as strings with a dot
  and no thousands separator; negative = money out. Every line counts, bank fees and interest
  included.
- `number`: the statement number as printed (`001`, `2025/001`); leave it out if there is none.
- `opening`: the previous balance and its date (*solde précédent*, *vorig saldo*) — the date the
  previous statement closed, or the first day of the period when that is what the page prints;
  `closing`: the new balance and its date. A statement without movements still belongs in the
  file: it keeps the chain.
- `date`: the movement's date on the statement; `value_date` (optional): its value date.
- `counterparty_iban`: only an IBAN; leave it out if the line shows none. `structured_comm`: the
  `+++…+++` communication; any other text goes in `communication`. `reference` (optional): the
  bank's own reference of the movement.

komptine refuses the whole file, and says where, unless: the IBANs and structured communications
pass their check digits (which catches most misread digits), amounts have at most two decimals,
every movement's date lies within its statement, each statement foots and consecutive statements
chain. When a check fails, read the page again: a missed line or a wrong sign is the usual cause.
**Never adjust an amount to make a statement foot.**

A movement's reference is its statement's closing date and number plus what the line says (date,
amount, counterparty, communication), so importing the same statements again adds nothing, whatever
the order of the lines. komptine holds each statement once: if the file reads a statement it already
holds otherwise — a line more or less, another amount, sign, date, counterparty, communication or
balance — the import is refused and shows both readings. Check the page. If the held reading is
right, correct the file. If the file is right, import it again with
`--replace --reason "<what was misread>"`: komptine replaces the held reading (audited), as long as
none of its movements has been booked, matched or annotated yet — otherwise undo that first.

The first statement of next year usually holds the last movements of this year: import it too.
Movements dated next year do not affect this year's figures. The **last statement of the
previous year** proves the opening balance: read it, do not import it — its movements are
last year's, already in the opening entry, and an import cannot be undone.

## Recognise the parties

- **Transfers between the company's own accounts:** add the company's own IBANs to its own entity
  so that these transfers are recognised (they are booked on `580`, internal transfers):
  `uv run compta <slug> entity list` shows its id, then
  `uv run compta <slug> entity add-iban <id> BE00000000000000`.
- **The director's personal account:** create an entity for the director with their IBAN:
  `uv run compta <slug> entity add "<First Last> (director)" --type other --iban BE00…`. Their
  flows — remuneration, repayments of a current account, reimbursed expenses — are reviewed one by
  one in step 06. When the company bears the director's name, never give its own entity that
  name as an alias: the director's personal transfers would be attributed to the company.
- `uv run compta <slug> entity backfill` links movements to known entities by IBAN and alias.

## Checks

- **Each statement foots.** The opening balance plus imported movements must equal the closing
  balance. Komptine checks this for CODA and statement files. For Belfius PDFs and CSV exports,
  compare the result with the balances the bank shows.
- **The chain is continuous:** each statement starts where the previous one ended, and every month
  of the year is covered for every account. For CODA and statement files komptine checks it, across
  imports too. For Belfius PDFs and CSV exports, compare the balances the bank shows.
- **Year-end:** the bank account's balance in komptine at 31 December
  (`uv run compta <slug> report ledger 550 --from <year>-01-01 --to <year>-12-31`) equals the
  bank's closing balance on that date.
- **Card statements:** a credit card shows up as one monthly debit; keep the card's detailed
  statement — each purchase on it needs its receipt (step 04).

## Record in `decisions.md`

Accounts registered, any period not covered, any statement that does not foot.

Next: [`04-documents.md`](04-documents.md).
