---
name: komptine-year-end
description: "Finish a Belgian company's year in komptine and hand it over: unpaid invoices, accruals and depreciation, the corporate-tax decisions komptine cannot derive, the BizTax fill sheet, the BNB annual accounts and the slips, then the dashboard's login link and one final message to the human. Use when the year is over and its books must be finished (clôture, jaarafsluiting, comptes annuels, jaarrekening, déclaration ISoc, vennootschapsbelasting), or when the human is to receive the dashboard."
---

# komptine-year-end — the year finished, and the link handed over

The method lives in `docs/playbook/07-year-end.md` and `docs/playbook/09-handover.md`. The tax
advice, between the two, is `komptine-tax-advice`.

Every file you write — the 275U, an export, a text for the annex — goes in the company's
workspace, `<workspace>` below: `~/komptine/<slug>/`, the folder `komptine setup` created. Never in the
komptine checkout: `uv run` runs there, and git would see the files.

## Finish the year (07)

1. **Complete it.**
   - Unpaid invoices at 31 December go on 400 / 440 with their documents linked:
     `uv run compta <slug> year-end book-unpaid --year <year> --username agent` (`year-end
     unpaid` lists them first). What it leaves, it lists with the reason and the way out.
   - Costs of the year paid next year are accrued, and deferrals go through `POST /accruals`.
   - Stock, provisions, customers unlikely to pay: `doctor` asks each question; record the
     human's answer (`year-end set-stock`, `set-provisions`, `write-down`) and komptine books
     it. `docs/playbook/07-year-end.md` gives each command. Never estimate a stock or decide a
     tax treatment yourself: ask. Books that already carry a provision need, with the first
     answer, the part of it taxed when it was booked (the last return's code 1009): ask for
     that return, never assume. Keep the provisions file in the workspace
     (`~/komptine/<slug>/provisions-<year>.json`), never in the komptine checkout. An entry
     booked from one of these answers is never deleted by hand: `year-end clear` withdraws it.
   - Check the depreciation (`uv run compta <slug> fa list`) and the payroll
     (`uv run compta <slug> wage status`).
2. **Record each corporate-tax decision komptine cannot derive**, with its legal basis, through its
   writer — never raw SQL. One that lowers the tax (the reduced rate, small-company status, the
   surcharge exemption, opening losses, gifts) is provisional until the human's yes at the
   handover: mark it in `decisions.md` (`AGENTS.md`, rule 3).
   - the reduced rate (art. 215 CIR92): `uv run compta <slug> biztax set-sme-rate --year <year>
     --applies --basis "<the conditions, on what facts>" --username agent` (or `--not-applies`);
   - the small company (art. 1:24 CSA): `uv run compta <slug> biztax set-small-company --year
     <year> --applies --basis "<which criteria, on what figures>" --username agent` (or
     `--not-applies`);
   - the advance payments made (Cadre X), quarter by quarter from their proofs (for a calendar
     year, paid by 10 April, 10 July, 10 October and 20 December; for another closing date, by
     the dates the tax page shows):
     `PUT /biztax/filing-data/X?year=<year>` with `{"va1": "…", "va2": "…", "va3": "…", "va4": "…"}`;
   - the art. 218 CIR92 surcharge rate of the year, as published for it (`design/biztax.md`):
     `uv run compta <slug> biztax set-va-majoration --year <year> --rate-pct <rate> --basis "<the
     published rate>" --username agent`. Without it komptine computes no surcharge and only warns:
     the provision, the fill sheet and the tax facts then leave it out. In a small company's first
     three periods (art. 218 §2), add `--exempt --exempt-basis "<the art. 1:24 CSA figures>"`;
   - a linked company (code 1871): `uv run compta <slug> biztax set-linked --year <year> --with
     <enterprise number> --basis "<the link, art. 1:20 CSA>" --username agent` (`--not-linked`
     when there is none);
   - a car benefit in kind (code 1206): `uv run compta <slug> biztax set-car-benefit --year <year>
     --atn <amount> --employer-pays-fuel --basis "<the pay slips>" --username agent`
     (`--employee-pays-fuel` when the employee bears the fuel);
   - the constitution date: `uv run compta <slug> biztax set-constitution-date YYYY-MM-DD --basis
     "<the deed, or the KBO>" --username agent`;
   - when the documents show them: certified gifts (`biztax set-liberalites`), the fiscal losses
     carried into the first exercise komptine keeps (`biztax set-opening-losses`), a barred loss
     deduction (`biztax set-loss-deduction`), an enrolled assessment (`biztax set-enrolled-tax`),
     the provision of a deposited year (`biztax set-filed-provision`), each unclassified acquisition's
     275U category (`fa set-category` with the invoice basis), and an asset's art. 75 verdict
     (`fa set-art75`) — `docs/playbook/07-year-end.md` gives each command whole.
3. `uv run compta <slug> export biztax-fill-sheet --year <year>`: resolve or report each blocker.
4. **Annual accounts.** Run `uv run compta <slug> bnb status --year <year>`, complete the identity
   and the directors (`uv run compta <slug> bnb identity`, `uv run compta <slug> bnb directors`),
   then `uv run compta <slug> bnb prepare --year <year> --schema <micro|abridged> --username agent`,
   the schema by the size criteria (playbook 07). An SNC/VOF or SComm/CommV that owes no
   deposit (art. 3:9 CSA) records that instead, with the limb that applies:
   `uv run compta <slug> bnb set-no-deposit --year <year> --ground <small|natural-persons>
   --basis "…" --username agent`. Its year end closes on the partners' approval, and the path
   is indicative (playbook 07).
5. **Slips:** `uv run compta <slug> export fiches --year <year> --reconcile-only` and
   `uv run compta <slug> export form-275u --year <year> --output <workspace>/275u-<year>.pdf`.
   The 281.50 reconciliation reads `603x`, `615x` and `618x` as fees, without `6185` (the
   director's remuneration, which goes on a 281.20). A payment is exempt only when it is
   linked to the invoice of a payee established in the EEA, so finish the matching first: a
   payment without its invoice goes on a slip. Amounts are excluding VAT (playbook 07).
6. **Checks:** `uv run compta <slug> audit` without errors, the balance sheet foots, the bank
   equals the statements at 31 December. The year-end entries changed the books the review (06)
   was marked on: look at what they added and mark 06 again. `uv run compta <slug> doctor` lists
   what is left.

## Hand it over (09)

- The advice page must exist first (`komptine-tax-advice`).
- `uv run compta <slug> serve`, in the background, prints a one-time login link. Give it to the
  human and never open it yourself: check `/health` instead. A new link:
  `uv run compta <slug> auth login-link admin`.
- One short message from the template of step 09: the link, the key figures, what you decided,
  what the human must confirm, every provisional call for their yes, the tax advice in two or
  three lines, and that nothing was filed.
  Then `uv run compta <slug> doctor done 09 --year <year> --note "…" --username agent`.

## Rules that never bend

- Never close the year and never file anything: the human approves the figures and files them,
  or their accountant does.
- A year already filed is not corrected in komptine: report what you found.
