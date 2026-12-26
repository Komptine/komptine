# 00 — Intake: ask for everything, once

**Goal:** collect, in one round, every document and answer you will need, so that after the
human's reply you can work alone. Adapt the language (French, Dutch, English) to the human.

## Before asking

- Read [`README.md`](README.md) (status table) so you do not ask for things komptine cannot use yet,
  or so you can explain the workaround.
- If the human already gave some information, do not ask for it again. Whatever the public
  registry shows (legal form, address, directors, VAT registration — `kbopub.economie.fgov.be`),
  look it up instead of asking: one search, for this company. The registry lets anyone consult
  one entity at a time, and forbids reusing or systematically downloading what its Public Search
  shows: never script it, and never run the company's counterparties through it.

## How to ask

1. **Closed questions through your interactive question tool.** If your environment has one (in
   Claude Code: `AskUserQuestion` — up to 4 questions per call, 2 to 4 options each, multi-select
   when several answers can apply, the human can always type another answer), use it: it is faster
   for the human than writing. Ask the batches below one after the other, without commentary in
   between.
2. **One plain message for the documents** (and for the few free-text answers): what to put in the
   folder, and how to share it.

### Question batches

| Batch | Question | Options |
|---|---|---|
| Company | Legal form? | SRL/BV · SA/NV · SC/CV · SNC/VOF or SComm/CommV · other |
| | For an SNC/VOF or SComm/CommV: are all the partners with unlimited liability individuals? | yes · no, at least one is a company |
| | Does the financial year follow the calendar year? | yes · no (first year longer than 12 months) · no (other) |
| | How does the company file its VAT today? | quarterly returns · monthly returns · partly exempt (pro-rata deduction) · no periodic return (franchise or exempt) |
| | Who files the VAT returns today, and the last one filed? | the company on Intervat · an accountant · not yet registered |
| | Construction-sector work (co-contracting)? | yes, invoiced in autoliquidation · yes, renovation for private persons at 6 % · no |
| People | Is a director paid by the company? | monthly remuneration · occasional · no |
| | Employees? | yes · no |
| | Linked companies (shareholdings, common directors)? | yes · no · not sure |
| | Dividends decided this year? | yes · no |
| Private use | Company vehicle? | passenger car · light van/pick-up · none |
| | Used privately? | no, the director has another private vehicle · yes · no vehicle |
| | Private expenses paid by the company? | never · yes, always repaid · sometimes not repaid |
| | Cash payments or withdrawals? | none · a few · regularly |
| Year end | Stock at the end of the year (goods, materials, work in progress)? | none · yes, counted and valued · yes, not counted yet |
| | A dispute, a guarantee given, or a customer unlikely to pay? | none · yes · not sure |
| Tax and expectations | Tax losses or investment deductions carried forward? | yes · no · don't know |
| | Shares issued under the VVPRbis regime? | yes · no · don't know |
| | What do you expect? (multi-select) | books · VAT check · annual accounts · tax return figures · tax advice |

An SNC/VOF or SComm/CommV deposits its annual accounts with the National Bank only when it is
not small (the size test of art. 1:24 CSA) **and** at least one partner with unlimited liability
is a company (art. 3:9 CSA):

- **It owes no deposit** — it is small, or every partner with unlimited liability is an
  individual. komptine keeps its books like any company's; its year end stops at the annual
  accounts the partners approve, with no deposit (steps 01 and 07). This path is **indicative**:
  no real partnership's year has been run through it yet. Say so to the human before starting,
  and advise them to have the first year read by an accountant.
- **It must deposit.** That takes the full model of the annual accounts, which komptine does not
  produce: tell the human so before anything else, and stop there.

Free text, in the plain message: a contact phone number (the 281.50 slips need one), the
enterprise number if you could not find it, the names of the
directors and shareholders with their percentages, and anything the registry does not show.
For the VAT: without periodic returns, whether it is the small-business franchise or an
exemption; for a quarterly filer whose accountant files, whether komptine takes the returns over and
from which quarter (the one after the last return filed). The answers give `komptine setup` its
`--vat-regime` (`quarterly`, `monthly`, `mixed`, `franchise` or `exempt`), `--vat-start` and
`--no-vat-filing` (step 01). komptine prepares quarterly returns only.
For the year end: with stock, the count at the closing date, valued at cost; with a dispute, a
guarantee or a customer unlikely to pay, what happened and the amount at stake. Nothing in the
bank statements or the invoices shows either, and komptine has no stock module: step 07 books
them from these answers.

### The documents (plain message)

1. **Bank statements of the whole year, for every account** — current accounts, savings accounts,
   credit cards (with the detailed card statements), payment platforms (Pleo, Stripe, PayPal,
   SumUp, Mollie…). Include the **last statement of the previous year** and the **first of the next
   year**: they prove the opening and closing balances. Best format: **CODA** files (ask the bank
   for "CODA"); otherwise the CSV/XLSX export or the PDF statements.
2. **All purchase invoices and receipts** of the year, including small card receipts and credit
   notes. PDF, photos (JPG/PNG) and e-invoices (UBL/Peppol XML) are all fine.
3. **All sales invoices** of the year, including credit notes and deposit invoices.
4. **Last year's annual accounts** as filed with the National Bank: the **XBRL file** (downloadable
   from the NBB's Central Balance Sheet Office "consult" site) and the PDF; and, if the accountant
   can provide them, the **closing trial balance** (balance des comptes / proefbalans) and the
   **depreciation table** (tableau d'amortissement / afschrijvingstabel). A company in its first
   financial year has none: ask for its deed of constitution instead.
5. **Tax documents**: last corporate tax return and assessment notice, the year's VAT returns if
   already filed, proofs of advance tax payments.
6. **People and pay**: the social secretariat's reports or 281.10 slips if there are employees;
   the director's 281.20 slips and social-insurance statements.
7. **Contracts**: loans and leases (with repayment tables), vehicle purchase invoices and
   registration certificates, rental contracts, insurance.
8. **Legal**: statutes or last amendment, minutes of the general meeting.
9. **Year end**, where the answers call for it: the stock count at the closing date, valued at
   cost; the papers of a dispute, a guarantee or an unpaid customer (a lawyer's letter, a formal
   notice, a judgment, an insolvency notice).

Template (French — adapt as needed):

> Merci ! Il me reste à recevoir vos documents. Mettez-les dans un dossier (des sous-dossiers
> « banque », « achats », « ventes », « comptes annuels » sont bienvenus) et partagez-le-moi :
> extraits bancaires de toute l'année pour chaque compte, idéalement en format CODA, y compris le
> dernier extrait de <ANNÉE-1> et le premier de <ANNÉE+1> ; toutes les factures d'achat et
> tickets ; toutes les factures de vente ; les comptes annuels de <ANNÉE-1> (fichier XBRL de la
> Banque nationale + PDF) et, si possible, la balance de clôture et le tableau d'amortissement de
> votre comptable ; la dernière déclaration ISoc et l'avertissement-extrait de rôle ; les
> déclarations TVA déjà déposées ; les contrats de prêt et de leasing ; s'il y a du stock, son
> inventaire valorisé au 31 décembre <ANNÉE> ; les pièces d'un litige ou d'un client qui ne
> paiera pas.
>
> Ensuite je m'occupe de tout et je reviens vers vous avec un lien vers votre comptabilité.

## After the reply

- List what you received against what you asked for. Missing items that block a step (no bank
  statements; no prior-year accounts, unless the company is in its first financial year) justify
  one follow-up message; everything else is logged in `decisions.md` and handled as provisional.
  A first financial year has no prior-year accounts to wait for: step 02 records its constitution
  date and stops there.
- **Count the purchase and sales documents.** Up to 500, you read them yourself (step 04): no
  API key, but the reading runs on the human's own AI plan, and a few hundred documents take a
  good share of it. Say so in your next message. Beyond 500, you need the human's Anthropic API
  key: send them the step-by-step guide of step 04 now, in the same follow-up message if there is
  one.
- Do not copy the human's documents into this repository. Read them where they are.
- Next: [`01-setup.md`](01-setup.md).
