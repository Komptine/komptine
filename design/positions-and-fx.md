# Positions and FX Conversion

How komptine turns a multi-currency journal into EUR financial statements. The governing rule
is simple and absolute:

> **Only EUR amounts are summed trivially. Every non-EUR value flows through the position
> register (balance sheet) or its settlement anchor (income statement). Nothing is re-marked
> at the year-end rate.**

No report re-marks raw journal lines at a closing rate: there is no cross-currency "gap", no
same-currency "reval" and no year-end revaluation entry. This document records the model and the
reasoning behind it.

## The one EUR valuation

Value each journal-entry leg in EUR exactly once:

- **EUR / untagged leg** → its own amount (trivial sum).
- **non-EUR balance-sheet leg (class 1–5)** → its **position carrying** (cost / LCM / MtM per
  the position's revaluation rule), from `all_position_carrying()`.
- **non-EUR P&L leg (class 6–7)** → the **residual that balances its entry in EUR** — the
  *settlement anchor*: the EUR leg it settles against, or the carrying movement of the
  same-currency position it flows through.

Because every EUR leg is trivial and every non-EUR balance-sheet leg is position-valued, the
non-EUR P&L leg is *forced* to the anchor value, so **the books balance by construction**.
This is the same settlement-anchor principle used for FX-scaling VAT documents (see
`design/vat.md`).

**Why not the year-end rate for P&L?** Belgian GAAP records income/expense at the rate
prevailing when the transaction occurred, not the closing rate. Converting a foreign expense
at year-end is both wrong and the reason a ledger needs a compensating "FX gap" plug. Anchored to
the settlement, it needs none.

**The same rule binds the audit's FX comparisons.** `audit._check_partially_allocated_documents`
has to convert a foreign-currency invoice to EUR to ask whether its allocations cover it, and
it converts at the rate effective on the **document's own date** (`fx.get_rate`, nearest
published on or before), not the year-end rate — an invoice is settled when it is issued, so
the December rate would attribute to the payer a shortfall that is nothing but a year of
drift: a foreign-currency invoice paid in EUR can read just over the 20 % tolerance at the
year-end rate and just under it at the rate of its own date — the same allocation, flagged or
not purely by which day's rate the check picks. A document with no rate on or before its date
is still skipped rather than compared natively.

## Balance sheet

`balance_sheet()`:
1. Sums **EUR / untagged** class 1–5 lines trivially (`original_currency IS NULL OR 'EUR'`).
2. Adds each non-EUR account's EUR carrying from `all_position_carrying()`, signed by the
   account's actual balance **direction** (debit +, credit −) via `_signed_position_carrying()`
   — so a liability-typed account holding a receivable lands on the asset side, matching the
   books.
3. Calls `coverage_check()` and **raises** (`KomptineError`) if any non-EUR class 1–5 balance is
   not covered by a position. Positions are the *sole* source of non-EUR B/S value; an
   uncovered balance is a data error, surfaced loudly rather than silently converted.

Per-year "Résultat YYYY" still comes from `profit_and_loss()` for that year, so the equity
side moves with `Δ(net_position_carrying)` and the sheet balances without a plug.

## Income statement

`profit_and_loss()`:
1. Sums **EUR / untagged** class 6–7 lines trivially (per account, less VAT expansion).
2. Injects fixed-asset depreciation.
3. Adds the non-EUR contribution from **`position_pnl_breakdown(conn, from, to)`**, whose total
   equals

   ```
   Δ(net_position_carrying) − funding_into_positions
   ```

   i.e. the entire non-EUR effect on the result. It distributes that total across accounts:
   - **A. anchor flows** — each non-EUR class 6–7 line valued at the EUR carrying movement of
     the position it settles against, attributed to its *real* account (6181, 7561, 752 …);
   - **B. realisations** — closures recognised once: non-monetary disposals → **752/652**,
     monetary → **655/755** (see realisation routing below);
   - **D. held impairments** — `impairment_only` positions carried below cost → **651**, a
     reversal (capped at cost) → **7562**;
   - **C. residual revaluation** = total − A − B − D → **655/755** (écarts de conversion).

`funding_into_positions()` nets only the **EUR / untagged** non-position legs that funded a
position movement (the capital flow). Non-EUR P&L legs are *not* funding — they are the
economic result that flowed through the position and are recognised at their anchor value.

**Net-neutral by construction.** The total non-EUR contribution is fixed at
`Δ(net_position_carrying) − funding_into_positions`; the distribution decides only which account
shows it, so the balance sheet balances whatever the split.

### Rounding granularity — one cent-quantized atom per journal line

Every anchor-flow attribution (A) is quantized to `0.01` **once, per non-EUR class 6–7
journal line** — `(target × share).quantize(0.01)` where `target` is the entry's EUR anchor
and `share` the leg's native-amount proportion — and both the per-account totals and the
running equity total (`a_equity`) are sums of these identical atoms. The C residual
(`total − A − B − D`) then absorbs the sub-cent remainder into 655/755, itself exact cents
because `total` (per-position-quantized carryings, per-leg-quantized funding), B and D are all
already cent sums.

**Why per line, not per account:** the balance-sheet side (`all_position_carrying` /
`net_position_carrying`) is quantized per position and does not move when journal lines are
regrouped between expense accounts. If A quantized only the per-ACCOUNT aggregates, re-classing
lines between sibling accounts (GBP card spends, say) would change the sum of rounded parts by
±0.01 per year while the assets side stayed put — drifting the net result and breaking
assets = liabilities + equity cumulatively via the carried result. With per-line atoms the
attribution of every line is grouping-independent, so any re-class is result-neutral by
construction. Never coarsen the quantization to per-account or per-report aggregates. Same
principle as the VAT-expansion atom rule in `design/vat.md`.

### Anchor rate for pure-MtM accounts is the published closing rate

An account whose open positions at the valuation date are **all
`mark_to_market`** (single currency — the one-currency-per-account invariant) anchors at the
currency's **stored closing rate, exactly** (`_account_carrying_rates`), so every anchored P&L
line is recomputable as `native × published closing rate`. `frozen` / `impairment_only` /
mixed-rule accounts anchor at `carrying_value_eur / |net native GL balance|`: their carrying
genuinely embeds cost or LCM history that no published rate reproduces (the legs of a pool
carried at LCM must anchor at that carrying, not market).

**Why not the division everywhere:** for a pure `mark_to_market` account it only *approximates*
the closing rate, and it picks up two parasites: the cent-quantization of each position's
carrying (numerator) and any drift between the account's native GL balance and its position
quantities (denominator). Both are invisible on a large balance. On a near-empty **transit**
account they are amplified into whole euros on every P&L leg anchored through it, because the
rate error multiplies the *flow*, not the balance: an anchored line is grossed up, with the
equal-and-opposite amount parked in the 655 residual. The net per year is right in either
design (the C residual absorbs the error), but both financial rubrics of the deposited accounts
would be grossed up for nothing.

## Realisation on close (752/652 vs 655/755)

`position_realizations()` recognises `consideration − carrying` once when a position closes
(carrying = prior year-end carrying if held into the period, else cost; consideration parsed
from the settlement entry's non-position legs, allocated by quantity). Routing is driven by
`company_info.non_monetary_currencies` (a JSON list, e.g. `["XAU"]` for a gold holding):

- a currency in the list → **752 (gain) / 652 (loss)** — plus/moins-value sur réalisation;
- otherwise → **655 / 755** — an écart de conversion crystallised at settlement.

Monetary realisations therefore fall out as the balancing residual of the register formula;
their messy multi-leg loan/interest settlement entries are neither parsed nor needed.

**The parser refuses anything that doesn't look like a settlement of THIS closure**
(`_closure_consideration_eur` returns `None` → the realisation falls into the 655/755
residual, exactly as if no entry were linked). A closure whose
`position_closures.journal_entry_id` points at the entry that *opened* its position (a
purchase, or an income entry dated years before the closure) would otherwise read as a sale,
with that entry's funding or income legs taken for negative proceeds. The residual mirrors
whatever the parser claims (the register pins the total), so the net would stay right and the
garbage surface only in the gross 65/75 split — which is what the NBB deposit prints. Three
gates, one per failure:

1. **entry date ≠ closure date** → refuse (a prior-year acquisition entry revalues its
   legs at the closure-year rate);
2. **position-account leg on the acquiring side** (net debit for an asset position,
   net credit for a liability/equity one) → refuse — the entry records the opening;
3. **any class 6/7 leg** → refuse: realisations are derived at read time, so an entry
   that hand-books its own result leg (a sale entry that books its moins-value on a real
   652 line) must keep that GL row as the single truth — parsing
   it would both double-count the loss and sum the P&L leg into "proceeds".

A refused parse is not an error state: it is the monetary-style fallback, and for a
symmetric asset/liability pair (a holding booked as an asset and a matching liability) every
treatment — refuse, or parse perfectly — nets to zero through the 652/752 collapse anyway.

## Realised gains and losses on current assets show gross (752, 652)

Realised plus-values (**752**) and moins-values (**652**) on disposal of current financial
assets each show in full in `profit_and_loss()`, and so in the annual accounts, which aggregate
`PnlReport.rows` (`_aggregate_pnl_rows()`): rubric 75 carries the gains and rubric 65 the
losses. Charges and income are not netted (royal decree of 29 April 2019, art. 3:2 §2), and
that title makes no exception for this pair. The result, the tax provision and BizTax's base
are the same either way.

**An exercise already deposited keeps its net line.** Until this rule the two were collapsed
onto whichever side the net fell on (`net_realized_current_asset_result()`: a net gain on 752,
a net loss on 652, an exact wash on neither), and the deposits of those years carry that one
line. A window that lies wholly in exercises already at the BNB
(`year_close.bnb_filed_calendar_years`) is still computed that way, by the rule for a
computation changed after a deposit (`design/core-principles.md`).

Écarts de conversion (**655/755**) stay netted per the CNC's opinion 152/1, which nets the
translation differences of one currency; held impairments (**651/7562**) are separate lines.

## `PnlReport.rows` holds exactly one row per `account_code`

A single account can accrue P&L from several sources in the same period: its **EUR GL
balance** (the ordinary journal lines) plus one or more **read-time "(derived)" legs** — the
position register's non-EUR flows (`position_pnl_breakdown`, e.g. account **703** for
foreign-currency service sales), injected fixed-asset depreciation shortfall
(`depreciation_shortfall_by_account`, e.g. **6302** = booked OD + top-up), the derived tax
provision (**670**), and the FX netting (**655/755**). Their sum is the account's real P&L
figure.

`profit_and_loss()` therefore **collapses same-code rows into one authoritative row** just
before returning (plain GL label wins over a "(derived)" one; a zero net drops out). This makes
`PnlReport.rows` carry **at most one row per `account_code`**, so any consumer may key rows by
code without clobbering. It is display-only — `total_income`/`total_expenses`/`net_result` are
accumulated independently.

**Why this is a hard invariant, not a nicety:** a page that renders every row would merely show a
duplicate code twice, but the **by-year matrix** (`/dashboard/pnl-by-year`) and the API JSON pivot
rows into a `{account_code: amount}` map, where the *last* leg would silently overwrite the rest:
an account with both a GL balance and a derived leg (703, say) would read its full figure on the
single-year page and only the derived leg on the by-year page. The by-year pivot and the **BNB
aggregation** (`_aggregate_pnl_rows`) also sum by code, defensively.

## Trial balance and ledger foot to the statements

A reader foots the exported ledger and trial balance to the statements, so neither may show a
native quantity under a euro heading (a coin count where the balance sheet shows euros) or omit
651/655, whose amounts exist only in `position_pnl_breakdown`. The layer that makes them foot is
sourced from the position register and is strictly a no-op on a position-free database:

- **`position_pnl_details()`** is the atom-level decomposition of `position_pnl_breakdown()`
  (one `PositionPnlDetail` per anchor leg / realisation / held impairment / residual écart);
  the breakdown is an aggregation of the details, so ledger rows and P&L amounts cannot
  diverge.
- **`account_ledger()`** replaces each non-EUR class 6/7 line's native amount with its EUR
  anchor atom (`source="position_anchor"`, native kept in `original_currency`/`original_amount`)
  and merges the realisation / impairment / écart atoms as synthetic rows
  (`source="position"`, journal code `POS`, dated on the closure / year-end) — so every
  income/expense account's ledger sums to its P&L line, 651/655 included.
- **Non-EUR *balance-sheet* accounts stay native** in the ledger (a USD account's history is
  USD — that is what reconciles against the journal); the euro bridge is
  `ledger_position_reconciliation()` (per-lot EUR carrying + the signed total equal to the
  B/S line), rendered as a panel on the ledger page and footer rows in the exports, with the
  amount columns explicitly currency-labelled.
- **`trial_balance()`** applies `position_ledger_overlay()`: class 6/7 rows get the EUR
  atoms instead of their native non-EUR sums, position-carried B/S accounts open/close at
  their signed EUR carrying — so TB closing balances equal the balance sheet and TB period
  movements equal the P&L (per account).
- The dashboard ledger index and the general-ledger export enumerate accounts as the union
  of journal activity and the overlay, so position-only accounts appear.

The audit check **"Ledger vs trial balance"** asserts `ledger closing == TB closing` over
every derived-layer account (VAT atoms + position P&L accounts + 411) — two independent
paths to the same figure.

## Revaluation rules

A position carries its remaining quantity at a per-unit EUR rate determined by its rule:

- **frozen** — locked at historical EUR cost; never revalued.
- **impairment_only** — Lower of Cost or Market (LCM): write down when market < cost, reverse
  up to (never above) cost when it recovers. This is Belgian-GAAP impairment with reversal,
  not "downside only".
- **mark_to_market** — revalued at the closing rate; full gains and losses recognised.

Cost basis uses weighted-average; a partial reduction reduces it proportionally; on full
closure any remaining difference between carrying and proceeds is the realised result.

Methods are chosen **per position group**, not globally (Belgian GAAP permits different
policies for different classes of items — monetary vs non-monetary, current vs non-current —
applied consistently across years) — e.g. a gold holding, a paired asset and liability
(always net-zero), loans in a foreign currency.

## Balance-sheet accounts have exactly one currency

A class 1–5 account is denominated in a single currency: a USD bank is always USD, a EUR bank
always EUR. If a B/S account has any `original_currency`-tagged lines, all its lines share that
currency; an untagged line on a non-EUR B/S account is a data bug. This invariant is what lets
`balance_sheet()` cleanly sum EUR lines and source non-EUR accounts from positions without
mixing the two. Income/expense accounts may hold several currencies (the same cost category can
be incurred in EUR and USD); the anchor mechanism values each non-EUR line individually.

## EUR positions are degenerate

A position whose currency is EUR carries at rate 1 — identical to the trivial EUR GL sum — so
it would double-count. EUR positions are therefore a **no-op** in the non-EUR valuation layer:
`all_position_carrying()`, `net_position_carrying()` and `coverage_check()` skip them. (They
remain valid records; they simply contribute no separate non-EUR value.)

## `original_currency` on journal entry lines

Every non-EUR amount in `journal_entry_lines` must have `original_currency` set (bank line,
expense/income line, write-off line). `book_bank_transaction()` propagates it from
`bank_transactions.currency`; manual OD entries must set it explicitly. `original_amount`
stores the same value as `debit`/`credit` (amounts are stored native, never pre-converted).
Cross-currency entries (e.g. buy GBP with USD) are intentionally unbalanced at the raw storage
level — `_validate_lines()` skips the balance check for an entry that mixes currencies (an entry in one
currency, euro or not, must balance in it), and the
balanced-entry audit excludes entries with more than one distinct `original_currency`.

`create_position()` verifies that every line on the linked entry targeting the position's
account carries the position's currency, so a position can never be created against an
untagged (silently-EUR) entry. EUR positions skip this check.

## Booking and recognition are independent

Book economic facts in native currency (quantities, counterparties, native amounts); recognise
EUR results through positions. Selling 10 ounces of gold for 25,000.00 USD is booked
`Dr 5501 25,000.00 [USD] / Cr 5101 10 [XAU]` — no gain is posted to 752. The EUR gain
materialises through the position closure at report time. Premixing the two bakes exchange-rate
and policy assumptions into the journal; keeping them separate lets the same bookings support
different revaluation scenarios.

## Paired positions are a net-zero unit

Positions linked via `paired_position_id` (e.g. an asset held in a foreign unit on `510x` ↔
the debt owed in that same unit, `489x`) hold equal and opposite quantities and are revalued as a single unit. Net exposure is zero, so their
FX result is always zero regardless of method. Applying LCM to each side independently would
report a loss on a zero-exposure position — economically wrong. Closures cascade to the paired
position.

## Partial closures

`position_closures` records partial consumption: each row consumes `quantity_consumed`;
`remaining_quantity` = original − Σ closures; `closed_date` is set when remaining reaches zero.
`_remaining_at_date()` computes the historical remaining by subtracting closures dated on or
before a cutoff (returns 0 before `open_date`). `close_position()` is a wrapper that
closes the full remaining quantity.

## Coverage check

`coverage_check(conn, as_of_date)` compares, per (account, non-EUR currency), the net native
journal balance against the sum of position `remaining_quantity`. Mismatches > 0.01 are
returned. The balance sheet treats any mismatch as fatal (positions are the sole source of
non-EUR value); the check is the diagnostic that pinpoints which balance needs a position.

## The statements are the only independent source

`coverage_check` validates positions against the **journal**, so a ledger wrong in units
validates against itself. If an entry credits the USD-tagged leg of a USD bank account with the
**EUR** translation of a transfer, a position sized from that GL balance agrees with it, and the
sheet presents currency the bank never held — while `coverage_check` returns clean, the
balanced-entry audit exempts the entry as cross-currency, and the wrong entry is EUR/EUR balanced
anyway. **Booking it correctly is what looks broken** (a USD credit against a EUR debit is
unbalanced), which is what makes this error attractive to make.

Two audit checks close the loop by reaching for the one source komptine does not derive:

- **Bank booking matches statement** (annual, error): every booked bank transaction's line on
  its own bank GL account (`bank_transactions.account_code`) must equal `bt.amount` in the
  transaction's own currency. An entry without that line counts as 0: the movement is booked,
  the account did not move. It isolates exactly the defective entries, with no noise on the
  correct ones.
- **FX bank position coverage** (global, error): for every non-EUR `bank_accounts` row, Σ bank
  lines must equal Σ `remaining_quantity` of the open positions on that GL account. Catches
  register drift even when the journal is right — the complement of `coverage_check`.

A third, cheaper invariant: `original_amount == |debit − credit|` on any line declaring one.
In such a row `original_amount` usually carries the right USD figure, and only the amount columns
are wrong.

Repairing a closure sized from the wrong figure needs `delete_closure()` (the exact inverse of
`create_closure`: quantity returns, `closed_date` clears). Paired closures are not cascaded on
delete — `create_closure` sizes the pair independently, so its row is deleted by id.

## An impairment reversal is a financial product, not 76A

Every position movement pairs a class-65 charge with a class-75 product — 655/755 for the écarts
de conversion, 652/752 for the réalisations, and **651/7562** for an impairment and its reversal:
`IMPAIRMENT_REVERSAL_ACCOUNT = "7562"` (*Reprises de réductions de valeur sur actifs
circulants*, in the bundled chart). Rubric 75 picks it up by prefix.

**Why not 760.** Its PCMN meaning is *immobilisations*, and komptine's rubric mapping folds the
whole 76x prefix into BNB rubric **76A, produits d'EXPLOITATION non récurrents**. The same
movement on the same placement de trésorerie would land on opposite halves of the income
statement, the reversal inside the gross margin: rubric 9900 would be inflated by it, and 9901
could show an operating **profit** where the financial reading gives an operating **loss**. For a
company that folds turnover into the confidential 9900, that margin is the only revenue-side
figure a reader of the deposit sees.

**Why not net it as a credit on 651.** That is exactly what the *full* scheme
does — its line VI.C is «Réductions de valeur sur actifs circulants autres que
stocks, commandes en cours et créances commerciales: dotations (reprises)
**(+)/(-)** 651», a signed line. The **micro** model has no such line: it folds
651 into the aggregate **65 «Charges financières»**, which the model does **not**
mark (+)/(-) — unlike 9900, 62, 631/4, 635/8, 9901, 9903, 67/77, 9904 and 9905 on
that same page (the NBB's 2021 French model for companies without capital,
M-app 5). Netting there would declare a **negative** "Charges
financières". The m87 formula linkbases carry no sign constraint on
65 — it appears once, as a fact variable in the 9903 arithmetic — so Arelle would
not catch it, which is precisely why the paper model decides and not the
validator.

The result, 9903 and everything below it, is the same either way.

⚠️ 7562 must exist in the chart: an unregistered reversal account drops the row out of the P&L
and unbalances the balance sheet by the reversal (`_assert_bs_balanced` in
`tests/test_positions.py`).

## Rate storage and seeding

`exchange_rates` stores one rate per `(from_currency, to_currency, rate_date)`. Source rates
are EUR→USD (ECB reference) and, for an asset the ECB does not quote, its USD market close;
derived rates (USD→EUR, the asset's →EUR) are computed and stored so a lookup needs only
`from_currency → EUR`. `seed_known_year_end_rates()` seeds the ECB's year-end EUR→USD
reference rates komptine ships (`fx.ECB_YEAR_END_EUR_USD`), public data the same for every
company, and their USD→EUR. It ships no market price: a company holding such an asset
records its year-end rate itself (`komptine fx set <code> EUR <date> <rate>`).

A position is revalued at the rate of the **closing date** itself, never at a nearby one:
31 December, or the company's own closing date (`design/financial-year.md`).
`set_yearly_reporting_rates()` stores the rates there. The ECB publishes none on a weekend: the
last rate published before is then recorded under the closing date. The shipped rates are those of
31 December, so the seed refuses a company that closes on another date.

`MissingRateError` halts a report rather than producing wrong numbers. Positions read rates
via `_load_rates()`; there is no SQL rate join.

**A closed year keeps its rates and the history it inherits**. A rate in an
earlier open year can still change a locked year's figures: position P&L subtracts the carrying at
the prior closing date; daily conversion uses the nearest prior rate; retained results and tax
read earlier exercises. Change the preceding year's rate from 0,80 to 0,85, and a USD holding's
result in the locked year can go from 100,00 to 50,00.

Every rate writer therefore protects **all history through the latest closed or BNB-filed
year**, rather than trying to infer every report dependency. This deliberately
includes earlier open years and currencies without known activity. Correcting those rates
requires reopening the later closed years; a BNB filing must be withdrawn first. The cutoff
uses `year_lock`: superseded snapshots do not lock, and a sanctioned closed-year correction
keeps its exemption (never for a BNB-filed year).

- `set_rate` (and so `set_yearly_reporting_rates`) refuses to add or change a rate through
  that cutoff (`YearClosedError`). Writing the same Decimal value again passes.
- The ECB imports leave out protected rows and count them (`closed_year_rows`, including
  earlier open years). Later years still import normally.
- The seed fills a year only when the company holds neither its year-end EUR/USD nor its
  USD/EUR rate and the year follows the cutoff. It never overwrites a company's rates; a second
  run seeds none.

## Every rate consumer is bounded

A full `eurofxref-hist.csv` import puts the table at more than 200,000 rows, and a whole-table (or
whole-history) SELECT at that size breaks the libsql/Hrana transport, and with it every non-EUR
P&L. So every consumer fetches a bounded, server-side-aggregated slice: `positions._load_rates`
(exact date + currency set), `matching._build_match_context` (one row per pair-year — the latest
rate in the year, which makes the year key deterministic), `saft._rate_map` (one row per
currency — latest ≤ year-end) and the CLI CSV dump (rowid-keyset batches). `komptine fx
import-ecb` takes `--currency`/`--since` so the table need not hold the full-currency history
from 1999. Never add a `SELECT … FROM exchange_rates` without a currency/date bound or a
server-side aggregation.

## The Decimal-vs-REAL compromise

Journal amounts are stored as TEXT (exact Decimal). The few remaining aggregate SQL queries
(EUR-only GL sums, native trial balance, the per-account direction probe) use
`CAST(... AS REAL)` for fast GROUP BY on the remote database, then quantise to 0.01 in Python.
Position carrying and the P&L breakdown are computed entirely in Python Decimal, where
precision matters most.
