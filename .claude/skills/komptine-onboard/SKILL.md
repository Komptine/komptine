---
name: komptine-onboard
description: "Bring a Belgian company into komptine, once: one intake round that asks the human for every document and answer, the local workspace with the company's identity and chart of accounts, then last year's filed accounts as comparatives and the 1 January opening balance. Use when someone wants to start keeping a company's books with komptine, set komptine up for a new company (nouvelle société, nieuwe vennootschap), or load last year's annual accounts (bilan d'ouverture, openingsbalans, comptes annuels de l'an dernier)."
---

# komptine-onboard — a new company, from the first question to the opening balance

The method lives in `docs/playbook/` (steps 00 to 02); this skill only tells you how to walk
through it. Read `AGENTS.md` and `docs/playbook/README.md` first.

## The three steps

| Step | File | Leave it only when |
|---|---|---|
| 00 | `docs/playbook/00-intake.md` | the human has answered the closed questions and shared the documents |
| 01 | `docs/playbook/01-setup.md` | the workspace exists, and `company show` lists nothing a later step does not fill |
| 02 | `docs/playbook/02-prior-year.md` | the 1 January balance sheet equals last year's filed one, rubric by rubric; in a first financial year, the constitution date is recorded |

## How

- **Ask once (00).** Closed questions through your question tool, then one plain message for the
  documents. Look up the public registry instead of asking. Count the documents: beyond 500, the
  human needs an API key (see `komptine-documents`).
- **Create the company (01).** Clone komptine anywhere but `~/komptine`, where the workspaces go. The
  intake's VAT answers choose one of two commands:
  - komptine prepares the returns of a quarterly filer from now on:
    `uv run komptine setup <slug> --company-name "…" --vat-number … --vat-regime quarterly
    --legal-form app|kap --vat-start <year>-Q<n>`, the first quarter komptine prepares being the
    one after the last return filed outside komptine (left out: the current quarter);
  - an accountant keeps filing the returns, or the company does not file quarterly:
    `uv run komptine setup <slug> --company-name "…" --vat-number … --vat-regime <regime>
    --legal-form app|kap --no-vat-filing`, and komptine only checks the returns. The regime is how
    the company files VAT today: `quarterly`, `monthly`, `mixed`, `franchise` or `exempt`.

  Without `--no-vat-filing`, komptine takes a quarterly filer's returns over, and the accountant's
  can no longer be imported. A company without a VAT number gives `--enterprise-number` and no
  VAT option. An SNC/VOF or SComm/CommV is set up by its name (`--legal-form SComm`,
  `--legal-form VOF`), never as plain `app`: the form is what lets its year end without a
  deposit, a path that is indicative (playbook 00 says when to stop instead). `setup` prints
  the mode it recorded; a re-run puts the mode back to what its
  options say, so give the same VAT options again. From then on, every command is
  `uv run compta <slug> <command>`, and `uv run compta <slug> doctor` gives each step's status and
  the next one. Complete the identity with `uv run compta <slug> company set …` and check it with
  `uv run compta <slug> company show`.
- **Start from last year (02).** Every file you write goes in the company's workspace,
  `<workspace>` below: `~/komptine/<slug>/`, the folder `setup` created and printed. Never in the
  komptine checkout: `uv run` runs there, and git would see the files. A company in its first
  financial year has no last year: record its constitution date and go on to step 03
  (`docs/playbook/02-prior-year.md`, « First financial year »). Otherwise:
  1. `uv run compta <slug> bnb import-prior <file>.xbrl --username agent --dry-run`, then without
     `--dry-run`.
  2. `uv run compta <slug> opening draft <file>.xbrl --output <workspace>/opening.csv
     --assumptions <workspace>/opening-assumptions.md`.
  3. Import the bank statements before you split the lump sums: a refund tells what a
     receivable was (`docs/playbook/03-bank.md`).
  4. `uv run compta <slug> opening load <workspace>/opening.csv --date <year>-01-01`, then check
     it with `uv run compta <slug> report balance-sheet --date <year>-01-01`.
  5. `uv run compta <slug> fa add …` for each asset of the depreciation table.

## Rules that never bend

- The human's documents stay where they are. Never copy them into the repository, and never put a
  company's data into git, GitHub or an issue.
- A company named after its director: never give its own entity the director's bare name as an
  alias, or the director's personal transfers would be attributed to the company.
- Log every choice in the workspace's `decisions.md` (format in `docs/playbook/README.md`).

Next: `komptine-books`, step 03.
