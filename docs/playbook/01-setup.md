# 01 — Install komptine and create the company

**Goal:** komptine installed, a workspace for the company, its identity recorded, the chart of
accounts loaded.

## Install

```bash
# uv installs Python and the dependencies in one go
#   Windows: winget install astral-sh.uv   macOS: brew install uv
#   Linux:   curl -LsSf https://astral.sh/uv/install.sh | sh
git clone https://github.com/komptine/komptine komptine-app && cd komptine-app   # anywhere but ~/komptine, where the workspaces go
uv sync
uv run komptine --help
```

Without uv: with Python 3.11 or later, `python -m venv .venv` in the checkout, activate it, then
`pip install -e .`. Each `uv run …` command of the playbook is then the same command without
`uv run`, in that activated environment.

To update komptine later: `git pull`, `uv sync`, then `uv run compta <slug> db init` for each
workspace, which applies the migrations the new version brings. A command run on a database that
lacks them stops and says so.

## Create the workspace

One command creates `~/komptine/<slug>/` with its `.env`, database, documents folder and first user,
initialises the database, records the company's name, numbers and legal form, and loads the chart
of accounts:

```bash
uv run komptine setup <slug> --company-name "<Legal name> SRL" --vat-number BE0123456749 \
    --vat-regime quarterly --legal-form app
```

- `<slug>` is a short lowercase name (`dupont-srl`); it names the company in every later command:
  `uv run compta <slug> <komptine command>`.
- `--legal-form`: `app` for a company without capital (SRL/BV, SC/CV), `kap` for one with capital
  (SA/NV). An SNC/VOF or SComm/CommV is given **by its name** (`--legal-form SComm`,
  `--legal-form VOF`): komptine keeps it on the model without capital and records the form, which
  is what lets its year end without a deposit (step 07). Any form may be named (`SRL`, `NV`…).
  For a sole proprietor use [`PP`](#sole-proprietors).
- `--vat-number` and/or `--enterprise-number` (a company that is not VAT-registered gives only the
  enterprise number). komptine checks the modulo-97 key and that both name the same company.
- Give `--vat-regime` with a VAT number. The periodic regimes are `quarterly`, `monthly`
  and `mixed` (partly exempt, with a pro-rata deduction). A company with no periodic
  return can start with its enterprise number and `--vat-regime exempt` or
  `--vat-regime franchise`. For `franchise`, verify the required VAT identification and
  record it with `company set --vat-number <number> --username agent`. Step 10 flags
  the missing number until it is recorded. Neither regime starts quarterly filing.
- komptine prepares the VAT returns of a `quarterly` filer only, from the current quarter on
  (step 10). `--vat-start 2026-Q3` sets the first quarter komptine prepares: the quarter after the
  last return filed outside komptine. When an accountant keeps filing the returns (intake), add
  `--no-vat-filing`: komptine then only checks them. For any other regime komptine only checks too.
  `setup` prints the mode the database holds, and `uv run compta <slug> vat filing-mode` shows
  it later.
- Every option is checked before anything is created: a mistyped option leaves nothing behind.
- `--username` (default `admin`) is the first dashboard user. It gets a random password nobody
  knows: the human signs in with one-time links (step 09).
- `--workspaces DIR` puts the workspace elsewhere than `~/komptine`. `setup` refuses a folder that a
  cloud service synchronises (iCloud, OneDrive and the SharePoint or Teams libraries it syncs,
  Dropbox, Google Drive, Box, Nextcloud, pCloud, and on Windows any folder a sync client
  registered), a network share, a folder inside a git checkout, and on Windows a folder outside
  the user's own folder (`C:\Users\<name>`), where the computer's other accounts could read it.
  The workspace is readable by its owner only. On a Mac, `setup` cannot see iCloud « Desktop &
  Documents », which synchronises `~/Desktop` and `~/Documents`: never put the workspace under
  them unless the human confirms that option is off in their iCloud Drive settings.

Running `setup` again is safe: it only adds what is missing (an existing `.env` keeps the human's
API key), and records the name, numbers, legal form and VAT regime you pass. A VAT number recorded
earlier that names another company than the numbers you pass is removed, and komptine stops preparing
VAT returns for a company left without one; `setup` prints what it corrected.

A re-run also puts the VAT returns in the mode its options ask for, so give the VAT options again:
with `--vat-number`, komptine prepares the returns of a quarterly filer unless `--no-vat-filing` is
given (and keeps the first quarter recorded unless `--vat-start` moves it); without
`--vat-number`, only `--no-vat-filing` changes the mode. Stopping is refused once komptine has
recorded a return or a regularisation.

A company already on a shared Turso database keeps its `<slug>.env` at the repository root
(see [`DEPLOYMENT.md`](../../DEPLOYMENT.md)). `setup` refuses that slug, and `compta <slug>` refuses
to run while both a `<slug>.env` and a workspace of that slug exist.

## Sole proprietors

For a Belgian sole proprietor (*personne physique*, *eenmanszaak*), use the registered
name and enterprise number. For example, without a VAT number, run

```bash
uv run komptine setup exemple --company-name "Jean Exemple" --legal-form PP --enterprise-number 0123456749
```

`EI`, `eenmanszaak` and `sole-proprietor` also select `pp`. For a VAT registration, supply
`--vat-number` and the actual `--vat-regime` as above. Record contact details as usual.
Skip BNB identity, `bnb status`, the partnership no-deposit decision and corporate tax.
The bundled chart adds account `109` for [owner movements](05-match-and-book.md#owner-movements).

To correct a mistaken form in open books, first withdraw any partnership no-deposit
decision with `bnb clear-no-deposit --year <year> --reason "<why>" --username agent`.
Then use `company set --legal-form PP --username agent` and `accounts seed` in the workspace.
Review existing postings, especially any earlier use of `489`. Nothing is relabelled or
transferred automatically. A closed year, a protected filing or imported comparatives can
prevent a change. If the owner incorporates, create a **new workspace** for the company.

## Record the company's identity

- **Legal name**: exactly as registered in the Crossroads Bank for Enterprises (public search:
  `kbopub.economie.fgov.be`). The registry page also gives the start date, legal form, registered
  office, directors, VAT registration and the end date of the financial year.
- **Watch out** when the company is named after a person (an SRL called "Dupont Jean"): do not add
  the bare personal name as an alias of the company's own entity, or bank transfers to that person
  would be attributed to the company itself.
- **Legal form** — komptine stores `pp` (sole proprietor), `kap` (companies with capital: SA/NV) or `app` (companies without
  capital: SRL/BV, SC/CV, SNC/VOF, SComm/CommV); `setup` records it, with the form itself when
  it was given by name. `uv run compta <slug> company show` prints both; an SNC/VOF or
  SComm/CommV set up as plain `app` is corrected with
  `uv run compta <slug> company set --legal-form SComm --username agent`.
- **Address and contact person** — the SAF-T export, the 281.50 slips (Belcotax) and the 275F form
  need them:

  ```bash
  uv run compta <slug> company set --street "Rue de l'Exemple 12" --postal-code 1000 \
      --city Bruxelles --country BE --contact-first-name Marie --contact-last-name Exemple \
      --contact-email compta@exemple.test --contact-phone +3220000000 --username agent
  uv run compta <slug> company show        # what is recorded, and what each export still needs
  ```

  `company set` also corrects the name, the numbers or the legal form; every change is audited.
  Once an annual account or a VAT return was filed under them (or last year's comparatives were
  imported), the numbers and the legal form's model no longer change: komptine names what was filed.
  The yearly BNB identification takes the name and the enterprise number from here.
- **Constitution date** (used by the advance-payment rules for young companies):
  `uv run compta <slug> biztax set-constitution-date YYYY-MM-DD --basis "<the deed, or the KBO>"
  --username agent`.
- **Financial year**: a company closing on 31 December sets nothing. For another closing date, read
  it in the statutes and record it **now**, before any other step: it is refused once data exists
  by exercise.
  `uv run compta <slug> company set --year-end 06-30 --basis "<the article of the statutes>"
  --username agent`. An exercise is then named after the year it closes in. The books, the result,
  the balance sheet, the year-close, the annual accounts for the BNB, the 275U and the 275F follow
  it; the BizTax fill sheet, SAF-T, vehicles and foreign-currency positions are **refused** for such a
  company (`design/financial-year.md`): tell the human before going on. A long first financial
  year is supported for a 31 December closing (`pnl_year_groups`, see `design/biztax.md`); a
  shortened or extended year after a change of closing date is not — stop and tell the human.
- **SME reduced rate** (art. 215 CIR92) is a per-year decision with a recorded basis, taken in
  step 07, not now.

## Chart of accounts

`accounts seed` loads the Belgian PCMN chart shipped with komptine. Conventions to keep in mind:
accumulated depreciation sits on `2x9` accounts (e.g. `2409`), class `28` holds financial fixed
assets, director remuneration goes to `6185`. Add the accounts you need with
`komptine accounts add CODE LABEL TYPE` (`asset`, `liability`, `equity`, `income`, `expense`).

## Checks

- `uv run compta <slug> accounts list` shows the chart.
- For companies, `uv run compta <slug> bnb status --year <year>` lists the identity fields still missing for the
  annual accounts; they are completed in steps 02 and 07.
- `decisions.md` records the legal form, the financial year and anything you inferred.

Next: [`02-prior-year.md`](02-prior-year.md).
