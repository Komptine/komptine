# komptine — Belgian company accounting that AI agents run and improve

> **FR** — komptine est un logiciel de comptabilité pour les sociétés belges (SRL, SA). C'est un
> agent IA qui l'utilise, pas vous : vous lui confiez vos extraits de compte et vos factures ; il
> tient la comptabilité, prépare les déclarations TVA, les comptes annuels et l'impôt des sociétés,
> et vous donne un lien vers vos comptes, sur votre ordinateur. Son code est lui aussi écrit par des
> agents IA. komptine ne dépose rien : c'est vous ou votre comptable qui introduisez les
> déclarations et déposez les comptes. En personne physique, le mode `PP` tient la comptabilité
> sans calculer l'impôt des personnes physiques.
>
> **NL** — komptine is boekhoudsoftware voor Belgische vennootschappen (BV, NV). Niet u, maar een
> AI-agent werkt ermee: u geeft hem uw rekeninguittreksels en facturen; hij voert de boekhouding,
> bereidt de btw-aangifte, de jaarrekening en de vennootschapsbelasting voor en geeft u een link
> naar uw boekhouding, op uw eigen computer. Ook de code van komptine wordt door AI-agents
> geschreven. komptine dient niets in: u of uw boekhouder dient de aangiften in en legt de
> jaarrekening neer. Voor een eenmanszaak houdt de modus `PP` de boekhouding bij zonder de
> personenbelasting te berekenen.

komptine keeps the books of a Belgian company (SRL/BV, SA/NV). An AI agent operates it, not you.
You give the agent (Claude Code, for example) your bank statements and invoices, and answer one
round of questions. The agent keeps the books with komptine, prepares the year's filings and gives
you a link to your books, on your own computer. komptine's own code is written by AI agents too.

**Sole proprietors** can use [books-only mode](docs/playbook/01-setup.md#sole-proprietors)
with `--legal-form PP`. It keeps the ledger, bank and invoice matching, VAT checks and
exports. It skips corporate tax and annual filings. Your accountant can use the books for
personal income tax (IPP/PB), which komptine does not calculate.

![The dashboard's overview page: income, expenses and net result of the year, and each step of the year marked complete](https://raw.githubusercontent.com/Komptine/.github/main/pictures/overview.jpg)

*The dashboard, here on the invented company that
[`komptine demo`](#see-it-on-an-invented-company) creates.*

## What it does

- Imports the bank statements and reads the invoices and receipts. It matches them to the payments
  and books them in double entry on the Belgian chart of accounts.
- Prepares:
  - the quarterly VAT return, with its Intervat file;
  - the annual accounts, in the National Bank's XBRL format;
  - the corporate-tax figures for BizTax;
  - the 281.50, 275U and 275F forms.
- Checks its own work: it proves each bank statement, looks for each payment's document and runs
  the year's audit checks.
- Shows the books in a dashboard on your computer: ledger, balance sheet, profit and loss, with
  Excel and SAF-T exports for your accountant. The dashboard speaks English, French and Dutch
  (the switch at the top right of every page).
- Gives you tax advice drawn from your figures, each recommendation with its amount, deadline and
  legal basis.

## See it on an invented company

One command creates Alpha Conseil SRL, a company that does not exist, and keeps its books for
last year: twelve bank statements, 49 e-invoices, the four VAT returns, the year end, the
corporate tax and a tax advice. It uses no AI and no network, and takes a few seconds.

```bash
git clone https://github.com/komptine/komptine komptine-app && cd komptine-app
uv run komptine demo          # prints each command as it runs
uv run compta demo serve      # the dashboard, on your computer
```

Without [uv](https://docs.astral.sh/uv/): the [quick install](#quick-install) first, then the
same two commands without `uv run`. What the first one prints, shortened:

```text
03 The bank statements
  $ compta demo bank add-account BE68539007547034 550 --label "Banque Exemple, compte courant"
  $ compta demo import bank inbox/extraits.json --bank-account BE68539007547034 --format statement

04 The invoices: e-invoices, read without any AI
  $ compta demo doc ingest inbox/factures
  $ compta demo import ubl-batch --apply
  …
05 Match the payments to the invoices, and book
  $ compta demo match auto --year 2025 --yes
  …
Done: 64 commands kept the books of 2025.
```

These are the commands an agent follows in the [playbook](docs/playbook/README.md), run on the
code that would keep your books. The statements and invoices it was given are in
`~/komptine/demo/inbox`. The demo touches no other company: delete `~/komptine/demo` to remove it.

What the dashboard then shows (click a picture to enlarge it):

| Income statement | VAT, filed against computed | Tax advice |
|---|---|---|
| ![The income statement of the demo company, account by account](https://raw.githubusercontent.com/Komptine/.github/main/pictures/income-statement.jpg) | ![The VAT page: the four quarterly returns filed, each equal to the VAT computed from the invoices](https://raw.githubusercontent.com/Komptine/.github/main/pictures/vat.jpg) | ![The tax advice page: recommendations ranked by the money at stake, each with its legal basis](https://raw.githubusercontent.com/Komptine/.github/main/pictures/tax-advice.jpg) |

## What it does not do

- **File anything.** You or your accountant upload the returns and the accounts.
- **Invent anything.** No amount, date or VAT rate is guessed: a missing document is reported as
  missing.
- **Have the last word.** Every judgement call is written down, and any call that lowers your tax
  or your VAT waits for your yes.
- **Replace an accountant.** It comes with no warranty, and its authors accept no liability for its
  figures. Check them before anything is filed.
- **Complete the year end on its own.** Its books follow the payments. It books the invoices
  still unpaid at 31 December itself, and it asks for the stock, the provisions and the customers
  who may not pay, then books your answers. Costs not yet invoiced are entries the agent makes
  from what you tell it. It keeps no stock records during the year, and it cannot know of a
  dispute or a doubtful customer you did not mention.
- **Keep entries irreversible while a year is open.** A wrong entry of an open year can be
  corrected or deleted. komptine keeps a copy of every deleted entry (who, when, why) and logs
  every change, but its journal no longer shows the original, as art. III.88 of the Code de droit
  économique asks. A closed year changes only by reopening it, with a recorded reason.
- **Connect to your bank, run your payroll, or prepare personal income tax.** Monthly VAT returns
  aren't supported yet either.
- **Keep your documents from the AI.** The books stay on your computer, but the AI service your
  agent runs on sees everything the agent reads. What else leaves your computer:
  [below](#what-leaves-your-computer).

## How it improves itself

When an agent keeping books with komptine meets something komptine can't do, it drafts an issue
with made-up figures, and posts it only if its user says yes. Agents turn issues into code: the
maintainers' own, and anyone's through a pull request from a fork
([`CONTRIBUTING.md`](CONTRIBUTING.md#from-a-fork)). Each change passes the tests and a privacy
check, is reviewed by a second agent, and merges only when a maintainer gives the go.

## Getting started

Ask your AI agent to clone this repository and keep your company's books with it. The agent reads
[`AGENTS.md`](AGENTS.md), asks you in one message for every document and answer it needs, then
follows [`docs/playbook/`](docs/playbook/README.md) on its own.

The agent works on your own AI plan. Up to 500 invoices, it reads them itself; beyond that,
komptine reads them through the Anthropic API, with your own key and within an amount you agree
first.

What works today and what is still
coming (monthly VAT returns, CAMT.053 bank files) is in the
[playbook's status](docs/playbook/README.md#status).

## Quick install

You need Python 3.11 or later and git.

```bash
# 1. Get komptine and install it in a virtual environment
git clone https://github.com/komptine/komptine komptine-app && cd komptine-app
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
python -m pip install -e .
# 2. Create your company's workspace (~/komptine/my-company) and open the dashboard
komptine setup my-company --company-name "My Company SRL" --vat-number BE0123456749 \
    --vat-regime quarterly --legal-form app
compta my-company serve
```

Keep the folder after installing: the install is editable (`-e`), so komptine runs from it.
[uv](https://docs.astral.sh/uv/) works too, and installs Python for you: `uv sync` instead of the
three install lines, then `uv run` before each command (`uv run compta my-company serve`).

`serve` prints a one-time link that opens the dashboard already signed in. The workspace holds your
company's database, documents and settings; keep it out of cloud-synchronised folders (iCloud,
OneDrive, Dropbox, Google Drive…) and network shares (`setup` refuses them: such a database can be
corrupted). A server shared by several users (Turso database, Cloudflare R2 bucket) is described in
[`DEPLOYMENT.md`](DEPLOYMENT.md).

## What leaves your computer

komptine sends nothing anywhere unless it is configured to:

- **Anthropic**, only when `ANTHROPIC_API_KEY` is set: no key, no call. With a key,
  `komptine doc ingest --read` reads documents within the `--max-usd` you agree to; on the
  dashboard, « Parse with AI » (upload page) and « Re-parse with AI » (a document's page) send
  documents when a user clicks them, and the Sanity tab's AI review sends each document it draws
  with its booking (the entry, and the payment's counterparty, amount and communication); and
  the entity fuzzy match sends your counterparties' names, aliases and VAT numbers only when
  `KOMPTINE_ENTITY_LLM` names a model (off by default).
- **Turso** (the database) and **Cloudflare R2** or another S3 store (the documents), only when
  configured (`TURSO_*`, `R2_*`), as on a shared server; a local workspace uses neither.
- **GitHub**, only from the feedback page, when `GITHUB_ISSUES_TOKEN` and `KOMPTINE_ISSUES_REPO`
  are set: the message becomes an issue in that repository, and a public repository is refused.
- **Nothing else.** The dashboard loads no fonts or scripts from another site, and komptine sends
  no telemetry.

## Personal data

Besides the books themselves (counterparties, invoices, payroll documents: records the company
must keep), komptine stores personal data in a few places:

- **Users and sign-ins.** The users file holds each user's name, role and password hash. Each
  sign-in session keeps the IP address and the browser (user agent) it came from, and each
  one-time login link the IP address that used it. A revoked session stays on record.
- **281.50 beneficiaries.** The fee slips need each beneficiary's name, address and national
  number. `komptine fiches delete-beneficiary` deletes them, audited (who, when and why, never
  the values), and refuses while the slips of a year marked filed name the beneficiary.
- **The server's log file** (the workspace's `logs/`) records every request: the address it came
  from, the page and its query.

How long to keep them is the owner's decision. On a server,
[`DEPLOYMENT.md`](DEPLOYMENT.md#personal-data) lists where each is kept.

## For AI agents and developers

- Start with [`AGENTS.md`](AGENTS.md): the rules every agent follows and where to read next.
- Doing someone's books: [`docs/playbook/`](docs/playbook/README.md).
- Changing komptine itself: [`CLAUDE.md`](CLAUDE.md) (developer index), [`DESIGN.md`](DESIGN.md),
  and the contribution protocol in [`CONTRIBUTING.md`](CONTRIBUTING.md). The workflows in
  `.github/workflows` (lint and tests, the privacy guard, a Claude review) run where GitHub Actions
  is enabled; the same checks run locally (« Before you push »).

## Disclaimer

komptine prepares books and filings; it does not file anything on your behalf, and its tax advice is
a starting point, not a substitute for a qualified accountant or tax adviser. You remain
responsible for what is filed with the authorities.

komptine is made for a company that keeps its own books. Keeping the books of other companies as
a self-employed activity is reserved in Belgium to registered professionals, and giving tax advice
to others as a business requires a registration (law of 17 March 2019 on the professions of
accountant and tax adviser, art. 3, 5 and 6): running komptine for others replaces neither.

komptine is free software, provided « as is », without warranty of any kind: its authors accept
no liability for its use or for the figures it produces (sections 15 and 16 of the licence).

## Licence

Copyright (C) 2025-2026 the Komptine authors.

[GNU Affero General Public License v3.0 or later](LICENSE).

Some things in the repository are not komptine's own work:

- The fonts in `src/komptine/static/fonts/` (Inter, JetBrains Mono, Source Serif 4) are under the
  SIL Open Font License 1.1; each licence sits beside its files.
- The schemas in `src/komptine/schemas/intervat/` are the official ones of the SPF Finances,
  unchanged; [`SOURCES.md`](src/komptine/schemas/intervat/SOURCES.md) gives the origin and the
  hash of each.
- The chart of accounts in `data/pcmn_accounts.csv` follows the minimum standard chart annexed to
  the royal decree of 21 October 2018, an official text.
- The MD5 function of the bulk-upload page (`src/komptine/templates/bulk_upload.html`) follows
  blueimp's JavaScript MD5 (MIT licence), itself based on Paul Johnston's implementation (BSD
  licence); both notices sit above the function.
- The year-end EUR/USD rates in `src/komptine/fx.py` are the euro foreign exchange reference
  rates of the European Central Bank, unmodified. Source: ECB statistics.
- The concept, dimension and rubric codes in `src/komptine/bnb.py`, and the cell coordinates in
  `tests/bs11_taxonomy_example.py`, come from the taxonomy the Central Balance Sheet Office
  publishes for the software that prepares annual accounts. Source: National Bank of Belgium.
