# Corporate Tax Return (BizTax / ISoc)

Rationale behind the BizTax (ISoc/VenB) computation and the close/filing lifecycle.

## Cadre I is derived from the P&L, not from posted appropriation

**Decision.** `compute_cadre_i()` derives the *result of the period* and the
*carried-forward result* (account 14) from the P&L at read time, not from the
movement of accounts 13xx/14 in the journal.

**Why.** komptine keeps class 6/7 open perpetually and never books an "affectation
du résultat" (result-appropriation) entry — there are no closing entries that
sweep the year's result into account 14. So if Cadre I read the *booked*
movement of 13/14, the result of the period would always be 0 and the return
would never tie to the income statement, whatever the P&L result.

**How.** The accumulated after-tax result is conserved across the results-equity
accounts (a euro of profit either stays in 14 or is moved to a reserve in 13):

```
total results-equity = OUV opening (13 + 14) + accumulated after-tax result
carried-forward (14) = total results-equity − booked reserves (13)
result of the period = this year's standalone P&L net result
```

- **Reserves (13xx)** are read straight from the books (`_booked_balance`: OUV
  opening + non-OUV movements through the date). The OUV entry, though dated on
  the first day of the opening year, is the *opening* balance, so it never
  counts as a movement within the first year.
- **Accumulated result** is the *sum of each fiscal year's standalone after-tax
  P&L* (`_accumulated_pnl`), not a single multi-year `profit_and_loss` call. The
  difference matters: `profit_and_loss` injects a synthetic corporate-tax
  provision (account 670) computed on the *cumulative* result over the queried
  range, which is non-additive and would wrongly grant multi-year loss carryback
  (Belgium allows carryforward only). Summing per-year results books each year's
  own tax provision, so the year-over-year increment equals `result_of_period`
  exactly and the Cadre I lines reconcile to the cent.

**Consequence.** Account 14 in the books only ever holds the OUV opening; the
carried-forward shown on the tax return is synthesised. The BNB annual-accounts
"affectation" presentation is derived the same way. A company that needs posted
14 balances (e.g. a statutory trial balance after appropriation) books a
separate, explicit OD entry — Cadre I does not assume one.

**When the appropriation IS booked on 69/79.**
Classes 69/79 are outside the result (`accounts.is_appropriation_account`,
`reports._appropriation_split`), so neither the result of the period nor the
ISoc base (`compute_fiscal_tax` reads `_pretax_pnl`) includes them: a dividend
(694) or a dotation to the reserves (692x) is taxed, never deducted. The
accumulated result adds only what the appropriation
moves out of or into 13/14 (`biztax._results_equity_flow`: 691 to the apport and
694–697 to a debt leave; 791 from the apport and 794 from the partners enter);
a dotation inside 13/14 reaches 13 through its booked counterpart, which the
formula already reads, so a D 6920 / C 130 counts once. A BNB-filed
exercise keeps its 69/79 postings in its result (`design/core-principles.md`).
Not modelled: the deduction of tantièmes (695) as directors' remuneration —
they stay in the base, the cautious side.

## Two-stage close: accounting close vs. filing

**Decision.** The *accounting close* (`year_snapshots` — freezes the books, see
core-principles) is separate from the *filed* status (`annual_filings`). Filing
itself has **two independent, sequential stages**: the BNB annual accounts are
filed first, then the ISoc/BizTax corporate tax return.

**Why.** A year is closed (books frozen) months before it is filed with the
authorities; conflating the two into one flag misrepresents where a year is in
its lifecycle. And the two submissions go to two authorities at different times:
the BNB annual accounts are deposited first, then the ISoc return is prepared
and filed weeks later. A single combined "filed" status forced both locks at
once — in practice the BizTax must stay open and editable after the annual
accounts are deposited, until it is itself filed. Filing is also a stronger
lock: once a return is filed, its manual data (`biztax_filing_data` /
`bnb_filing_data`) must not drift, and the books must not be silently reopened
underneath a submitted annual-accounts deposit.

**How.**
- `annual_filings` has one row per year. The BNB stage sets
  `bnb_filed_at`/`bnb_filed_by`/`bnb_reference` (creating the row); the BizTax
  stage sets `biztax_filed_at`/`biztax_filed_by`/`biztax_reference`. The year is
  "fully filed" (`is_year_filed`) only when both are set.
- **Stage 1 — BNB** (`mark_bnb_filed()`): requires the year to be **closed
  first**. Locks the BNB filing data (`bnb.save_filing_data` → `check_bnb_not_filed`)
  and blocks `reopen_year()`. Leaves BizTax data editable.
- **Stage 2 — BizTax** (`mark_biztax_filed()`): requires the BNB to be filed
  first. Locks the BizTax filing data (`save_biztax_filing_data` →
  `check_biztax_not_filed`). Does not affect the BNB lock.
- **Withdrawal is the reverse order.** `withdraw_biztax_filing()` clears the
  BizTax stage (the row stays). `withdraw_bnb_filing()` deletes the row but is
  blocked while the BizTax is still filed — withdraw the ISoc first. After the
  BNB filing is withdrawn the year can be reopened again, then refiled.
- Filing status carries no snapshot/history of its own (unlike `year_snapshots`):
  withdrawal simply clears/deletes. The accounting-close history remains the
  authoritative audit trail for the underlying figures.

## Cadre VI deduction categories

**Decision.** The `deduction_category` value `"none"` marks an asset as
excluded from the investment deduction. `compute_cadre_vi` claims nothing for
it but still reports it under `CadreVI.excluded_assets` (0-rate rows), so the
return detail shows what was deliberately not claimed — nothing is silently
dropped. A NULL category uses the ordinary rate for the computation. Cadre VI
keeps the category NULL so the 275U PDF requires a recorded category or an
explicit draft export.

**Why.** Belgian law excludes several asset classes from the déduction pour
investissement regardless of category: passenger cars (art. 75, 5° CIR92),
assets not used exclusively for the business, assets whose use is ceded to
third parties (art. 75, 2°–3°), assets not acquired *à l'état neuf* (art. 68),
and non-depreciable assets. Treating every non-void acquisition of the year as
qualifying would over-claim. Distinguishing `"none"` (deliberate exclusion) from
NULL (never reviewed) keeps the register auditable: a NULL asset acquired in
an open Cadre VI year is unfinished work; a `"none"` asset is a decision.

**Closed-year edit.** `deduction_category` is in `_NON_FINANCIAL_FIELDS`: it
touches no balance, depreciation charge or snapshot — only the read-time
Cadre VI — and the réclamation workflow specifically needs to reclassify
assets acquired in closed/filed years. Blocking it behind the closed-year
guard would make the register permanently wrong for those years.

## Retiring a filing section says what was there

`delete_biztax_filing_data(conn, year, section, *, username, reason)` removes generic
sections through the shared audited deletion path. Dedicated clear functions use the same path
with a mandatory username and reason; enrolled assessments remain clearable after filing. A BizTax dashboard form saved blank on a year with nothing
stored clears nothing and asks for no reason. It snapshots the removed payload
into the audit log under action `delete`, because a row that once fed a
computation must not vanish quietly even once it is inert. `VI_carryforward` is
such a row: the carryforward is derived lot by lot and the
stored row is read **only** as the first exercise's opening anchor
(`year <= _first_exercise_end_year(conn)`), so a row on any later year has no
effect.

It refuses the same sections `save_biztax_filing_data` refuses — the recorded
decisions with a dedicated writer and a mandatory basis. Dropping one of those is
a decision, not housekeeping, and it does not get a generic path.

## Every recorded decision has a CLI writer

**Context:** an agent that keeps books in local mode works from the command line, so a decision
only the API could write would be out of its reach.

**Decision:** `komptine biztax` has a `set-…` command for every recorded decision —
`set-sme-rate`, `set-va-majoration`, `set-enrolled-tax`, `set-loss-deduction`,
`set-opening-losses`, `set-liberalites` and `set-filed-provision`, beside `set-small-company`,
`set-linked`, `set-car-benefit` and `set-constitution-date` — and a `clear-…` for every one
whose section has a clear writer (all but `filed_provision`); `komptine fa clear-art75` calls
`fixed_assets.clear_deduction_verdict`. Each takes its mandatory basis
(for `set-enrolled-tax`, the assessment's reference) and `--username`, a clear its `--reason`,
and goes through the section's dedicated writer, so its guards are the API's. The writers that
leave the audit to their caller are audited by `biztax.record_decision`, with the old and the
new payload, as `record_small_company` is. `set-enrolled-tax` keeps what an update leaves out,
as `PUT /biztax/filing-data/enrolled_tax` does.

**A decision never restates a locked year.** The provision is computed at every reading, so a
decision recorded after the close would change the 670/450 of the closed year. Every writer
of `biztax_filing_data` and of the constitution date runs inside `locked_years.hold`
(`design/core-principles.md`). On a closed year the decision is refused until a superuser
reopens it. On a BNB-filed year it is refused until the provision of the deposit is recorded
(`set-filed-provision`): the year then keeps that figure and the difference goes to the first
exercise not filed. `filed_provision` states what the deposit carried, so the year it names
is not judged, and the others are. A decision that leaves every locked year as its snapshot
has it (the default made explicit, an enrolled assessment) is recorded as before. The same
holds for what else the provision reads: the vehicle register, an asset's deduction category
and art. 75 verdict, an account's income deduction, `is_sme`.

## The 275U refuses to file, never to compute

**Decision.** `form275u.compute_275u` always returns a figure; the *document*
is what gets withheld. `check_emittable` collects the reasons an exercise may
not be filed — an art. 75, 3° verdict still `a_verifier`, an unrecorded
`small_company`, an acquisition with no deduction category — and
`write_form275u_pdf` raises on them unless `force=True`, which emits a PROJET
with the reserves printed across its head.

**Why the asymmetry.** Blocking the computation would break the dashboard, the
Cadre VIII base and the 670 provision for the sake of a filing question, and
would tempt the next reader to bypass the check to get their numbers back.
Blocking only the emission puts the refusal exactly where the harm is: a filed
form carrying a figure nobody decided. `test_computation_is_never_blocked_only_
the_document` pins it.

**A refusal does not withhold the figures.** An exercise is blocked precisely while
it is being worked on, which is when its codes are most needed.
`GET /dashboard/form-275u?year` and `GET /dashboard/form-275u.xlsx?year` therefore
never refuse: they print the whole relevé and show `check_emittable`'s reasons
beside it (verbatim on the page, stamped on row 1 of every sheet in the
spreadsheet), and the page's PDF link becomes a `?force=1` PROJET link rather than
a deposit link that would answer 409. The three surfaces share `RECAP_LINES`,
`recap_rows` and `annex_assets`, so none of them can drift into printing a
different set of lines from the one that gets filed.

**One implementation of the buckets.** `investment_codes(cadre_vi, year)` is
pure — it reads a `CadreVI` and no database — and is used by *both* the printed
form and the BizTax fill sheet (`biztax_fillsheet`): both carry
8310/8330/8340/8370 and their splits. Two consumers of one function
cannot drift apart the way two copies of a rule do.

**Invariants raised on, not warned about:** `1437.1` must equal
`cadre_viii.investment_deduction`, and `8340 − 1437.1` must equal `8370`. A form
that disagrees with its own return on its own two pages is worse than no form.

**The declared investment value is the retained share**, not the acquisition
cost: with a partial art. 75 verdict, value × rate has to reproduce the
deduction, so the 275U declares `net_acquisition_cost × kept_fraction`.

**Each column is rounded once, as the form does.** The relevé
computes « En une fois » itself — the column's typed value × its rate — so the
deduction a column grants is `round(Σ cost × kept, 2) × rate`, rounded half up,
not the sum of amounts rounded asset by asset. The two can drift a cent apart
(the assets' rounded deductions summing one cent below the column's own value ×
10 %), which would have the filer type an 8382 the site's own 8340 contradicts.
`biztax._settle_column_rounding` hands the difference to the column's largest
deduction (the `expand_entry_vat` residual rule), so the per-asset rows, the
lots and 8315 all carry the declared figure. Lots are still never
reverse-derived from a total: they are *created* with it.

**Out of scope, stated rather than left blank:** the déduction étalée (code
8311, never elected — `SPREAD_NOTE`) and the variant for companies opting for
the R&D tax credit (codes 84xx / 1437.2).

⚠️ The structure and codes come from the official relevé of assessment year
2026, which renumbers the form — the reformed acquisitions have their own codes, see
« The 275U splits at the acquisition date 01.01.2025 » below. A later assessment
year must be checked against its own form before filing.

## `small_company` is art. 1:24 CSA — the third size test, and not the other two

**Decision.** A per-exercise recorded decision `small_company` in
`biztax_filing_data`, with a dedicated writer and a mandatory basis, gates the
**ordinary column** of the investment deduction. It is recorded through
`record_small_company` (audited, mandatory username), exposed as
`komptine biztax set-small-company` and `PUT /biztax/filing-data/small_company`. Art. 201 §1 1° reserves that
column to a *petite société*; §1 2° sets **0 %** for any other company. An
explicit `False` therefore closes the column in `resolve_deduction_rate`.

**Why recorded rather than computed.** The test is arithmetic on paper —
50 staff, turnover, balance-sheet total, more than one criterion exceeded — but
two of its inputs are not reliably in the books: the annual average workforce,
and the art. 1:24 §6 consolidation with related companies. A number komptine
cannot see is a decision, not a derivation.

**None means never assessed, and changes nothing.** The column stays open and
every figure is computed as claimed.
What None does buy is honesty at the point of filing: `CadreVI.small_company`
carries it, so the 275U writer can refuse to emit a return whose only column
rests on an unrecorded assumption. This is the same posture as `a_verifier` on
an art. 75 verdict — compute as claimed, refuse to *file* on an assumption.

⛔ **It is not `sme_rate`, and not art. 218 §2.** Three adjacent yes/no records
answer three different questions:

| Record | Article | What it gates |
|---|---|---|
| `small_company` | art. 1:24 CSA | the ordinary 275U column (0 % outside it) |
| `sme_rate` | art. 215 al. 3 | the reduced corporate rate — art. 1:24 **plus** the exclusions of al. 3, a director-remuneration floor among them |
| — | art. 218 §2 | the majoration exemption in the first three periods |

They diverge in practice: a company without payroll can fail the art. 215 floor
and still be a petite société (and a modest director's remuneration meets that
floor where it is at least the taxable income, Com.IR 215/50). Reading one off
another would close the ordinary column for a company entitled to it.

## Cadre VI applies art. 75, 3°: the deduction follows the use, per share

**Decision.** `compute_cadre_vi` resolves a per-asset **kept fraction** from
`fixed_asset_deduction_verdicts` and computes
`net_acquisition_cost × rate × kept_fraction`.

**Why it is a fraction and not a flag.** Art. 75, 3° refuses the deduction for
immobilisations whose right of use is ceded to another taxpayer, unless the
cessionary itself meets the conditions and uses the asset to produce bénéfices
ou profits — which a private person renting the asset does not. But an asset
used partly by the company keeps the deduction on its own share: e.g. a machine
the company uses half of the time and rents to a private person the other half.
A boolean cannot express that, and `deduction_category = 'none'` would give up
the company's own half as well.

**Four states, and `a_verifier` is one of them.** `ok` / `partiel` / `exclu`
resolve the asset; `a_verifier` is a first-class state for an asset that has
been looked at and not yet settled. It **computes as claimed**, so no figure
silently drops out of the return, and it surfaces through
`CadreVI.unresolved_assets` so the Cadre VI page can show it and the 275U
writer can refuse to emit over it. A *missing* row is different again: never
assessed, retained in full.

**The basis is mandatory.** A verdict turns on the facts of each asset's use, and a
retention rests on a stated ground, so
`set_deduction_verdict` refuses a blank one, and both writing and clearing are
audited.

**A wholly-ceded asset is reported, not dropped.** It moves to
`CadreVI.excluded_assets` carrying `gross_deduction_amount` — what it would
have claimed — so the return detail shows the arbitrage rather than a shorter
list. `CadreVI.art75_excluded_amount` totals what was given up.

**Capitalised repairs and maintenance leave Cadre VI** by `deduction_category =
'none'`, set through the audited `fixed_assets.set_deduction_category`: no asset
« acquise ou constituée à l'état neuf », art. 68 CIR92.

## Cadre VI rates: two columns, the better available one wins

**Decision.** The rates are two sourced tables and one resolver:

- `ORDINARY_DEDUCTION_RATES` — the 275U column *« immobilisations neuves
  directement liées à l'activité économique réellement exercée »* of a **petite
  société**: a flat 8 %, overridden to **25 %** for assets acquired between
  12.03.2020 and 31.12.2022 (the Corona boost, small companies and natural
  persons only), and **10 %** as the base deduction of the regime in force for
  assets acquired from 01.01.2025.
- `ENHANCED_DEDUCTION_RATES` — énergie / brevets / actifs numériques, **indexed
  per assessment year**, which is why they move 13,5 → 20,5 → 15,5 over the
  2022/2023/2024 income years while the flat 8 % never moves.
- `ENHANCED_DEDUCTION_RATES_NOT_SMALL` — the same columns for a company recorded as
  **not small**, from the regime of 01.01.2025: no basic deduction, so no 20 % for
  digital assets either (loi du 18.12.2025, art. 32: that rate is the small company's
  basic deduction, raised); thematic deduction 30 % up to assessment year 2026 and
  40 % from 2027, when the same law repeals the 30 % rule; technology deduction
  13,5 % like everyone. `small_company=None` (never assessed) keeps the small
  company's rates, and the 275U refuses to be emitted over the assumption.
- `resolve_deduction_rate(year, category, *, acquisition_date, attestation,
  small_company, size_rates)` returns `(rate, column)`.

**The two columns are alternatives, not a hierarchy.** An energy-saving asset
that also qualifies as an ordinary investment may be declared in either, so the
resolver takes the **better rate that is actually available**. In the Corona
years the attestation changes nothing, because 25 % ordinary already
beats 13,5 % energy; the later years turn on it entirely.

**Availability is a recorded fact, not an assumption.** The enhanced energy rate
requires a **regional attestation**, requested within three months of the close
of the exercise of acquisition (art. 69 CIR92; for assets acquired 01.01.2025 →
30.06.2026 a derogatory delay ran, itself capped at 30.06.2026). The deadline is
not extendable. `fixed_assets.deduction_attestation` records it;
NULL means the enhanced column is closed and the asset is declared in the
ordinary one. It is **never excluded** — it changes column, not eligibility.
`patent` and `digital` need no attestation.

⚠️ Unlike the other overlays in this schema, an **empty** `deduction_attestation`
is not neutral: a company holding no attestation sees its post-Corona energy
assets in the ordinary column.

**An unrecorded year raises.** `_rates_for_year` refuses a year absent from the
tables. A default set would attach a
plausible-looking percentage to a year nobody had checked, and that percentage
goes on a filed form. The per-exercise check costs nothing: the 275U tab of
Biztax prints the rate of each column.

**`CadreVIAsset.column`** carries where the rate came from, so the 275U can
declare the asset in the right column while `deduction_category` keeps
describing what the asset *is*. The two deliberately differ for an
unattested energy asset.

**The size condition**: the ordinary column is reserved to a
*petite société* at art. 1:24 CSA — a different test from the art. 215 al. 3
`sme_rate` decision already in `biztax_filing_data`, which adds the exclusions
of art. 215 al. 3, a remuneration floor among them. It is recorded as `small_company` (above).

## No accroissement d'impôt is modelled (art. 444 CIR92)

**Why.** Two reasons, in order of weight:

1. **It is not a declaration figure.** Art. 444 is a sanction the
   administration applies *when it enrols an assessment*. There is no line for
   it in the ISoc return or in BizTax. Carrying it in the tax due would present
   a penalty as part of the declaration.
2. **The rate is the administration's.** AR/CIR92 art. 225–228 fix 10 / 20 / 30 %
   (and 50–200 % with intent to evade) *by rank of infraction*, read off the
   taxpayer's record by the administration. A self-picked 10 % is a guess, and
   for a repeat offender a low one — successive infractions climb the scale,
   10 then 20 then 30 %. Under the loi-programme of
   18.07.2025 the increase is even *waived* for a first offence in good faith
   (good faith presumed), except where art. 351 taxation d'office applies.

The provision is computed from the books, the enrolled figures live in the
`enrolled_tax` register, and what is definitively borne crosses over as a booked
write-off overlay. A penalty belongs on that path, not inside the tax.

**The one effect on the declaration** is the art. 206/3 §1 prior-loss deduction
block, which is modelled explicitly and separately (« The prior-loss deduction
block » below) and recorded by hand with the `basis` read off the assessment.

**Consequence.** `FiscalTax.computed_total` *is* the tax, and the tax due of a
`TaxReturn` is `cadre_viii.tax_amount`.

## The 670/450 tax provision is the fiscal computation, not accounting × rate

**Decision.** The synthetic 670 P&L charge and derived 450 liability are
computed by `biztax.compute_fiscal_tax` — pre-tax result + non-tax DNA −
Cadre VI investment deduction − FISCAL loss carryforward (art. 206, within
the limit of art. 207 al. 5) at the SME/standard rates — not by applying a
rate to the accounting result.

**The loss limit follows its period.** Prior losses offset EUR 1,000,000 of
profit plus a share of the rest: 70 %, and 40 % for a taxable period that
started in 2023 (programme law of 26 December 2022, arts. 122 and 124;
`reports.loss_limit_rate`). Al. 6 keeps the limit off the losses of a small
company in its first four taxable periods: `biztax._loss_limit_lifted` reads
the year's art. 1:24 decision and the period counted from the recorded
constitution date, only when the limit would bite. Either fact missing, the
limit stands, `FiscalTax.losses_held_back` says how much it kept for later
years, and the return warns and names what to record.

**A return filed before these rules keeps its figures.**
`biztax.FISCAL_RULES_SINCE` dates the loss limit by period, its start-up
exception and the rates of a company that is not small:
`fiscal_rules_apply(conn, year)` is false for an exercise whose ISoc return
was filed before that day (`year_close.biztax_filed_calendar_years`).
Belgian statutory accounts have no deferred-tax layer: rubrique 450 is
*dettes fiscales estimées* and the 67 charge must be the best estimate of the
tax that will actually be enrolled (CNC avis 128/6 line). A rate applied to the
accounting result can understate the published 450 (DNA and fiscal-vs-accounting
loss divergence).

**Chicken-and-egg.** The provision depends on the fiscal computation, which
consumes the P&L. The taxable base is invariant to the provision size (the
provision is itself DNA — Cadre III adds it back), so the engine runs on the
pre-tax path only: `reports._pretax_pnl` (the only P&L it may call) and
`dna_report(include_tax_provision=False)` (never triggers a P&L). Prior
exercises are reached through strictly earlier end years — the recursion is
structurally terminating, memoized in the shared `_cache` dict every report
threads (`("pretax", from, to)`, `("dna", year, to, flag)`,
`("fiscal", year, end)` keys).

**`result_before_tax` is NOT BNB rubric 9903.** The subtotal the P&L surfaces
is the result before the *estimated provision*: real 67x postings (prior-year
tax supplements — `671` from a `tax_write_offs` overlay, a hand-booked `670`)
sit **above** it as ordinary expenses, and only the synthetic 670 lands in
`tax_provision`. BNB 9903 puts every 67x charge **below** the pre-tax line
(`9903 → 67/77 → 9904`), so the two differ by the period's real 67x total
whenever one exists. Both **net** results still agree (`9904 == net_result`), so the deposit and the
equity are unaffected.

⛔ **Never move real 67x below the line.** The engine computes
`base = result_before_tax + DNA`, and 671/670 are DNA at 0 % — excluded from
the subtotal, the add-back would double-count and overstate the base by the
whole 67x charge. The visible derivation on the P&L page reconciles precisely
because they are included (with a real 67x charge it foots to `0,00`). The
pages therefore carry an exact label — *Result before tax provision* — and not
rubric 9903, a figure the deposited accounts carry on another basis
(`pnl.html`, `pnl_by_year.html`, `excel.py`, `cli.py`).

**Exercise attribution.** An exercise's tax lands on its END calendar year
(`pnl_year_groups` long first exercises merge into one exercise; the stub
year shows no 670). `fiscal_details_for_range` injects an exercise only when
the range covers its final year from January 1st — a mid-year slice (Jul–Dec
P&L) carries no annual tax; a from-January range truncated mid-year keeps
the open-year running estimate. `PnlReport.tax_details` exposes the full
per-exercise derivation; the balance sheet's derived 450 carries per-year
subrows tagged computed vs enrolled.

**Enrolled assessments are NOT an input here.** `biztax_filing_data` section
`"enrolled_tax"` (`{amount, reference, note}`) records an
avertissement-extrait de rôle, but it is a **register only** — no report
consumes it, and `compute_fiscal_tax` must never read it. See the dedicated
section below for why. It stays exempt from the BizTax filed
lock (the lock freezes what the company DECLARED; the AER records what the
administration assessed, which arrives after — or without — a filing);
`save_biztax_filing_data` refuses the section, `save_enrolled_tax` is the
only writer, every change is audit-logged.

**Prepayments/withholdings** (Cadres X/XI) remain liability presentation
only, never a reduction of the 670 charge. The art. 218 majoration for
insufficient versements anticipés is added where the accounts are formed, not in
the engine (its own section below).

## An enrolled assessment feeds nothing — not the declaration, not the accounts

**The questions.** (a) Should an avertissement-extrait de rôle influence the
BizTax computation — the taxable base, the loss chain, the tax due?
(b) Should it drive the 670/450 provision carried in the published accounts?

**Answer to both: no. There is no link between komptine's computation and the
AER, in either direction.**

*(a) The declaration.* What komptine computes is what the company files; the enrolled amount
is what the SPF assessed. They are two facts about the same year and they are
allowed to disagree — a disagreement is precisely what a réclamation (art.
366/371 CIR92) or a dégrèvement d'office (art. 376) is about. Folding the
enrolled figure into the computation would erase the very delta a réclamation is
about, and would replace the company's own computation by the assessment, a taxation
d'office on a presumed base included.

*(b) The accounts.* Statutory accounts must carry the tax arising from the
exercise's **actual result**. A taxation d'office established on a forfait
base (art. 342 §4 CIR92) is evidence of *what the administration assessed*, not
of that obligation. Recognising it as the year's tax charge would restate the
exercise to a number its own books never produced.

**What crosses over, and how.** Only money **definitively borne**, and only
as an *overlay*: where the réclamation window has lapsed by law, the excess
(enrolled − computed, sized on what was actually borne after any restitution)
is recognised as a **booked write-off** in the year forclusion bites — never
by rewriting the assessed year. The computed figure stays intact and visible
underneath; the two remain distinguishable forever. The dependency is
one-way and terminal: AER → overlay size, and nothing further. Trigger is a
legal fact (forclusion), not a bookkeeping state — a BNB-filed year whose
window is still open carries no charge, an unfiled year whose window lapsed
does.

**Consequences in code.**
- `FiscalTax` carries no `provision`/`source`/`enrolled_*` fields; consumers
  read `computed_total`. `compute_fiscal_tax` does not import
  `load_enrolled_tax` — `test_fiscal_tax_never_reads_the_enrolled_register`
  monkeypatches it to raise, so re-introducing the coupling fails CI.
- The 450 per-year subrows are always "Impôt estimé {yr}"; the P&L, the
  by-year matrix and the Excel export carry no enrolled variant.
- Keying an AER moves no figure of a filed year's read-time accounts, so the
  frozen snapshot stays equal to the filed return by construction.
- Art. 206/3 §1 CIR92's loss-deduction block is modelled as an **explicit
  per-year flag the company sets** — never by reading an assessment.
  The loss pool stays as komptine computes it: what a forclos assessment did to
  *its* pool never feeds it, and any divergence with the administration's
  view surfaces through the overlay instead. See the dedicated section below.

**UI.** `GET /dashboard/enrolled-tax` ("Impôts enrôlés (SPF)") is the AER
register: one row per fiscal exercise showing computed, enrolled and the
delta, read side by side without either driving the other, plus an editing
panel per exercise. The BizTax page keeps a read-only provision line —
always the computed figure, labelled *calculée* — visually detached from the
cadres and linking to the register.

**Writers.** `save_enrolled_tax` / `clear_enrolled_tax` are the
only, filed-lock-exempt, audit-logged writers; `PUT /biztax/filing-data/enrolled_tax`
(API) and `POST /dashboard/enrolled-tax` use them. The generic
`POST /dashboard/biztax/filing/{section}` route edits only the sections its forms
post (IV, V, VI_carryforward, IX, X, XI) and refuses any other with a 400, storing
nothing, and `save_biztax_filing_data` refuses a dedicated section in any
spelling (`enrolled-tax` like `enrolled_tax`).

**The API write MERGES, the form write replaces**. The writer
rebuilds the stored payload from its arguments, so a caller that passes only
`amount`/`reference`/`note` would erase `dispatch_date`/`contested`/
`borne_amount` — `aer_status` would fall back to `unknown` and
the write-off would leave "à acter". The dashboard form is safe by construction (it
posts all six fields every time); an API client legitimately
PUTs a single corrected figure. So `PUT /biztax/filing-data/enrolled_tax`
merges over the registered entry: **an absent key keeps its current value, an
explicit `null`/`""` clears an optional one**, and `amount`/`reference` are
mandatory only when no entry exists yet. Merge-on-absence rather than
require-the-full-payload because a register of assessment facts must never
lose a fact through an unrelated update — and clearing one stays possible,
just deliberate.

**Forclusion is computed, not eyeballed.** The register stores the AER's
`dispatch_date` (date d'envoi — the letter's own date), and
`reclamation_deadline()` applies art. 371 CIR92: **one year from the third
working day following dispatch**. It is emphatically *not* the date
d'exécutoire du rôle, which is typically a few days earlier (e.g. exécutoire
03.03.2000, dispatched Tuesday 07.03.2000 → third working day 10.03.2000 →
deadline 10.03.2001).
Belgian public holidays are deliberately not modelled — skipping them would
push the deadline later, so ignoring them keeps the computed date
conservative. Assessments enrolled before 01.01.2023 had a six-month delay
(law of 20.11.2022); those are long forclos, so only the one-year rule is
implemented.

`aer_status()` returns `none` / `unknown` (registered without a dispatch
date — never silently treated as lapsed) / `contested` (a réclamation is
introduced, which suspends forclusion indefinitely) / `open` / `lapsed`.
`write_off_due()` returns the overlay only for `lapsed`, sized as
(`borne_amount` or `amount`) − `total_with_majoration` and never negative: an
assessment *below* the computed tax is not a charge to book.
The liability netted off is the **full recognized one** — ISoc *plus* the
art. 218 majoration — because that is what the 670/450 provision carries. Sizing
against the bare ISoc would charge the exercise's majoration twice
(once in the provision, once in 671) and leave a phantom 450 that
no 412 movement ever nets.
`borne_amount` exists because the face value can overstate what was borne —
part of an enrolled amount can be restituted later.

**Booking the write-off.** The overlay is a **register-linked
posting**, never a hand-typed OD: nothing would tie a hand-keyed write-off to the
article that caused it, nothing would stop it being booked twice, and the page
would keep advertising a write-off "due" that is already posted.
`tax_write_offs` follows the `accruals` pattern: the row owns
the OD entry it created (`entry_id`), they are created and deleted together,
and the sizing figures (enrolled, borne, computed) are frozen at posting time
so a later register edit cannot silently disagree with the booked entry.
`biztax.post_tax_write_off` recomputes `write_off_due()` from the register
and the fiscal engine — it never trusts a passed amount — and refuses a
non-lapsed AER, a second booking for the same year, an empty basis/username,
and a year where nothing is due. The three-state answer on the page (none /
due-not-booked / booked → entry link) is what makes double-booking visibly
impossible; the entry's own detail page links back to the register.

Two choices worth recording:

- **The legs are 671 debit / 412 credit.** 671 (*Impôts belges sur le
  résultat — suppléments*) is exactly what the excess is. It is **DNA at
  0 %** (art. 198 §1 1er CIR92), with its own row in `DNA_INCOME_DEDUCTIBILITY`:
  the DNA add-back is what makes the fiscal base invariant to the posting. The
  credit goes to **412**, not 450: books commonly put every SPF ISoc cash
  movement on 412 (payments debit, restitutions credit), so the write-off nets the definitively-lost excess off the
  same account and the residual 412 balance stays interpretable as "paid,
  still creditable against the computed liability". An enrolled excess never
  paid shows up as a *net credit* on 412 — a payable by presentation —
  rather than a posted 450, keeping the derived 450 purely the computed
  provision and all enrolled-article cash truth on one account.
- **The charge lands in the forclusion year** (`booked_year` default, the
  entry dated the forclusion day itself): that is when the loss became
  definitive and irrecoverable — the prudence trigger *and* the art. 49
  annualité placement: booked
  earlier, the charge is rejectable in the early year while absent from the
  right one. An explicit `booked_year` override books at 31/12 of that year
  instead, for the day a réclamation decision lands in a different exercise.

**Not modelled.** A `resolved` state for a réclamation that has been decided.

## The prior-loss deduction block is an explicit per-year flag, never derived

**The rule.** Art. **206/3 §1 CIR92** (ex art. 207, al. 7, introduced by the
loi du 25.12.2017 and renumbered by the loi du 21.01.2022):

> « Du résultat déterminé conformément à l'article 206/2, sont déduits les
> éléments sur lesquels **aucune des déductions déterminées aux articles 199 à
> 206, 536 et 543**, ou compensation avec la perte de la période imposable ne
> peuvent être opérées : […] la partie du résultat qui fait l'objet d'une
> rectification de la déclaration visée à l'article 346 ou d'une imposition
> d'office visée à l'article 351 pour laquelle des **accroissements d'un
> pourcentage égal ou supérieur à 10 p.c.** visés à l'article 444 sont
> effectivement appliqués. »

The mechanism is a **carve-out, not a list of barred deductions**: the
sterilised portion is *removed from the result* at art. 206/3, which sits
**before** the deduction cascade (206/1 ventilation → 206/2 maritime forfait →
206/3 carve-out → 207 order of deductions), so nothing remains for any
deduction to apply to. The range covers every deduction komptine models —
**art. 199–200 libéralités, art. 201 déduction pour investissement, art. 206
pertes antérieures** — with no current-year / carried-forward distinction.
536 and 543 are named separately precisely because those transitional
carryforward stocks sit *outside* 199–206. The only textual exception is
art. 205 §2, which komptine does not model.

⛔ **Never restate this perimeter as "prior-loss carryforward, DRD
carryforward, investment-deduction carryforward, DCR".** That is the contents
of the art. **207 §5 corbeille** — the €1 M + 70 % basket limitation, a
different rule which *does* operate on carried-forward items.

The carve-out applies wherever an accroissement of 10 % or more is effectively
applied, which a late-filed return can bring. Its constitutionality — and the administration's discretion to
waive the accroissement on a first good-faith offence, which lifts the block
with it — was upheld by the Cour constitutionnelle, arrêt n° 90/2025 of
19.06.2025.

**Perimeter implemented.** Two distinct questions hide here: which *portion* of
the result is sterilised, and which *deductions* are barred on it.

*Portion.* For a **full** taxation d'office of a non-filed year — the only case
komptine flags — that portion is the whole result, and komptine implements
exactly that. komptine deliberately does **not** model a partial block on a
supplement, because it holds no notion of "the rectified part" of a result it
computed itself; a year where only a supplement is concerned must not be
flagged.

*Deductions.* **All of them**, matching the rule above. `compute_fiscal_tax`
reads the flag **first**, before any deduction is applied: a blocked exercise
takes no libéralités (art. 199–200) and no investment deduction (art. 201), so
`fiscal_result == profit_plus_dna` and the whole sterilised result is taxed.
The art. 201 leg lives in `compute_cadre_vi` rather than in the engine alone,
so the engine, the Cadre VI display and the fill sheet's 1437 / 275U can
never disagree (`compute_tax_return` cross-checks them and would warn).

**Barred, never destroyed.** `carryforward_out` keeps the full
`total_available` with `deduction_used = 0`, exactly as
`remaining_fiscal_losses` already behaves — so the block *enlarges* every later
exercise's investment-deduction pool, just as it does the loss pool. A
libéralité is the exception and is simply **lost**: art. 199–200 carries no
carryforward.

**Decision: explicit flag, not a derivation.** Stored in `biztax_filing_data`
section `"loss_deduction"` (`{blocked, basis, reference, note}`), read by
`load_loss_deduction_block`, written by `save_loss_deduction_block` /
`clear_loss_deduction_block` (both filed-lock-guarded — this is a statement
about the declaration the company files, unlike `enrolled_tax`). No row means **not
blocked**.

It is deliberately hand-set rather than derived from anything:

- komptine models no accroissement (see above), so
  there is no rate to derive it from, and the block turns on an accroissement
  being **effectively applied**, a
  fact that only the assessment can establish;
- an accroissement can be below 10 % (no block), and a spontaneous late filing
  can carry none at all;
- if a réclamation or a good-faith waiver drops the accroissement, the block
  lifts — that must be a deliberate edit, with a `basis` recorded, not a
  silent side effect of another field.

Blocking without a `basis` raises, on write and on read: a block moves the
taxable base, and a block with no stated ground is indistinguishable from an
accident.

**No coupling to the AER.** Setting the flag is the company's legal
reading of its own declaration for that exercise. `compute_fiscal_tax` does not
read `enrolled_tax` here any more than anywhere else: an assessment's own
treatment of the loss pool never feeds komptine's, and where a réclamation window
has lapsed the money definitively borne crosses over as a booked write-off
overlay, not as a rewritten loss chain. The AER is merely the *evidence* one
consults when deciding to tick the box.

**Mechanics.** In `compute_fiscal_tax`, a blocked exercise sets
`taxable_base = fiscal_result`, `losses_consumed = ZERO`, and carries the
opening pool forward untouched. The block bars *deduction*, never loss
*creation*: a negative fiscal result still feeds the pool. Because the loss
chain is a memoized recursion over prior exercises, a block in year N enlarges
the opening pool of N+1, N+2, … automatically. `FiscalTax` exposes
`loss_deduction_blocked` / `loss_block_basis` / `loss_block_reference`;
Cadre VII and Cadre VIII are views over it, so the fill sheet's 1436 and 1723
(both `losses_consumed`) fall to zero on their own while 1721/1730 keep
declaring the preserved stock. The dashboard shows a red *déduction bloquée* badge on
the Cadre VII header, on the Cadre VII summary row, and an explanatory note
with the basis and reference; the tickbox posts to
`POST /dashboard/biztax/filing/loss-deduction` (registered before the generic
`{section}` route, which refuses the section), and `PUT
/biztax/filing-data/loss_deduction` is the API equivalent. Both are
audit-logged.

## The first exercise's opening loss stock is declarable, not only derived

`compute_fiscal_tax` anchors the FIRST komptine exercise's opening fiscal losses on
the OUV-141 *accounting* balance, read by prefix. That is an
approximation: the fiscal stock carried out of the pre-komptine years equals the
accounting carryforward **minus their DNA**, and komptine has no pre-komptine journal
to derive those from. The gap is real whenever the last return filed before
komptine declared DNA: its **code 1730 « perte à reporter »** sits exactly that much
below the accounting carryforward the books carry. The next return must chain
from the figure *the administration's own database holds*, or the opening stock
reads as if the difference appeared from nowhere.

The `opening_losses` filing-data section records that declared figure:
`{amount, basis, note?}`, mandatory `basis` naming the filed declaration,
validated on write AND on read (a silently-wrong row would move the whole pool
through the recursion). `save_opening_fiscal_losses` additionally **refuses any
year other than the first komptine exercise's end year** — the recursion only reads
the section in its `len(exercises) == 1` branch, so a record keyed elsewhere
would be stored and silently ignored, the exact failure mode the dedicated
writers exist to prevent. **No row = the OUV-141 anchor.**

This is deliberately NOT derived from a parse of the filed PDF: the figure is a
single number from a document komptine does not hold, stated once with its basis —
the `loss_deduction`/`sme_rate`/`liberalites` recorded-decision pattern.

## The majoration for insufficient advance payments (art. 218 CIR92)

**Decision.** komptine computes the *majoration pour absence ou insuffisance de
versements anticipés* (art. 218 CIR92) as the computed consequence of Cadre X,
with the rate stored **per company and per year** and the art. 218 §2
first-three-periods exemption guarded by a derived window.

**Why this and not the accroissement.** The two look alike and are opposites:

| | Majoration VA (art. 218) | Accroissement (art. 444) |
|---|---|---|
| Where in the code | tax-calculation title | penalties title |
| Nature | supplement *to the tax* | sanction |
| Trigger | no/insufficient prepayment | non-filing or incorrect return |
| Rate | fixed and published *before* the income year | administration's rank-of-infraction scale |
| Computed by | **the filer, from the filer's own figures** | the administration, at enrolment |

The majoration is as much the filer's to compute as the art. 215 reduced rate is,
and it is knowable before year-end: it is a tax figure the company can still act
on.

**Formula.** `majoration = max(0, ISoc × rate − Σ VAᵢ × rateᵢ)`. The reference
base rate is `rate / 2.25`; art. 159 credits VA1…VA4 at 3 / 2.5 / 2 / 1.5 times
it, whose average is exactly 2.25 — four equal, timely payments neutralise the
majoration to the cent, which is the mechanism's design. Art. 218 §1 al. 2
disapplies art. 160 (the 90 % cap) and art. 165 (the 106 % uplift) to
companies, so there is nothing further in the chain.

**Perimeter.** The base is `FiscalTax.computed_total` — the art. 215–217 tax.
It deliberately excludes the Cadre IX cotisation distincte and ignores the
Cadre XI imputable withholdings: both are manual sections, and guessing their
interaction would be worse than stating the perimeter. That tax is the base
an assessment charges the rate on.

**The rate is read, never inferred.** It is a national parameter of the
accounting year (6,75 % for 2021–2023, **9 % for 2024**, 6,75 % for 2025–2026)
but it lives in `biztax_filing_data` section `va_majoration`
(`{rate_pct, basis, exempt, exempt_basis, note}`), not in a code table. A
long or shifted exercise, or a rate correction, is then a data change. **No row
= no majoration computed**, with a warning on the return whenever tax is
actually due, so a missing rate can never be mistaken for a zero one.

**Art. 218 §2 — the exemption, and the trap.** No majoration is due on the
**three first accounting periods from the constitution**, for a company that is
*petite* under art. 1:24 §§1–6 CSA. That test must **never** be gated on
`is_sme` / section `sme_rate`: those encode art. 215 al. 3, which adds a
remuneration floor and a participation test, among other exclusions. A company
that flunks art. 215 is still exempt from the majoration in its first three
periods; sharing the flag would silently deny the exemption.

The two halves of art. 218 §2 are modelled where each belongs:

- the **period count** is mechanical and derived —
  `art218_exemption_window()` counts komptine's own fiscal exercises from the one
  containing `company_info.constitution_date` (a `pnl_year_groups` long first
  exercise is ONE accounting period, which is what the article counts);
- the **art. 1:24 size condition** is a judgement nothing in the books
  establishes, so it is stated by hand in `exempt_basis`.

`save_va_majoration` **refuses** an exemption outside the derived window, or
with no constitution date on file: in the fourth period, a hand-set flag copied
forward would make a real liability vanish without a word.

`constitution_date` is a first-class `company_info` key rather than a reading of
the BNB identification: that section's `deposit_date` is "the deposit of the
constitutive act **or of the most recent act amending the statutes**", so it is
the constitution date only for a company that never amended them.

When the exact date is not to hand but is known to lie long before the books,
`company_info.constituted_before` records an **upper bound** instead
(`save_constituted_before`, audited with its basis; CLI `komptine biztax
set-constituted-before`). A bound on or before the first booked exercise
answers every first-periods question the exact date would — the window
reports `predates_books=True`, and the fill sheet answers code 1496 « Non » —
without inventing a date; a bound inside the books decides nothing. The exact
`constitution_date` wins, and `save_constitution_date` removes the bound when it records one.

**Out of `computed_total`, but IN the provision.** The two are different
questions and they get different answers.

`FiscalTax.computed_total` stays the art. 215–217 tax that Cadre VIII
*declares*: the majoration is not a declared figure and has no code on the
275.1, so folding it in there would misstate the
declaration and the taxable base.

The **accounts** are another matter. The synthetic 670 charge and derived 450
carry `total_with_majoration` — ISoc + majoration. At the
balance-sheet date every VA deadline has passed and nothing was paid, so the
majoration is certain and determinable rather than contingent; rubric 450 is
*dettes fiscales estimées* and the charge must be the
best estimate of what will **actually be enrolled**. Leaving a
knowable component out would understate the debt. Booking a majoration in the year
it is enrolled, as an accessory crystallising at assessment, is rejected: the
triggering fact, no VA during the exercise, is complete at 31/12.

The addition happens in `reports.profit_and_loss`, where the accounts are
formed, never in the engine. Three consequences worth stating:

- **No recursion.** The engine consumes `dna_report(include_tax_provision=False)`,
  so a bigger provision cannot feed back into the base. Taxable base and tax
  are untouched — asserted by
  `test_provisioning_the_majoration_does_not_move_the_taxable_base`.
- **The declaration still ties.** Cadre I's result of the period falls by the
  majoration and Cadre III adds exactly it back (670 is 100 % DNA, art. 198 §1
  1° covering the ISoc and its accessories), so `base_from_cadres` is
  unchanged and no drift warning fires. On the fill sheet 1080 falls and 1201
  rises by the majoration; 1410 and the base 1460 do not move, and no code
  carries the majoration itself.
- **The 450 detail splits** into `Impôt estimé {yr}` and `Majoration VA {yr}`
  (`PnlReport.tax_majoration` carries the second): both are owed and both are
  enrolled, but they arise from different facts, so a reader must be able to
  tell them apart.

⚠️ Do **not** also book it to `671` as a real entry: the provision already carries
it, and the exercise would be charged twice. The line between the two: the
majoration is the exercise's own tax, computed from its own figures → provision;
the write-off is a later exercise's definitive, cash-closed excess over that
computation → booked entry.

## The SME reduced rate is a per-year decision, and the return shows the rate it used

Art. 215 al. 3 CIR92 grants 20 % on the first €100.000 to a *petite société*
that none of its exclusions reaches: participations above 50 % of the revalued
paid-up capital and reserves (1°), half or more of the shares held by companies
(2°), no director paid the minimum (4°: €45.000 up to assessment year 2026; from
2027 a base of €25.000 indexed with art. 178 §3 al. 1, 2°, €51.000 for 2027 —
or the taxable result where it is lower), and from 2027 flat-rate benefits in
kind above 20 % of the directors' total remuneration (5°, art. 2 §1, 25°; law
of 15 July 2026). The remuneration test applies from the fifth taxable period.
The dividend test of the former 3° (13 % of the paid-up capital) was repealed
from assessment year 2019 (law of 25 December 2017, art. 54, 2°).
Those conditions are assessed **per taxable period** and most of their inputs (shareholding, group structure) are nowhere in the books, so the
decision is *recorded*, not computed: `biztax_filing_data` section `sme_rate`
(`{applies, basis, note}`), with **no row falling back** to the company-wide
`company_info.is_sme` flag.

Two consequences:

- **One resolution, read everywhere.** `compute_fiscal_tax` resolves
  `load_sme_rate(year)` and computes the tax at that rate; `compute_tax_return`
  reads `fiscal.is_sme`, never the company-wide flag again. Read
  twice, Cadre VIII could display *is_sme = False* next to a `tax_amount` computed
  at 20 % and skip the art. 215 al. 3, 4° remuneration check that
  the reduced rate depends on.
- **A section that decides a rate needs a protected writer.**
  `save_biztax_filing_data` refuses `sme_rate`, as it refuses
  `enrolled_tax` / `loss_deduction` / `va_majoration`. `save_sme_rate` (mandatory
  basis, filed lock) is the only way in, exposed as
  `PUT /biztax/filing-data/sme_rate` and
  `POST /dashboard/biztax/filing/sme-rate`, both audit-logged. The
  stored flag is parsed with `strict_flag`, not `truthy_flag`: an
  unrecognised value (`"maybe"`) raises rather than defaulting to the standard rate.

## The libéralités deduction is a recorded decision anchored to the attest

A certified gift (attest 281.71, art. 145/33 §1, al. 2 CIR92) is booked to
`6491 Dons déductibles` and added back as DNA at 0 % — the charge is never
deductible as a charge. What art. 199–200 CIR92 grant instead is a separate
*deduction* on the return, capped at 5 % of the fiscal result and €500,000 per
period. Two design points follow:

- **Recorded, not derived.** The deduction exists only while the company holds
  the attest; the 6491 balance proves the booking, not the certificate. So the
  claim is `biztax_filing_data` section `liberalites` (`{amount, basis, note?}`)
  with a mandatory `basis` naming the attest — the `sme_rate`/`loss_deduction`
  pattern: dedicated filed-lock-guarded writers `save_liberalites` /
  `clear_liberalites`, the generic section save refuses it, `load_liberalites`
  raises on a stored row without basis. No row = no deduction. The asymmetric
  guard: a 6491 balance with
  *no* record raises a return warning (an unclaimed deduction is surfaced), but
  a record is never invented from the balance.

- **The caps live in the engine, the record stays certified-gross.** The stored
  amount is the attest total; `compute_fiscal_tax` applies
  `min(amount, 5 % × fiscal result before the deduction, €500k)` at read time,
  so the record cannot go stale when the base moves. The deduction is applied
  **before** Cadre VI and the loss carryforward (art. 207 order of operations —
  the éléments non imposables come first), and `compute_tax_return` passes the
  same reduced base to its own Cadre VI recomputation so the two cannot drift.
  On a non-positive base the deduction is zero — it can never create or deepen
  a loss.

The pièce side: the donation's bank transaction should carry the attest PDF as
its supporting document (the payment to the association ← its attest 281.71),
so the payment is documented independently of the fiscal claim.

## The computation PDF shows what the declaration shows

`komptine.biztax_pdf` renders the ISoc computation for the tax administration: one
French-only PDF per fiscal exercise, from the same `compute_tax_return` objects the
dashboard renders, so the document can never disagree with the BizTax page. Its
presentation is a declaration's:

- **The figures of the declaration.** The PDF states the cadres and their amounts.
  The dashboard's working notes (the « déduction bloquée » pill, the recorded
  bases, the engine's warnings, the AER register, the « versement qui
  l'annulerait » planning figures) are not part of a declaration and stay on the
  dashboard. A blocked exercise prints « Pertes antérieures déduites : 0,00 »,
  as declared, with the stock carried forward unchanged. The computed lines carry
  no statute reference, the VA lines no credit rate, and the PDF no generation
  date, only the exercise it computes. Manual cadres keep the reference that
  identifies the declared field
  (art. 219…, the libéralités art. 199-200). Rendered text carries short dashes only
  (em/en dashes and the U+2212 minus normalise to "-"). `tests/test_biztax_pdf.py`
  pins the content.

- **The full liability, not just the declared tax.** Cadre X renders the VA
  quarters and the art. 218 majoration computation, and the récapitulatif ends
  on `total_with_majoration` — because that is what the 450 provision on the
  balance sheet carries, so the document's bottom line ties to the deposited
  accounts.

- **It refuses rather than print a wrong document.** The writer raises on an
  incomplete company identity; a failed Cadre I ↔
  P&L cross-check (the PDF would contradict the deposited annual accounts);
  tax due with no art. 218 rate recorded (the total dû would be
  understated without a word). Manual-cadre junk values also refuse, naming section
  and key.

- **Superuser only.** Empty
  manual cadres are omitted rather than printed at zero — the document states
  what is declared, not the shape of the data entry.

## The investment-deduction carryforward is derived, lot by lot

**Decision.** Each year's stock is computed from the books. The stored
`VI_carryforward` row is only the **first exercise's opening anchor** (the
`opening_losses` pattern: a recursion needs a starting point).

**Why.** A hand-entered row per year goes stale as soon as anything that forms the
deduction changes — a rate, an art. 75 verdict, an art. 206/3 §1 block that leaves a
year's whole deduction unused — and nothing recomputes it.

**The chain may consume only PRE-TAX inputs.** `cadre_vi_budget` reads
`_pretax_pnl`, `dna_report(include_tax_provision=False)` and the recorded
decisions — never `profit_and_loss`, never the provision, never anything
derived from them. `carryforward_stock` re-entering
`compute_fiscal_tax` is therefore **impossible**, not defended against by a shared
cache, and each year depends only on strictly earlier ones.
`cadre_vi_budget` is **shared with** `compute_fiscal_tax`
rather than duplicated, so the chain cannot deduct stock the engine already
consumed.

**⛔ Expiry is a property of (regime, acquisition date), NEVER of the 275U
column.**

| regime | expires after |
|---|---|
| `corona` (25 %) | art. 201 §1 al. 5: origin + 2 for acquisitions 01.01.2019 → 31.12.2021, else origin + 1 |
| `digital20` | al. 5: origin + 1 — but **None from 01.01.2025**: al. 5 is abrogated for those acquisitions (L 12.05.2024), and the 20 % there is the 10 % base « majoré de 10 points », a different thing wearing the same percentage |
| `ordinary` acquired **before 01.01.2025** | origin + 1 — the small company's ordinary column, **former art. 201 §1 al. 3** |
| `ordinary` acquired from 01.01.2025 (the 10 % *déduction de base*) | None — al. 3 abrogated (art. 32, 5°, L 18.12.2025) |
| `enhanced` | None — art. 72: reported on the périodes imposables « **suivantes** », plural, no term |

**The ordinary clock comes from the form's own explanations.** The official EI 2026
explanations to the 275U state that the
ordinary deduction of a small company for assets acquired before 01.01.2025
« ne peut faire l'objet que d'un report à la période imposable suivante »
(former art. 201 §1 al. 3), and of 8324 « la partie de ce montant non utilisée
lors de la présente période imposable ne peut plus être reportée » — which is
why the relevé has *previous-period* buckets at all. The art. 72
« suivantes » alone reads as no term: read the form's explanations, not only the
article, before deciding a clock. `column` is the
**declaration** axis; `regime` + acquisition date carry the clock.

**The 275U splits at the acquisition date 01.01.2025 from EI 2026.** The EI
2026 relevé declares the reformed acquisitions on their own codes — 8315
(deduction of the period), 8333 (spread), 8350 = 8351 navires + 8352 autres
(carried in), 8381 / 8382 (carried out) — and does not print 8325 / 8364.
`StockLot.reformed` carries the side so a straddling exercise stays correct;
`form275u.recap_lines(assessment_year)` picks the layout, and an older layout
meeting a reformed acquisition raises rather than guessing a code.

**Art. 72 al. 2 caps the AMOUNT per period**, not the number of periods
(1.245.950 EUR indexed, or 25 % of a stock above 4.983.810 EUR). Deliberately
**not modelled** — the indexed figure moves per assessment year — and
`_assert_stock_conserved` **raises** rather than silently over-deducting if a
stock ever nears it.

**Consumption is per lot, expiring-first**, because which lot an exercise ate
decides the next year's 8324 vs 8322, and it is the only order that does not
destroy value silently. **Expiry is applied on arrival and REPORTED**
(`CarryforwardStock.expired`), never subtracted: a lot running out of periods
is a fact the exercise must state. A blocked year's Corona lots therefore appear
on **the year they die**, instead of a stock that quietly got smaller.

A terminal lot stays in its last usable year's `lots_out` **and** appears in
the next year's `expired` — that is how the chain carries it to the year it
dies. But the **275U does not declare it as reportable**: 8370 is « le montant
total qui peut être reporté », and the EI 2026 explanations exclude the unused
part of 8324 from it — the form's own `u ≤ s − t`. `form275u.lapsing_lots`
takes those lots out of 8370 and `Form275UResult.lapsing` states the amount; the
internal-consistency check is `8340 − 1437.1 − lapsing = 8370`: 8370 carries
only the stock that survives. Presentation renders
`expired` as its own line on the year it lands so the two are never confused.

**Lots carry the figure they were created with** and are never reverse-derived
from a rounded total: an amount recomputed from a rounded carry (or a
`kept_fraction` derived from a rounded total) drifts a cent
at a time and nothing complains. `_assert_stock_conserved` asserts the identity at
every step instead of trusting it.

**⚠️ A zero taxable base is not evidence that a deduction change was harmless.**
When a deduction falls and the base stays at 0,00, `losses_consumed` has risen
by the same amount and absorbed it, leaving that much less in the loss pool. From
the outside that is indistinguishable from the deduction not mattering. It is
not the same thing. Read `losses_consumed` and `remaining_fiscal_losses`, never
the base alone.

**The derived chain never restates a DEPOSITED year.** Where it gives a deposited
year another carry-in than the one its deposit was computed with, a
`filed_provision` anchor pins the deposited provision
and the difference is recognised as a prior-period catch-up.

## The return is typed from a fill sheet — there is no XBRL export

**Context.** A BizTax XBRL instance needs the SPF's BE-TAX taxonomy of the year.
And komptine's cadre line numbers (Cadre I's
1001…1060, Cadre III's 1301/1302, Cadre VII's 1701-1703, Cadre VIII's
1801-1807) are not the form's: several collide with official 275.1.A codes that mean
something else — 1301 is *dividendes ordinaires* (typing komptine's DNA total
there declares a dividend and a 273A obligation), 1701-1704 are the RDT
carryforward, 1801 is a yes/no box.

**Decision.** `komptine.biztax_fillsheet` gives the return on the **official** codes of the
assessment-year-2026 form (read off the SPF's own PDF of the declaration),
tab by tab, amounts already in the website's input format `1234,56` (decimal
comma, no thousands separator). Surfaces: `/dashboard/biztax/fill-sheet`
(superuser only, like the BizTax page), `GET /biztax/fill-sheet` (JSON, amounts
as strings), `komptine export biztax-fill-sheet --year Y [--json]`. The
BizTax page does not print komptine's line numbers as codes.

Why typing rather than a real XBRL: a return is some 20-30 figures, while a
valid instance needs the yearly taxonomy (it renumbers — AY2026 added
1072/1073), its dimensional contexts (start/end columns, the provenance
columns of 1431-1490), the identification block and the embedded annexes.
The cost/benefit is not close.

**Rules the sheet follows.**
- **It computes no tax figure.** Everything is read from `compute_tax_return`
  (and `form275u.compute_275u`, handed the same return rather than recomputing
  it), so the sheet cannot disagree with the BizTax page. It asserts the
  form's own arithmetic instead: DNA per code must tie to Cadre III, and
  1080 + 1240 must equal pre-tax result + non-tax DNA, else a blocker.
- **What it cannot map, it says** (`blockers`), never guesses: reserves booked
  outside 130/131/133 (132 immunisées → 1101-1140), balances on 12 or 16
  (the engine does not add a provision back), declared dividends (komptine's
  derived reserves do not subtract them), manual cadres V/IX/XI, an art. 206/3
  block (which elements go on 1420/1421 is a judgement), an undecided 275U
  when a 275U is due, a car ordered from 2026 in a period begun before (its 0 %
  is a reading of the law for a human to confirm, « Car costs under art. 66 »,
  point 6, in its own exercise, in that of a later disposal at a loss or a gain, and in
  that of a write-off of its lost VAT), deposited accounts
  whose provision komptine now computes otherwise while nothing records the deposited
  one (the snapshot's figure is named). A DNA account with no specific code goes to 1239 with a
  note naming it.
- **6404 is split by the nature of its pièces**, never parked whole on 1239: a
  non-deductible VAT follows the expense it was charged on (accessory
  principle), and `vat_write_offs.breakdown_json` froze each document's
  expense accounts and DNA share at posting — lost VAT on fuel lands on 1205,
  on a restaurant bill on 1208. A pièce with no booked nature (DNA in full by
  prudence) stays on 1239, named; if the frozen breakdowns do not add up to
  what 6404 carries (a hand-booked line), the whole 6404 stays on 1239 with a
  note.
- **Figures the site computes** (1040, 1070, 1080, 1240, 1410, 1430, 1450,
  1460; on the 275U the grid's « En une fois » rows and the recap formulas
  8310, 8330, 8315, 8350, 8340, 8370 — `form275u.SITE_COMPUTED_CODES`) are
  flagged `computed`: shown for comparison, not typed. Every line of the text
  sheet and the page carries its action — **SAISIR** or **calculé** — because a
  lone « = » marker can be missed: a typed code left blank (8382) makes BizTax,
  which computes **8370 as the sum of its « dont »**, declare 0,00 carried
  forward over a non-zero 8340. Which 275U codes the site computes was read off
  one of its exports: a formula code shows « 0,00 » when nothing feeds it, a
  typed one stays blank. (1730 could not be settled that way and is left as a
  typed line.)
- **The 275U grid has no codes, so the sheet gives the cell's address.** Each
  column becomes a section titled with the form's block path (« Immobilisations
  acquises ou constituées à partir du 01.01.2025 › Déduction pour investissement
  en une fois › Déduction de base – petites sociétés ») whose lines carry the
  form's **row letter** as their code — `(a)` value (typed), `(b)` = a ×
  Pourcent. (computed) — with the rate in the column heading rather than on a
  line of its own. `form275u.grid_placement` holds the EI 2026 map; an older
  relevé or an unmapped column gets no letter and, from EI 2026, a blocker. A block
  the relevé reserves to small companies (`GridPlacement.small_companies_only`: the basic
  deduction, and from 2025 the « Déduction majorée thématique – petites sociétés ») is
  never offered to a company recorded as not small (`Form275UResult.small_company`): its
  thematic deduction is at its own rate (30 % for 2025), the other companies' block is not
  mapped here, and the sheet asks for that box by hand rather than name the small
  companies' one (#76).
  Typed recap codes that are nil are not listed one by one: the note names them
  once (« Laisser vides : … »), so the handful that must be typed stand out;
  1437.1 is always shown because it must equal 1437.
- **Losses carry the form's sign.** 1721, 1722 and 1730 are marked N / (-) on
  the 275.1.A, so the sheet gives them negative (`-123456,78`), never
  « -0,00 » on a profit year; 1723 (pertes récupérées) is not marked and stays
  positive.
- **1730 is the fiscal pool, and is not expected to equal the balance sheet's
  14.** Both start from the same anchor (OUV 141, absent a declared
  `opening_losses`), then part: each year's DNA shrinks the fiscal loss and not
  the accounting one, the investment deduction does the reverse, and an
  exercise under an art. 206/3 §1 block is taxed in full while its profit
  still absorbs accounting losses.
- **1873 is the art. 1:24 CSA turnover, not rubric 70 blindly.** « Lorsque
  plus de la moitié des produits résultant de l'activité normale d'une société
  sont des produits non visés par la définition du poste "chiffre d'affaires
  net" », the criterion is « le total des produits d'exploitation et financiers
  à l'exclusion des produits non récurrents » — accounts 70 to 75 of the income
  statement as presented (652/752, 655/755 netted), never 76
  (`biztax_fillsheet.size_turnover`). Rubric 70 alone is a small fraction of the
  real figure for a company whose income is
  mostly other operating income or financial income.
- **1871 is a recorded decision; once « Oui », 1872–1874 are summed with the
  linked company** (art. 1:24 §6 CSA). Whether two companies are linked
  (art. 1:20 — control, consortium) is a fact outside the ledger, so it is the
  per-exercise section `linked_companies` (`{linked, enterprise_numbers,
  basis}`, dedicated audited writer `save_linked_companies`, CLI `komptine biztax
  set-linked`); **no row = 1871 left to answer, standalone figures + a note**.
  Once linked, the sheet reads the linked company's OWN database through the
  intercompany connection (`linked_company_connection` → `INTERCOMPANY_DB_URL`)
  and declares each company's `company_size` figures summed: FTE from each
  deposited social balance, the art. 1:24 turnover, the balance-sheet total
  as filed. **Simple consolidation, no intragroup netting**:
  eliminating the balances between the two companies would need a rule for
  which side's figure to eliminate when the two books disagree. It **fails
  closed**: no intercompany connection on the instance, a connection that leads
  to a different enterprise number than the decision names, more than one linked
  company, or a linked company with no exercise ending that year → a blocker and
  1872–1874 left blank, never the standalone figures under a « Oui ».
- **Headcount 1872 comes from the deposited social balance** (BNB section
  `social`, code 1003), not from the `small_company` basis text — a basis text
  can contradict the deposited social balance.

**Foreign-currency results.** None is a line of the return — they are inside
the accounting result the base starts from (`positions.position_pnl_details`,
read-time) — but each family has its own tax fate, and the sheet reports them
by nature: monetary conversion differences (655/755, realised and at the
closing rate) are deducted/taxed as booked, the art. 44 §1 1° exemption for
unrealised gains not being claimed (it needs an unavailable reserve in the
approved accounts); realisations on non-monetary items (752/652) are taxable /
deductible; an **impairment or reversal on a non-monetary item (651/7562) is a
blocker** — whether an LCM write-down on a placement is deductible or a taxable
reserve (1020) is a decision, not a mapping; anchored non-EUR income/expense
follow their own accounts. A monetary position open at year-end on a
non-`mark_to_market` rule is noted (it escaped the closing-rate conversion).
A position held on a share account belongs to
neither non-monetary family: its impairments and realisations follow the
shares' regime (1217, the 1052 blocker) and have an FX component of their own;
see « Write-downs and losses by asset » below.

`reports.dna_report` values a non-EUR line
exactly as the P&L does — the position register's settlement anchor,
for a full calendar year, through the shared `_position_pnl_breakdown_cached` —
never at its native amount,
so the DNA add-back and the P&L line of the same account cannot differ.

## Car costs under art. 66: the car's own depreciation, plug-in hybrids, the user's benefit

**1. A car's depreciation is limited like its other costs.** Art. 66 CIR92 limits *every*
cost of using a passenger car — depreciation first (Com.IR 66/34: depreciation
with accessories, road tax and registration tax, insurance, fuel, maintenance,
parking, tolls, the non-deductible VAT on them; financing interest excepted).
Expense accounts reach the vehicle's rate through `vehicle_expense_mapping`,
but depreciation lands on the SHARED dotation account (6302), which no account
mapping can claim. `fixed_assets.vehicle_id` says which
asset IS which car; `vehicles.vehicle_depreciation_charges` returns its register
depreciation per year, and `dna_report` adds one row per linked asset
(`DnaReportRow.vehicle_id`/`asset_id`), declared on **1205** by the fill sheet.
Full calendar years only — the P&L injects register depreciation for whole
years, and a mid-year window must not limit a charge it does not carry. The
link is metadata (`set_asset_vehicle`, audited, mandatory reason, not gated by
the closed-year guard — like the art. 75 verdicts). E.g. a year of a car's
depreciation at 75 % → a quarter of it added back.

**2. The phase-out follows the order date.**
Loi du 25.11.2021 (art. 66 §1 al. 3, art. 550, art. 11): a non-zero-emission
car ORDERED 01.07.2023–31.12.2025 keeps the ordinary formula through the tax
period starting in 2024, then — without the 50 % floor — is capped at **75 %
(2025), 50 % (2026), 25 % (2027), 0 % (2028+)**; ordered from 2026, 0 %. The
formula's coefficient is 1 for diesel and **0,95** for petrol and hybrids,
and the floor is **40 % from 200 g/km**. The order date decides — for a lease the
day its contract was signed, for a used car the buyer's own contract date (circ.
2024/C/50). `vehicles.order_date` records it and `Vehicle.regime_date` reads it;
empty, the acquisition date stands in, which is right when both fall in the same
regime and wrong for a car ordered before 1 July 2023 or 1 January 2026 and
delivered after.

**One rate for the whole taxable period.** Each step is in force for the
assessment year « se rattachant à une période imposable qui débute au plus tôt le
1er janvier » of its year: 75 % from the periods beginning on 1 January 2025 (loi
du 25.11.2021, art. 3, 3° and art. 12), 50 % from 1 January 2026 (art. 550 al. 4
CIR92, loi du 10.02.2026, art. 58 and 59), 25 % from 1 January 2027 (loi du
25.11.2021, art. 11, 4° and art. 12). The day the whole period begins decides the
rate of all its costs. `vehicles.period_start_year(conn, year)` is the one place
that picks that year: the calendar year the exercise holding `year` begins in, so
each year of a long first exercise (`pnl_year_groups`) reads the year it begins in.
Every figure reads the rate through it: the mapped costs
(`vehicle_income_deductibility_overrides`, hence `dna_report`, Cadre III, the fill
sheet's 1205 and the DNA split of the lost-VAT write-off), the car's depreciation
(`vehicle_depreciation_charges`) and, year by year, the accepted depreciation of a
disposal (`vehicle_disposals`), the user's benefit (`benefit_base_reduction`), the
vehicle page, `GET /vehicles?year`, `GET /vehicles/{id}?year` and `GET
/vehicles/dna`, and the tax facts (`compute_vehicle_dna`). No rate is read by
calendar year any more. E.g. a diesel of 60 g/km in a first exercise from 1 October
2024 to 31 December 2025 deducts 90 % (the formula) of all its costs, not 90 % then
75 %; from 1 October 2025 to 31 December 2026, 75 %, not 75 % then 50 %.

**A return filed without that rule keeps a rate per calendar year.** Before it each
calendar year of a long first exercise took its own year's rate. An ISoc return records
the rules it is computed with when it is marked filed (`annual_filings.biztax_rules`,
`year_close.BIZTAX_RULES`, written by `mark_biztax_filed`). A year is read in the form of
its own filed return once that return is filed, and otherwise in the form of the return
being computed: `vehicles.car_rate_year(conn, year, read_by=…)` gives the year a rate is
read by — `period_start_year`, or the year itself when the return whose form applies
(`form_year`) was filed without `car_rate_by_period` (`year_close.biztax_old_form_years`).
A year's own costs are read by their year; a disposal's ratio reads the earlier years'
depreciation as their filed returns accepted it (art. 66 §1 CIR92: the depreciation
fiscally accepted), and by the disposal's year those not filed; the lost VAT of a document
by the write-off's year unless the document's year is filed. A filed return's figures are
then judged by the filed-return judge (`design/core-principles.md`, « A filed ISoc return
is judged by its own figures »): a withdrawal or a filing that would make another filed
return read differently is refused, the later returns withdrawn first. Every return
recorded before the record is in the old form, whatever its date: a date says when a
return was marked filed, not which computation it came from (a return marked filed on 5
January 2027 by an earlier version keeps its 1,100). `period_start_year` itself is the calendar's fact, whatever form a
return keeps: it says whether the law's question on a car ordered from 2026 is open
(point 6).

Withdrawn, a return reads the rules in force, so one filed without them computes another
provision: for a deposited exercise that is a move of its deposited accounts, and of
every balance sheet after it. `withdraw_biztax_filing` is judged like any write on a
locked year (`locked_years.hold`) and refused until the deposited provision is recorded
(`filed_provision`, which may be recorded while the return is filed: the filed-return
judge lets through only the provision it was filed with, the 670 being on its 1080 and
1240 too). And a later filed return that reads the year (its losses carried in, a
disposal's ratio) refuses the withdrawal or the filing until it is withdrawn itself: the
way out is to record the deposits, withdraw the returns from the latest, and file them
again from the earliest. Filed again, a return takes the rules; the deposit keeps
its provision, and the difference is the catch-up of the first exercise not deposited
(`reports._filed_provision_catchup`, « The 670/450 tax provision »). A deposited exercise
whose return was never filed gets the rules on the upgrade itself: its fill sheet blocks
and names the provision the year-close snapshot holds (`year_close.snapshot_tax_provision`,
`_deposited_provision_blocker`), with the whole command that records it. It is not
recorded by itself: the snapshot is komptine's own figure, not the deposit, whose
reference the record names, and a pin read from every snapshot would reach every
deposited year of every company, whatever rule moved it.

**A shared account adds back what each car's share does.** When several cars take one
account's costs (`year_account_vehicles`), the cost is split equally to the cent
(`vehicles.split_equally`: the cents left go to the first shares, none is lost) and each
share takes its own car's rate (`vehicles.car_cost_shares`). The account's add-back in
`dna_report` — Cadre III, 1205 — is the sum of the shares' add-backs, the user's benefit
comes off its own car's share (`car_costs_of`), and the vehicle detail
(`compute_vehicle_dna`) reads the same shares of the same euro cost, the DNA report's (a
foreign-currency line at its euro value, not its native amount). No rate is rounded before
an amount: a diesel at 75 % and an electric car at 100 % on 4,000 add back 500, not 4,000 at
an average rounded to 88 % (480); a 2,000 benefit on the diesel then leaves 0 on 1205, not
−20. A benefit over the whole of a car's costs cancels their add-back as rounded, never a
cent more (`benefit_base_reduction(…, added_back=…)`): 2,000.15 at 90 % adds back 200.01,
where 10 % of the benefit is 200.02 — the car's own depreciation included, whether or not it
has an account mapped. Each category (fuel, other costs) is capped by its own add-back: a
fuel refund takes no part of the benefit and stays on 1205, and the maintenance still
takes its share. A return filed without the rule
`car_costs_shared_by_car` keeps the rounded average.

**3. Plug-in hybrids are their own type.** `fuel_type` has
`plugin_hybrid_diesel`/`plugin_hybrid_gasoline`; a `hybrid_*` is a self-charging hybrid, i.e. a
fossil car. A PHEV bought from 2023 has its **fossil fuel capped at 50 %** (art.
66 §1 al. 5) while its other costs follow the schedule above, so
`compute_vehicle_deductibility(…, fuel=True)` and the fuel accounts
(`FUEL_ACCOUNT_PREFIXES`, 6140) carry their own rate. ⛔ The plug-in hybrid
relief of the loi du 18.12.2025 (75 % until 2027, electricity 100 %) was enacted
**for individuals only**: art. 198bis keeps companies out of it — do not apply
it here.

**4. The user's benefit in kind leaves the limited base.** Art. 66 §3 3° (loi du
25.11.2021, codifying Cass. 25.06.2020): the costs art. 66 limits exclude the
benefit in kind taxed on the car's user (and the user's own contribution). When
the `car_benefit` record names its car (`vehicle_id`), `dna_report` adds a
negative row to that car's 1205, splitting the benefit 30 % fuel / 70 % other
costs when the two rates differ (PQ n° 1869), each part capped at its costs.
1206 stays 17 % / 40 % of the **gross** benefit (next section) — the two never
count the same euro twice.

**5. Disposing of a car.** A loss on a car is deductible, and a
gain taxable, only in the ratio of the depreciation fiscally accepted to the
depreciation booked over the years it was held (art. 66 §1 CIR92) — not at the
car's rate of the disposal year. A disposal entry books the result of
everything it sells on one line (several assets can go against one receivable),
so the car's own result needs its own price:
`fixed_asset_disposal_proceeds`, written only by the audited
`fixed_assets.set_disposal_proceeds` (mandatory basis; CLI `komptine fa
set-disposal-proceeds`, API `PUT /fixed-assets/{id}/disposal-proceeds`).
`vehicles.vehicle_disposals` takes the net book value and each year's
depreciation from the register, and the accepted part as that year's
depreciation at the non-fuel rate of the period that year belongs to — the same
atom the 1205 rows of those years deducted. A loss becomes a `dna_report` row on the car (1205), added
after the benefit reduction so a capital loss never enters that base. What
komptine cannot settle is a fill-sheet blocker, never a guess: a car sold with no
recorded price, a car with no depreciation booked or with depreciation from
before the register (the ratio is unknown), and a **gain** — its untaxed share
has no code komptine knows how to place. E.g. a car held two years with the same
depreciation each year, the first at 100 % (formula) and the second at 75 %, has
87,5 % of its booked depreciation accepted, so **12,5 %** of its loss on disposal
is added back on the disposal year's 1205.

**6. A car ordered from 2026 in a period begun before: 0 %, for a human to
decide.** A car with CO2 emissions ordered from 1 January 2026 reads 0 % (loi du
25.11.2021, art. 3, 5°). Art. 12 of that law puts art. 3, 5° in force for the
taxable periods that begin on or after 1 January 2026, and no official answer says
what a period begun before gives such a car: a first exercise from 2025 to 2026, or
an exercise that closes on another date than 31 December and straddles 1 January
2026. komptine keeps the cautious 0 % as the computed amount, but never imposes it
unseen: `vehicles.zero_rate_to_review` lists each such car that takes costs in the
period, and the fill sheet makes each a **blocker**, which `komptine doctor` (step
07) and the tax facts (`final: false`) carry. The return is not final until a human
confirms the 0 %, or corrects 1205 by hand at the rate decided. A blocker rather than
a note, because a note shows on the fill sheet alone, and the blocker wherever
komptine lists what to resolve before filing. Whether the question is open goes by the
actual start of the period (`period_start_year`), whatever form a filed return keeps: the
old form changes the rate read, never whether the law's question is open. The question
follows the car: a disposal whose accepted depreciation reads such a period
(`VehicleDisposal.open_rate_years`) limits its result by that ratio, so the fill sheet of
the disposal's exercise blocks too when the period lies in an earlier exercise (one in the
same exercise is already flagged) — a loss with the 1205 correction, a gain inside its own
« to handle by hand » review, a sale at book value not at all (nothing to limit). The lost
VAT of a document booked on that car's costs stays unresolved, DNA in full, and blocks
the write-off's exercise until `komptine vat set-lost-rate` records its rate
(`design/vat.md`); and while that exercise's return is open, a write-off whose booked
split no longer matches today's (the order date or the CO2 corrected since) blocks too,
until it is booked again or the rate is recorded. The cars the check reads are those with costs as the corporate tax
reads them, in euros: a refund in another currency cancels only what it is worth.
Nothing is recorded yet to lift the blocker on the car's own costs and disposal: a
decision that records the rate accepted for that car in that period, with its basis, and
that the period's costs and the later disposal then read, is the next step once the rate
to apply is settled.

## Code 1206: the car-benefit share is carved out and taxed even in a loss year

**The rule.** Art. 198 §1 9° / 9°bis CIR92: 17 % of a car benefit in kind — 40 %
when the company bears any fuel for the private use (fuel card, home–work
included; SPF FAQ 30.05.2017) — is not a deductible charge (**1206**). And art.
206/3 §1 lists it among the elements on which no deduction of art. 199–206, 536
or 543 may be made, nor any offset against the period's own loss: it is carved
out of the result (1420 → 1427) before every deduction and comes back in the
base (**1460 = 1450 + 1206**). It is taxed even in a loss year.

**Recorded, not derived.** komptine holds no payroll register; the benefit is on
the pay slips the social secretariat issues. Section `car_benefit` — keyed by CALENDAR year,
`{atn_amount, employer_pays_fuel, vehicle_id?, basis, note}` — has a dedicated
audited writer (`save_car_benefit` / `clear_car_benefit`, filed-lock guarded,
mandatory basis naming the pay-slip evidence; CLI `komptine biztax
set-car-benefit`, API `PUT /biztax/filing-data/car_benefit`); the generic
writer and deleter refuse it.

**Engine.** The share is kept OUT of `FiscalTax.non_tax_dna` — that field is the
deductible side of the result (1427), which is exactly what the libéralités,
Cadre VI budget and loss chain already consume — and carried in
`FiscalTax.car_benefit_dna`, added to `taxable_base` after every deduction and
the loss offset. The loss created is therefore the loss WITHOUT the share (the
share is taxed, not also carried forward). Cadre III adds it as its own row
(`CadreIIIRow.biztax_code = "1206"`) and `CadreIII.car_benefit_dna`; the cadre
cross-check carves it out and back like the engine. The fill sheet prints
1206, 1420, 1427, and 1431/1490/1722 on the carved result.

**The accounts stay as deposited.** A deposited year keeps its provision: pin
it with `filed_provision` **before** the record is written, and the tax the share
adds is recognised as the prior-period catch-up, never by restating the deposit.

**Eco-cheques (1215).** The face value is an exempt social benefit for the worker
and not deductible for the employer (art. 53 14° CIR92); the issuer's fee is.
Account **6232** (0 % in `DNA_INCOME_DEDUCTIBILITY`) holds the face
value and maps to 1215. Reclassifying eco-cheques there from 6230 does not move
a deposit: both are in BNB rubric 62.

## The tax advice: komptine states the figures, the agent writes the advice

**Context:** the playbook ends a year with a tax advice next to the books
(`docs/playbook/08-tax-advice.md`): what to regularise, what to optimise, what to
decide and when. Whether to raise the director's remuneration, distribute or keep the
profit, or plan advance payments depends on facts komptine does not hold (the
director's personal tax, the owners' plans) and on reading the law. Coded, that
judgement would turn opinions into figures nobody can audit.

**Decision:** two halves. `tax_advice.tax_facts` gathers the figures, each taken
from the computation the company files or publishes (`compute_tax_return`,
`filed_balance_sheet`, `profit_and_loss`, `compute_vehicle_dna`,
`reconciliation_summary`). It adds no tax rule, so the advice cannot contradict the
return. The agent writes the advice from them, with the legal basis, the assumptions
and « à valider avec votre comptable ou conseiller fiscal »; `publish_advice` stores
it as text, one per year. Republishing replaces it and the audit log keeps the
earlier text.

A remuneration under the minimum costs the reduced rate and nothing else. The
separate assessment that art. 219quinquies once planned for it was withdrawn by the
law of 13 April 2019 (art. 5) before it ever applied, and that article number now
holds an unrelated assessment: nothing names it here. The facts give the inputs of
the test (remuneration, minimum, shortfall, `applies`, `period_index`), with its two
limits: account 6185 adds every director while the law wants one alone at the
minimum, and the test starts with the fifth taxable period since the constitution
(`check_sme_remuneration`).

The page renders the Markdown with markdown-it-py, with `html` disabled. The advice
may quote names taken from documents, so any HTML in it is shown as text, never run.
The page is for the superuser and user roles only.

**Rule:** `tax_facts` carries no figure that komptine does not compute elsewhere. A new
figure goes into the computation first (biztax, reports), then into the facts.

## Write-downs and losses by asset: shares, bonds, receivables

**The law, as decided.** The result deducts every write-down (réduction de
valeur) and every realised loss (moins-value); corporate tax follows the asset.

1. **Shares** (actions ou parts — financial fixed assets 280 / 282 / 284 or
   investments 51, whatever the currency): write-downs AND realised losses are
   non-deductible (art. 198 §1 7° CIR92), DNA **1217** « Réductions de valeur et
   moins-values sur actions ou parts » (« Waardeverminderingen en minderwaarden op
   aandelen »). Not modelled: a loss on the total liquidation of a company
   (partage total de l'avoir social) is deductible up to the paid-up capital at
   the closing of the liquidation — the 1217 line says « à corriger à la main ».
   A reversal of a write-down already added back is neutralised by **1052**
   « Reprises de réductions de valeur sur actions antérieurement reprises dans les
   dépenses non admises », an upward adjustment of the opening reserves. komptine
   cannot prove the reversed write-down was added back, so **every reversal on
   shares is a blocker naming 1052**; the reversal stays in the result, taxed.
2. **Bonds and other receivables represented by securities** (52x « titres à
   revenu fixe »): a write-down is never exonerated (art. 22 §1 1° AR/CIR92
   excludes « créances représentées par des obligations ou titres analogues »). It
   is a **taxed reserve, 1020** « Réductions de valeur imposables »
   (« Belastbare waardeverminderingen »), start and end of the period: its
   increase raises 1040/1080 and the base, a decrease (reversal, disposal) lowers
   them. A realised loss on bonds stays deductible.
3. **Receivables not represented by securities** (contras 409, 419, 2819 / 2839 /
   2859): a write-down is exonerated (exempt reserve 1101, relevé 204.3) only if
   art. 48 CIR92 and art. 22 to 27 AR/CIR92 are all met — a professional loss,
   clearly specified, made probable during the period by circumstances of that
   very receivable (not a general risk), booked at the closing on separate
   accounts and justified receivable by receivable; otherwise a taxed reserve
   (1020). **Any movement on these contras is a blocker** naming the conditions,
   1101, 204.3 and 1020 — except the write-downs recorded invoice by invoice with
   their treatment (`komptine year-end write-down`, `design/year-end.md`): a
   `taxed` one joins the taxed reserve 1020 with the bonds', an `exempt` one is a
   note naming 1101 and the form 204.3, and their entries leave the blocker. The
   same holds for provisions: a recorded `taxed` provision is a taxed reserve on
   code **1009** « Provisions imposables » (« Belastbare voorzieningen »), and the
   class 16 blocker is lifted only when the recorded provisions equal the booked
   balance at both ends of the exercise. komptine never judges the exemption: the
   treatment is the human's statement, with its basis. 2819 / 2839 / 2859 also carry the bonds 2812 / 2832 /
   2852: the blocker says such a write-down is never exonerated (1020).
4. **Other non-monetary items** (commodities such as gold …): the « à trancher »
   blocker, which a position held on a share account does not raise.

**What komptine reads** (`komptine.write_downs`).
- *Booked share write-downs*: the net movement in the year of each contra 2809 /
  2829 / 2849 / 519 (prefix match, six-digit sub-accounts included) that carries
  no position: a net credit goes to 1217, a net debit is a reversal (1052
  blocker). One refinement of « net debit = reversal »: a debit on the contra in
  an entry that credits the shares themselves is the write-down leaving the books
  with the shares it reduced, not a reprise. Read as a reversal, every sale of a
  written-down participation would raise a false 1052 blocker — and, in a
  year that also books a new write-down, net it out of 1217.
- *Booked realised losses*: an entry that credits a share account (280 / 282 /
  284 / 510, contras excluded by `accounts.is_contra_account`) is a disposal; its
  net debit on a loss-on-realisation account goes to 1217. **The prefixes are
  652, 661 and 663**, sub-accounts included: the legal chart's 663 « Moins-values sur
  réalisation d'actifs immobilisés » (6631 for financial fixed assets) and 652
  « Moins-values sur réalisations d'actifs circulants », and 661, where an earlier
  chart booked the losses on fixed assets. They are read only in an entry that
  disposes of shares, where a debit on any of them is the loss on those shares.
  A non-EUR loss line takes its EUR anchor from
  the position register, as in the P&L.
- *Read-time items* of a position held on a share account
  (`write_downs.is_share_position`): an impairment on 651 goes to 1217, a reversal
  on 7562 is the 1052 blocker, a realisation loss on 652 goes to 1217. They leave
  the generic non-monetary blocker and get their own FX component. **Only a
  position on 280 / 282 / 284 is read as shares**, whatever its currency. A
  position under 51 is not — the one departure from rule 1's « investments 51 »:
  a chart may keep currency and other non-monetary pools (gold, say) under 51,
  held in the register exactly as a share bought in a foreign currency would be,
  and nothing in the register tells them apart. Not the currency: a non-monetary
  pool reads as a currency until `non_monetary_currencies` names it. Read
  by its currency, its write-down would be taxed as shares and the next year's tax
  would move.
  Not the valuation rule either. Such a position keeps the « à trancher »
  blocker, which a share position on 51 then reaches too: the filer puts it on
  1217 by hand. For the same reason a 510 account the register holds a position
  on is no « share account » for the booked path; 519, and the 510 accounts
  without a position, follow rule 1.
- *Bonds*: the credit balance of the 529 contras that carry no position — OUV
  opening plus movements dated on or before the date, `_booked_balance`'s
  convention — the day before the exercise and at its end: `FiscalTax.
  taxed_write_downs_start/end`, `exercise_taxed_write_downs`.
- *Receivables*: every EUR movement on 409 / 419 / 2819 / 2839 / 2859 over the
  exercise (`receivable_write_downs`).

**Where it lands.** `reports.dna_report` adds one row, `biztax_code = "1217"`,
so `non_tax_dna`, Cadre III (one row, `CadreIII.share_losses_dna`), the DNA page
and the computation PDF follow; `DnaReport.share_items` / `CadreIII.share_items` carry
the detail — the 1217 line's source on the fill sheet — and the reversals the
1052 blocker names. The change of 1020 joins `pretax + non_tax_dna` before every
deduction in `compute_fiscal_tax`, `cadre_vi_budget` (the carryforward chain),
the Cadre VI recomputation and the cadre cross-check of `compute_tax_return`
(`CadreVIII.taxed_write_downs_change`); the fill sheet prints 1020 in the reserves
(inside 1040 / 1070 / 1080), so 1080 + 1240 = 1410 still ties. Shown on the
BizTax page (Cadre III and VIII rows), the P&L's tax detail and the PDF's Cadre
VIII.

**A return filed before the rule keeps its form; one filed after keeps the
rule.** `write_downs.RULE_SINCE` is the day from which komptine computes this add-back
(art. 198 §1, 7° CIR92 itself is older).
`rule_applies` drops the rule only for an exercise whose ISoc return was filed
before that day — the date part of `annual_filings.biztax_filed_at`, read by
`year_close.biztax_filed_calendar_years(conn, filed_before=RULE_SINCE)`,
exercise-aware like `bnb_filed_calendar_years`: no 1217, no 1020, no
blocker of this section, only the generic one. A return filed on or after that day was
filed with the 1217 / 1020 add-backs, and keeps them once it is marked filed:
dropping the rule for every filed return, as a plain filed flag would, would
recompute such a return without its add-backs and komptine would stop showing the
figures it was filed with. An exercise not filed gets the rule, a BNB-filed one
included: its return is still to be filed. Its 670 provision moves with the base
unless a `filed_provision` anchor pins the deposited figure. A 1020 balance the
period opens with, inherited from an exercise computed
without the rule (its return filed before the rule, or before the books), is a
blocker: was it declared as 1020? If it was deducted then, its reversal is
taxable.

**Additive overlay — empty is a strict no-op.** Without a movement on these contras
or a share position, every figure and blocker is the same with the rule on or off
(`tests/test_write_downs.py` compares the two).

**Not modelled.** The liquidation exception; any exemption of a gain on shares
(a gain stays taxed as booked); the currency part of a realised result on a
fiat-currency share position (the register parses realisations of non-monetary
currencies only, so it falls in the 655/755 residual, deducted); the contras of
the receivables over one year (2909, 2919) are not in the receivables blocker; a
disposal entry that sells shares and another asset at once puts its whole 661 /
652 loss on 1217 (the cautious side).
