# Core Architecture Principles

Cross-cutting design decisions about data integrity, error handling, deployment, and the audit model. These apply broadly across the codebase.

## Fail loud, never degrade silently

**Context:** Code that substitutes defaults for missing required values (e.g. `or "anonymous"`, `dict.get("key")` when the key must exist) hides bugs. In a financial system, a silently wrong value is worse than a visible crash.

**Decision:** Use explicit addressing — direct subscript access on dicts (`d["key"]`, not `d.get("key")`) when the key must be present. Assert that required values are non-None rather than providing fallbacks. Raise errors immediately when invariants are violated.

**Why:** Silent degradation produces incorrect data that may not be noticed until reporting time. A crash on the line where the invariant breaks is easy to diagnose and fix. A wrong number in a VAT return discovered months later is costly and may have legal consequences.

**Rule:** Never provide silent fallbacks for values that must exist. Use assertions or explicit error raises. Prefer `d["key"]` over `d.get("key")` when absence is a bug, not a valid state.

## Decimal for money, stored as TEXT

**Context:** Monetary amounts must be exact — floating-point arithmetic produces rounding errors that compound across thousands of transactions.

**Decision:** All monetary values use Python `Decimal`. In the database, amounts are stored as `TEXT` columns (not REAL or INTEGER cents).

**Why:** SQLite's REAL type is IEEE 754 float — it cannot represent 0.01 exactly. Storing as TEXT preserves arbitrary precision through the round-trip. Python's `Decimal(str(row["amount"]))` reconstructs the exact value. The FX conversion in reports (`CAST AS REAL`) is a known compromise for the few multi-currency entries; the resulting floating-point noise is sub-cent.

**Summing in SQL:** `SUM(CAST(x AS REAL))` adds binary fractions. SQLite's compensated summation keeps the error small but not nil: ten amounts of 100,000.02, summing to 1,000,000.20, come back as `1000000.2000000001`. Money sums go through `db.sql_money_sum(plus, minus=None)`: each amount becomes INTEGER cents (`db.sql_cents`, exact below 10¹³), the cents add exactly, and only the total comes back as the REAL nearest to it, whose `str()` is the exact decimal. Readers keep `Decimal(str(total))`, never `Decimal(total)` (a float's binary expansion). Sums of **native non-EUR quantities** stay out of it: a journal line in another currency holds up to eight decimals (a quantity of a non-EUR asset can need them), so positions, FX exposure, a position's direction, the per-entry native balance check and the journal list's per-entry total keep exact Python `Decimal` sums or REAL with a tolerance. The trial balance sums every line in cents and subtracts its overlay's native sums in cents too, so the two still cancel exactly.

## No cascading deletes — audit-safe data model

**Context:** The system handles financial data subject to audit requirements.

**Decision:** Documents are soft-voided (`is_void` flag), never hard-deleted. Bank transactions are preserved, with one exception: when the human replaces the reading of a statement imported from CODA or a statement file (`--replace --reason`), its held movements that nothing points at yet are deleted, each one snapshotted whole in the `replace` audit entry (`design/bank-and-matching.md`). Journal entries are hard-deleted with an audit snapshot in `entry_deletions`. Allocations are deleted when explicitly unmatched.

**Why:** Financial records must be traceable. Cascading deletes risk destroying audit-relevant data when correcting a single mistake. The asymmetry (documents soft-void, entries hard-delete) reflects their different roles: documents are source evidence (must always be retrievable), while journal entries are derived postings (the snapshot in `entry_deletions` suffices for the audit trail).

## Journal voiding is hard-delete with audit snapshot

**Context:** When a journal entry is deleted (e.g. during rebook), the entry and its lines are hard-deleted from `journal_entries` / `journal_entry_lines`. A snapshot of the deleted entry (including `lines_json`) is written to `entry_deletions`.

**Why:** Soft-delete with phantom OD mirror entries pollutes the journal and complicates queries — every aggregation would need to filter out voided entries. Hard-delete keeps the live journal clean. The audit trail in `entry_deletions` preserves the history for compliance without affecting live queries.

**Known limit:** this is not the irreversible journal of the Code de droit économique. Art. III.87 §2 asks for books that guarantee the irreversibility of entries, and art. III.88 that the original stays readable when an entry is rectified (for a computerised system: royal decree of 21 October 2018, art. 4 §2; CNC opinions 174/1 and 2016/22). In an open year komptine deletes or rewrites an entry (`delete_journal_entry`, `update_journal_entry`). `entry_deletions` keeps the deleted entry and `audit_log` the edits, but no journal page or export shows them, and entry numbers are not a continuous series per journal. A closed year is locked. Meeting the Code would take corrections by counter-entry, numbering per journal and the deleted entries shown in the journal: not built, and the README says so.

## Year-close snapshots are historized, not overwritten

**Context:** Closing a fiscal year writes a frozen snapshot of the BS/P&L/TB/VAT to `year_snapshots`; the integrity check later diffs live data against it to detect drift. With one row per year, deleted on reopen, a single (mis)click on "Reopen" would irreversibly destroy the published reference, a reclose would silently overwrite it, and successive closes could not be compared.

**Decision:** `year_snapshots` is historized. Each close **inserts** a new row (PK `id`); reopening **supersedes** the current row (`superseded_at`/`superseded_by`) instead of deleting it. The CURRENT snapshot for a year is the single row with `superseded_at IS NULL`, enforced by a partial unique index on `year`. "Year is closed" is derived from the existence of that current row — so the closed-year guard triggers and every closed-year check filter `superseded_at IS NULL`. The integrity check diffs against the current snapshot by default, or any historical one via `snapshot_id`. Reopening year Y (`reopen_year(conn, Y, *, reopened_by, reason)`, caller commits) supersedes Y **and every closed year after it** (a later year's opening carries Y's closing), is refused while Y or any later year is BNB-filed (a filed year never moves), and needs a reason, audited per year (action `reopen`, entity `fiscal_year`).

**Why:** A reopen/reclose cycle is exactly when financial figures are most likely to shift (late adjustments, corrected bookings), so the audit value of keeping every published reference is highest there. Superseding (vs deleting) makes reopen recoverable and auditable, lets the integrity check compare *any two* closes, and costs almost nothing (a handful of JSON rows per year). It mirrors the broader audit-safe model: derived/published artifacts are retained, never silently destroyed. Same spirit as "Journal voiding is hard-delete with audit snapshot" (preserve the history) but the opposite mechanism — here the reference itself is small and worth keeping in-table, so it is marked rather than moved.

## A closed year's postings cannot change through any path

**Decision:** six triggers in `schema.sql` guard `journal_entries` and `journal_entry_lines` against INSERT, DELETE and UPDATE in a closed year, so that no path — a raw SQL statement included — can change its postings. They share one exemption, the correction marker `closed_year_correction_active`, held by `post_closed_year_correction`.

- The UPDATE trigger on an entry judges its old and its new date (an entry can move neither out of a closed year nor into one), and fires on the columns that make the books: `entry_date`, `journal_code`, `description`, `bank_transaction_id`.
- The UPDATE trigger on a line judges the line's entry, old and new.

**Why triggers on top of the Python checks:** `journal.update_journal_entry` refuses too, with a message for the user, but a check in one function protects only its callers. `tests/test_closed_year_updates.py` runs on both ways a database is built (`init_db` alone, and `init_db` + `migrate`).

## A locked year reads as its snapshot after any write

**Context:** the triggers above protect the postings of a closed year. Its figures read more than its postings. The VAT of an invoice of December reaches its year through the entry of a payment of January. A payment booked on several accounts shares its documents by their amounts, so one more document on it moves the share of the others. And the tax provision (670/450) is computed at every reading from settings and decisions that carry no date: the reduced rate, a car's CO2, the share of an account the tax deducts, an asset's investment-deduction category, the payroll party. Each such path was found by a defect of its own and got a check of its own. A review then found some thirty writes on the same pattern: dated in an open year, or not dated at all, and after them a closed year no longer read as its snapshot. A second review added what a year receives from the one before it (its opening balances, an asset or a position brought in with them) and what the invoice-basis VAT return reads for a date alone (`design/vat-filing.md`).

**Decision:** one judge instead of one check per path. `locked_years.hold(conn, action, years)` asks `year_close.integrity_check` what differs between each watched year and its snapshot, lets the write run inside a savepoint, asks again, and undoes the write and raises a `ValidationError` when a difference appeared or changed. The refusal names the year, one figure with both its values, and the way out (`year_close.lock_way_out`).

- **A write that only removes differences passes:** it brings the year back to its snapshot. A difference that was there before does not hold up a write that leaves it as it is.
- **The writer's commits wait for the judge.** Inside a hold the writer works on a connection whose `commit()` is deferred, so a writer that commits by itself (`void_document`, the vehicle and asset writers) is undone whole when it is refused. A route that keeps its own connection writes inside `with hold(...) as conn:` and commits after the block. `locked_years.holds` is the decorator. The judge never commits: a write that passes stays the caller's to commit or to roll back. Its savepoint is left to that commit, because SQLite commits when the outermost savepoint of a connection with no open transaction is released.
- **Which years.** A year's balances open the next, so the hold watches every locked year from the earliest year the write reaches: an entry dated in a year that was never closed here is judged against the closed years after it. A writer on a busy path names the years its rows can reach with `locked_years.years_read_through`: the year of the entry, of each document allocated to its payment, of each direct link's `vat_date`, of each movement that reads implied VAT from it. A write that moves a date names the new one too, since the row is read by that date's exercise afterwards: `journal.update_journal_entry` and the document `PATCH` routes add the exercise of the date they are given, as the link route adds its `vat_date` (an entry of 2026 moved into an open 2024 reaches a closed 2025 through 2024's balances). With no year locked the hold costs one query, and two when the write reaches none of them. A writer of a setting or of a tax decision watches every locked year. The judge itself costs two integrity checks for each watched year.
- **What is not judged:** a year the write itself reopens (`reopen_closed_year`); the document's own year under `allow_filed_year`, the superuser's deliberate filed-year correction, and that year alone (a locked year after it still refuses the match, and the booking of its payment: reopen it first); the closed years during a sanctioned closed-year correction, as `year_lock` stands down; a locked year whose accounts cannot be computed before the write (logged: its integrity check already shows why). One whose VAT alone cannot be computed (a VAT setting no release can read) is still judged by its result by account and its balance sheet, the VAT left out before and after the write, so the write that repairs the setting goes through: a reclassification of a deposited year's sales was accepted while nothing at all was compared. Its VAT return cannot be judged until the setting is repaired; its integrity check then shows any difference.
- **A waiver is not a licence.** A waived difference counts like any other, so it cannot change unseen. A waiver kept for the record after its difference went away (`live` false in the integrity check) holds the figures of its day and counts for nothing: the difference cannot come back under it.
- **A long first exercise is deposited once**, under its last year. `year_close.locked_years` and `year_lock` read every calendar year of it as BNB-filed, so a refusal names the way out that exists (withdraw the filing) and not a reopening that would be refused in turn.
- **A year of a long first exercise without a snapshot of its own is judged by its own figures.** An exercise closed on its last year alone freezes that year's lines and quarters, not the earlier year's: a December invoice matched to a payment after the deposit turned grid 59 of the earlier year's fourth quarter from 0 into 21, and moving 100 of the earlier year's sales from 700 to 740 changed the deposited turnover, the integrity check clean both times. The judge reads that year's result by account, its balance sheet at its end and its quarters' grids before the write (`locked_years._year_figures`), and refuses a write after which one reads otherwise. A deposit recorded for a year never closed here still has nothing to be compared with. The other guards read a deposited exercise's years the same way (`year_close.bnb_filed_calendar_years`): the matching guard, its candidates and the entities offered for matching (`matching._blocked_match_years`), the link of a document to an entry (`POST /journal/entries/{id}/link-document`), the Pleo pack import, the duplicate scan's locked periods (`documents._locked_period_check`, with `biztax_filed_calendar_years`), and the VAT-filing settings (`vat_filing._closed_year_among`). And a deposit that still stands keeps its years: a write that takes a year out of the exercise (`pnl_year_groups`) or adds one is refused (`locked_years._judge_deposits`), since the year taken out would otherwise read as reopened by the write and the deposited accounts change while no snapshot does. The membership is read apart from the figures, so it holds where none can be judged: a deposit never closed here, or a VAT setting no release can read.

**Held writers:** `journal.create_journal_entry` (every posting but the sanctioned closed-year correction), `delete_journal_entry` and `update_journal_entry`; `matching._create_allocation` and `delete_allocation`; `documents.void_document`, `unvoid_document`, `set_not_invoice_or_assimilated`, `mark_duplicate`, `clear_duplicate_mark`, `create_internal_document` and the insert of `create_document_from_parsed`; the document `PATCH`, VAT-lines and apply-reparse routes; the link-document routes; `implied_vat.set_implied_vat` and `clear_implied_vat`; `PUT /company-info/{key}` for a key outside `company.SETTING_KEYS`; every writer of `biztax_filing_data` and of the constitution date; `fixed_assets.add_asset`, `write_asset_fields` for a field a figure reads, `void_asset`, the deduction category, attestation and verdict writers and `set_disposal_proceeds`; `positions.create_position`, `void_position`, `create_closure` and `delete_closure`; the six writers of `vehicles`; `accounts.set_income_deductibility`; and, where the payroll party is concerned, `entities.merge_entities`, `delete_entity`, `bulk_delete_entities`, `recheck_entity_links`, `apply_recheck_selection` and `bank.update_bank_transaction`.

**The invoice basis.** For a company whose returns komptine prepares, a quarter reads every document for its date alone, the rule of its counterparty where the invoice is not booked yet, and the regularisations. So the writers above reach a document's own year whether it is paid or not, and three more families are held from the first year komptine prepares: the four writers of `counterparty_rules`, `vat_filing.add_regularisation` and `delete_regularisation`, and the linkers that give a document its counterparty (`entities.map_name`, `auto_link_document_entity`, `link_documents_to_entities`, `backfill_entity_links`, `aggregate_entities`). For another company they reach no figure and cost one query.

**Left to their own rule:** `POST /documents` and `documents.import_documents_csv` refuse a date in a closed year before they write, and record a document with no addressee, which the invoice-basis return does not count until the held `PATCH` gives it one. `documents.detect_duplicates` leaves every document of a closed, BNB-filed or VAT-filed period as it is. `tests/test_closed_year_never_moves.py` holds each of them to that.

**A deposited year and a tax decision.** A BNB-filed year whose provision is recorded (`filed_provision`) keeps it whatever is decided later, and the difference goes to the first exercise not filed (`design/biztax.md`): the decision then moves nothing in the filed year's accounts. Without that record the refusal says to make it first. `filed_provision` itself states what the deposit carried, where the snapshot holds what was computed at the close: the accounts of the year it names are not judged (`exempt`), the others are.

**A filed ISoc return is judged by its own figures.** Preserving the deposited accounts does not preserve the return filed from them: with its provision recorded, a deposited year moves none of its accounts whatever its tax computation does, and an exercise's return also reads other years — the losses and deductions carried in, the depreciation a disposal's ratio reads. So `hold` judges a second set beside the snapshots: for each exercise among the watched years whose ISoc return is filed (exempt or not), the official codes of its fill sheet (`locked_years._return_figures`, `biztax_fillsheet.compute_fill_sheet`) before and after the write, and a write that moves one is undone and refused, naming the return, the first code that moves with both values, and the way out (`RETURN_WAY_OUT`: withdraw that return first, the later returns before the earlier ones). The fill sheet and not the fiscal computation: the computation gives the tax but not the codes it is declared on, and it leaves out the provision, which a recorded `filed_provision` moves on 1080 and 1240. A return the write withdraws is not judged; one it files was not filed before. `year_close.mark_biztax_filed` and `withdraw_biztax_filing` are held writers, so filing or withdrawing a return that changes how a later filed return reads its year is refused like any other write, and `filed_provision` may be recorded while its return is filed: the judge lets through only the provision that moves no filed code. The cost is two fill sheets per filed return watched, beside the two integrity checks per locked year (about 4,400 statements for two filed returns on a small database, where the accounting judge takes about 6,450).

**Why a judge and not a longer list:** the figures are computed at reading, so every new input is a new path, and a list of paths is complete only until the next one. The judge knows no path: a new writer puts itself in a hold and is covered for whatever the figures read. The precise checks stay, since they answer before any write and name the cause.

**Not covered:** a statement of raw SQL, a writer that takes no hold, and the linkers that give the payroll party to bank lines that had none.

## Audit trail for user modifications

**Context:** Users (people in the dashboard, agents through the API) modify bank transactions, documents, and entities through PATCH/PUT endpoints. Without a trail, there is no way to know who changed what and when.

**Decision:** The `audit_log` table records every mutation with: `username` (always required — never anonymous), `action` (update/void/rebook/create/delete), `entity_type`, `entity_id`, and `changes` (JSON diff of old→new per field). The trail is displayed at the bottom of detail pages (bank transaction, document, entity).

**Why:** Accounting data is legally relevant. The ability to trace who modified a record and what changed is a compliance requirement. The `entry_deletions` table already provides this for hard-deleted journal entries; `audit_log` extends the same principle to all other mutable data.

**Rule:** Every mutation endpoint that changes user-visible data must record an audit entry. The `username` must come from the authenticated session — never use a fallback like "anonymous" or "system" for user-initiated actions.

## Separate app instances per company — no multi-company routing

**Decision:** Each company runs as its own komptine instance, with its own database, documents and users. There is no multi-company routing, company selector or company query parameter.

**Why:** Separate instances give clean data isolation, simple deployment, and no risk that one company's data appears in another's pages. Multi-company routing would add a company parameter to every template link and navigation element, and to every query.

**Rule:** Do not add company-switching UI, company query parameters, or multi-company routing. If a new company needs komptine, deploy a separate instance.

## Wage redistribution is a real journal entry, not a report-time adjustment

**Context:** Class 62 (personnel costs) is booked as a single parent account via bank payments to the payroll provider (the social secretariat). Annual accounts require the breakdown into sub-accounts: 620 (gross wages), 621 (employer ONSS), 622 (work accident insurance), 623 (other personnel costs).

**Decision:** Wage redistribution creates a real OD journal entry (tracked in `wage_redistributions`, implemented in `year_close.py`). The entry credits account 62 for its period balance and debits the sub-accounts. If total debits exceed the 62 balance (e.g. director remuneration accrued but not yet paid through the bank), the excess is credited to a liability account (e.g. 459). The entry must balance.

**Why:** The redistribution is a permanent year-end classification, not a dynamic derivation. Unlike VAT expansion (which must recompute when allocations change), the wage breakdown is entered once from the payroll synthesis and should exist as a durable, auditable journal entry. Report-time adjustments are invisible — they don't appear in the journal, can't be linked from detail pages, and leave no audit trail.

**Rule:** Year-end wage redistribution always goes through `POST /wage-redistribution`, which creates an OD entry. The `/year-end` dashboard exposes the form; the user enters sub-account amounts from the payroll provider's annual synthesis (the social secretariat's "Rapport coûts salariaux").

## Accruals defer the VAT-expanded NET P&L amount, and freeze it (with a drift audit)

**Context:** A bank entry is stored 2-line gross (bank ↔ expense), and its expense line is split into net base + 411/451 VAT only at read time by `expand_entry_vat()`. Accruals/deferrals (`create_accrual()`), by contrast, post *real* OD journal entries — they must, because they cross year boundaries and are captured in year-close snapshots. Accrual OD entries carry no document link, so they are never VAT-expanded. Deferring the **gross** bank amount would therefore strand the recoverable VAT: a 60,500 gross / 50,000 net + 10,500 VAT invoice deferred 100% to the prior year would leave −10,500 on the P&L account in the bank-TX year and overstate the target year by the same 10,500.

**Decision:** The deferred base is the **VAT-expanded net** amount the bank entry books to the P&L account, computed via `_net_pnl_base_for_tx()` (which reuses `expand_entry_vat()`, so partial allocations, DNA-restricted deductibility, autoliquidation, and payroll exclusions are all handled identically). The VAT is a 411/451 receivable/payable belonging to its own VAT-return period and must not ride along in a P&L accrual. For undocumented txs (no recoverable VAT) the expansion returns the entry as it is, so net == gross.

**Why net is frozen, not re-derived:** Accruals can't be read-time-derived like VAT expansion — they are posted entries feeding closed-year snapshots and the audit trail. So the net base is snapshotted at creation. The consequence is a *drift* risk: if a document is matched or unmatched on an accrued transaction afterward, the bank entry's net (read-time) moves but the accrual (frozen) does not, which brings the same gross/net mismatch in later.

**Rule:** Do not auto-recompute accrual entries. Instead, `accrual_drift_audit()` (`GET /accruals/audit?year=YYYY`, surfaced as a panel on `/year-end`) flags any accrual whose stored amount ≠ current `net_base × percentage`. The fix is always to delete and recreate the accrual, which re-snapshots the net base.

## Report pages cache reads per-render, and share one P&L cache across cadres

**Context:** Reports are computed at read time from many small SQL aggregates against the remote Turso DB, where each round trip costs ~85 ms. Two patterns make a report page issue *hundreds* of serial queries. (1) Redundancy across a single render: `profit_and_loss()` replays every prior year's P&L to derive the carried-loss/tax-provision recursion, and within each year reads invariant data — the `company_info` config (`is_sme`, `payroll_entity_id`), the fixed-asset register, the FX-rate table, the positions/closures tables. The same invariant reads recur dozens of times per page. (2) Repeated whole computations: `compute_tax_return()` (biztax) needs the multi-year P&L recursion directly and again inside Cadre I, `_accumulated_pnl`, `dna_report` and the carried-loss replay.

**Decision:** Three complementary, read-only-safe layers.

- **Render-scoped read cache** (`RenderCacheConnection` in `db.py`). The dashboard's `_conn(request)` wraps the request's connection in a transparent read-through cache that memoises `SELECT` results by `(sql, params)` for the lifetime of one render. A dashboard GET never mutates the DB, so this is safe; any non-`SELECT` statement flushes the cache, so the POST handlers still read their own writes. The report logic knows nothing of it — identical queries are served from memory after the first.
- **Shared P&L cache threaded through `compute_tax_return()`**, like the cache `balance_sheet()` and the P&L-by-entity matrix use: one `pnl_cache` dict is passed to every cadre (and the carried-loss replay) so each year's `profit_and_loss()` is computed once. This also serves the API path (`/biztax/return`), which has no render cache.
- **Positions fetch-wide.** `_active_positions()` and `_all_closures()` read each base table once, parameter-free, and the callers (`net_position_carrying`, `all_position_carrying`, `coverage_check`, `compute_all_position_values`, the impairment block of `position_pnl_breakdown`, `position_tracked_accounts`, `funding_into_positions`) filter by date in Python; `position_realizations` indexes positions by id. A date predicate in the SQL would make each as-of date a different query, which the render cache cannot dedupe.

**The effect is large:** over five fiscal years the biztax page goes from more than a thousand queries to under a hundred, and the output is byte-identical with and without the caches.

**Why render-scoped, not a persistent cache:** `get_connection()` returns a long-lived connection used for writes — the CLI's cached one, or on the server a pooled connection that serves one request after another (`design/db-transport.md`). A cache living on it would serve stale data after any write. The cache must be created fresh per render and discarded with it — hence the wrapper at `_conn`, never on the connection itself.

**Rule:** Keep `RenderCacheConnection` strictly read-through (memoise only leading-`SELECT` statements; flush on anything else) and never attach it to the cached singleton. When adding a report path that recomputes the same year's P&L more than once, thread a shared `_cache`/`_pnl_cache` dict rather than relying on the render cache alone, so the non-dashboard (API/CLI) callers benefit too. Keep new position/asset valuation code on the parameter-free base-table reads rather than adding a `WHERE … <= ?` date predicate per as-of date.

**Known limits:** the per-year *journal aggregates* inside the carried-loss recursion (class 6/7 totals, VAT expansion, the position direction/anchor/realisation queries) run once per year — collapsing them needs a group-by-year rewrite; the VAT reconciliation page computes each quarter independently (a fixed query set per period); and the API's `_conn` has no render cache.

## Balance-sheet sign normalisation is a display layer, never the stored figure

**Context:** The account-level balance sheet (`balance_sheet()`) carries the *raw* GL signs, which sometimes read as "unusual" to a human: a credit balance on a debt account (e.g. an over-withheld `453 Précomptes retenus` of a few euros, or a company credit card booked under cash showing a debit-negative) is mathematically correct but sits on the "wrong" side; the owner current account can be split across sub-accounts (`489x`) that individually swing `+/-`; and the result carried forward (rubric 14) is a profit or a loss depending on its sign. Belgian presentation does not compensate assets and debts, so the statement needs each balance on its own side.

**Decision:** A single pure transform, `reports.present_balance_sheet(conn, bs, as_of_date) → BalanceSheet`, applied through `reports.filed_balance_sheet(conn, as_of_date)` (= `present_balance_sheet` over `balance_sheet`), never inside `balance_sheet()` itself. Three rules:

1. **Compte courant associé** — the 47/48 accounts whose chart label starts `Compte courant` are summed into one netted rubric, placed on whichever side the net lands (net credit = debt to the associate; net debit = receivable from them), the scope of `bnb._reclass_cc`. A current account with another company ("C/C Alpha NV", "C/C Beta …") is deliberately *not* matched by the prefix, so it stays its own line; a `560 Compte courant postal` is cash and stays in 54/58.
2. **Résultat reporté** — rubric 14 is labelled by sign: `Bénéfice reporté` (code 140) when a credit, `Perte reportée` (code 141) when a debit. The signed value stays on the equity side — a cumulative loss genuinely reduces equity, so it must remain a negative there for the sheet to balance.
3. **Wrong-side balances** — any other account carrying the opposite sign of its natural side is reclassified to the other side at its absolute value, *grossing up both totals* rather than netting against unrelated balances (a creditor with a debit balance becomes a debtor, not a reduction of payables). It exempts the equity components and exactly the contra accounts, `accounts.is_contra_account` (depreciation and write-downs of classes 20–29, 3x9, 409/419, and the uncalled 2801/2821/2841), whose credit is natural; every other class-2 row follows its sign, a 2810 receivable in credit included. The BNB's `_reclass_wrong_side` reads the same predicate, and so do the register (`pending_fixed_assets`, the register-from-booking routes) and the fixed-asset audit checks (`accounts.contra_account_sql`).

Every move is a debit/credit-neutral reclassification, so `total_assets − total_liabilities_equity` is preserved exactly — including any rounding gap.

**komptine shows ONLY the balance sheet as filed.** Every surface that shows or hands out a balance sheet goes through `filed_balance_sheet`: the dashboard page, the Excel exports incl. the workbook, the CLI, `GET /reports/balance-sheet`, the Sanity JSON, the BizTax fill sheet, and the year-close snapshot. A second total would be read as *the* balance sheet somewhere: the raw one leaves, for instance, a related-party current account in credit as a negative asset, and its total could be typed into a tax return (code 1874) beside a deposit that states another.

The raw function remains for computations that consume sign-faithful rows on purpose: the BNB rubric aggregation (it applies the same non-compensation moves at rubric level) and the book audits (the balance equation and the fixed-asset footing, which no presentation move can change). `tests/test_bnb.py::test_the_balance_sheet_komptine_shows_is_the_one_it_files` pins the two implementations of the moves to the same total.

**Snapshots** freeze the filed balance sheet and record `metadata_json.bs_presentation = "filed"`. The integrity check recomputes each snapshot in the presentation it was frozen in (`year_close.snapshot_bs_presentation`): one without that key holds the raw balance sheet, and diffing it against the filed one would report every wrong-side row as a change.

**Why the P&L has no such layer:** the negative *expense* lines a reader notices (a utility account net of a large refund, a year-end holiday-pay provision, a wage-redistribution residual) are genuine net-credits, not sign errors. Reclassifying a cost reduction to the income side would overstate turnover — not Belgian-correct — so the income statement keeps them as negative expenses, which net correctly into their statutory rubric.

## Fixed-asset depreciation must land in the journal — expected-vs-booked audit check

**Context:** The fixed-asset register computes each year's dotation (`fixed_assets.depreciation_for_year`, pro rata temporis), but the year-end 63x OD entry is booked by hand. Register coverage reconciles only the *acquisitions* (class-2 debits vs registered costs), so a year with a healthy register and **zero** booked dotations needs a check of its own.

**Decision:** the annual audit check "Fixed-asset depreciation booked" (`audit._check_fixed_asset_depreciation_booked`, key `fa_depreciation_booked`). For the audited year Y: expected = Σ `depreciation_for_year(asset, Y)` over non-void assets; booked = net journal debits on the register's `depreciation_account`s ∪ all `630x` accounts (non-OUV). Expected > 0 with nothing booked → **error**; a divergence > €0.01 → **warning** (pro-rata deviations are legitimate but must be conscious). While Y is still in progress (Dec 31 in the future) nothing is flagged — the dotation is a year-end entry. An empty register with nonzero gross fixed-asset balances (20-27, class 28 excluded as in the coverage check) warns that a first-year import was not itemised.

**Why expected-vs-booked per year (not "same as last year"):** comparing against the register's own expectation for Y subsumes staleness — a dotation copied from a prior year diverges from Y's expectation and trips the mismatch warning, so no separate check is needed. The `expected > 0` guard on both failure branches is deliberate: carry-over years (register neutralised via `prior_accumulated_through_year` while the journal carries the prior system's imported OD) expect 0 but legitimately have 63x activity, and must pass.

**The synthetic injection carries only the shortfall.** Reports add the register's depreciation as synthetic rows, so that books without the OD still show the charge. With one booked OD per year (which keeps the GL and SAF-T journal complete), injecting the whole dotation would count it twice, so the synthetic atoms are **netted against the journal** at every additive consumer:

- **P&L** (`profit_and_loss`): injected per expense account per full-year window = `max(0, register expectation − max(0, booked 63x))` via `fixed_assets.depreciation_shortfall_by_account`. Register-only books (no ODs) get the full injection; fully booked ODs inject 0; a partial booking injects only the top-up.
- **Balance sheet** (`fixed_assets.accumulated_by_account`): the synthetic 2x9 contra rows subtract the non-OUV net *credits* booked on each accumulated account up to the as-of date, clamped to `[0, derived]` — the OD's 2x9 credit already reduces assets in the GL, so the synthetic row only carries the shortfall. Two exclusions avoid double-subtraction against `prior_accumulated_depreciation` (already netted per asset): OUV entries (the opening gross-up), and any credit dated **on or before the account's earliest `prior_accumulated_through_year`** — an OD re-created in the journal for a prior-system year is *inside* prior, and counting it again would under-inject a later mid-year B/S by exactly that amount.
- **Not netted** (register views, not additive over the GL): the fixed-assets register page, per-asset schedules (API/CLI/Excel workbook FA sheet), and the BNB FA annex (which overrides depreciation movements from the GL 2XX9XX accounts). `pnl_by_entity.derived_adjustment` is a residual off `net_result`, so it follows automatically.

**Over-booking never injects negatives:** both netting points clamp at 0 rather than synthesising a negative row — surfacing a journal-vs-register mismatch is the job of the "Fixed-asset depreciation booked" check, not the reports'.

## A disposed fixed asset leaves the derived depreciation rows with the ledger

**Context:** A disposal entry credits the gross assets (240/241) and debits the 2x9 contra accounts, so *both* sides of the disposed assets leave the ledger. The derived layer must leave with them: the balance sheet's identity depends on `Δ(derived accumulated) == derived P&L charge`, and a derived row that stays behind unbalances the sheet by an amount that grows every year.

**Decision:** the two functions of `fixed_assets.py` agree by construction.

- `accumulated_depreciation` **freezes at the disposal year**, as `depreciation_for_year` charges nothing after it. Zero charge after disposal implies a flat accumulated total — an invariant a test asserts over several years.
- `accumulated_by_account` **skips assets disposed of on or before `as_of_date`**: their accumulated depreciation is already off the GL, so a synthetic row would reduce assets for depreciation on something the company has sold. The `credit − debit` netting is then honest, because the disposal debit cancels exactly that asset's own dotation credits, leaving the live assets' booked depreciation on the account.

**Why exclusion rather than credits-only netting:** netting against dotation *credits* alone would also handle the disposal, but it breaks the opposite case — a correction debit reversing an over-booked dotation would be counted twice. komptine cannot distinguish a disposal debit from a correction debit by looking at the 2x9 line alone, so the disposal fact is taken from the register (`disposal_date`), the one place that records it. A register disposal with **no** corresponding GL disposal entry is a data error the "Fixed-asset register coverage" check surfaces (GL gross ≠ register), rather than something the reports paper over.

## One depreciation plan feeds the charge, the accumulated total and the schedule

**Context:** `annual_depreciation` quantizes to the cent, so a base that does not divide evenly by the useful life leaves a residue: €100.00 over 3 years charges 33.33 three times = 99.99. Where the charge, the accumulated total and the displayed schedule each derive the plan with their own bounds, one of them can pick the stranded cent up in a year with a zero charge — which is precisely what the balance-sheet identity forbids.

**Decision:** a single private core, `_yearly_charges(asset) -> {year: charge}`, builds the whole plan forward once; the three public functions (`depreciation_for_year`, `accumulated_depreciation`, `depreciation_schedule`) read from it (`accumulated_depreciation` is literally the running sum of what `depreciation_for_year` reports). Consistency is structural — `Δaccumulated == charge` cannot fail, and the register's displayed schedule cannot disagree with the P&L.

**The shape is the plain one: a constant charge, a prorated first year, a partial last year.** The final chargeable year takes whatever is left, so the asset lands exactly on its depreciable base with nothing stranded — and because the schedule's *length* is derived correctly (below), that final charge is a small partial one, never a doubled-up year.

**Which field sets the length depends on how the asset is described.** A `depreciation_rate` defines the schedule: Belgian practice writes "3%", and a 3% linear schedule runs 33⅓ years — 33 full charges plus a partial. `useful_life_years` only approximates that (33 or 34), so bounding the schedule on it would truncate a 3% asset a year early, or, with the last year absorbing the remainder, charge a third more in its 33rd year — a lumpy year that no accountant would book. So for a rate-based asset the year count is derived from the rate and the last year carries the remainder; only when there is no rate is `useful_life_years` authoritative, with a tail year for the complement of a prorated first year.

**Permanent value is declared, never inferred.** A leftover in a rate that does not multiply out to 100% is an arithmetic accident, not a residual value, whatever its size. A part of an asset that must not be depreciated is a `residual_value` on the asset, or its own `is_depreciable=False` line — which is how a register separates a land line's value reduction from the land itself. The depreciable base is `net_acquisition_cost − residual_value` and end of life zeroes against *that*, so the residual is exactly what survives on the balance sheet.

**Why not re-round the whole schedule:** computing each year as `round(base·k/n) − round(base·(k−1)/n)` would spread the residue evenly, but it breaks the constant-charge shape an accountant expects to read down a column. Every life-based asset sums to its base and every rate-based asset reaches its exact rate × years total with zero terminal drift.

## Derived components must move both sides of the balance sheet equally

**Context:** komptine never posts depreciation or non-EUR revaluation to the journal — it derives the balance-sheet effect and the P&L charge **separately**, at read time, in different functions. A posted double entry cannot disagree with itself; two derived halves can: assets move without the result moving, and the balance-sheet equation breaks. `_check_balance_sheet_equation` reports only the aggregate — a year and its `diff` — which says nothing of the cause.

**Decision:** `audit.derived_component_residuals(conn, year)` computes, per derived component, the residual of

    Δ(balance-sheet contribution) − (P&L flow for the year)

so **zero is correct**, and `_check_derived_component_symmetry` fails loudly naming the component *and* the year. It is the attribution layer beneath "Balance sheet equation": that check says the sheet is out, this one says which derived component put it out. It covers fixed-asset depreciation, and positions in two forms — `positions_basis` (the B/S sums `all_position_carrying`, which filters on `closed_date`, while the P&L is driven by `net_position_carrying`, which does not; both must agree) and `positions_flow` (the breakdown's distribution must total `Δ net carrying − funding`).

**It spans every year from the first entry, not only years with journal activity** — a derived charge lands in years where nothing was booked at all, which is exactly the drift the check exists to catch. Missing inputs (no register, no positions) yield no component rather than a false failure.

**Money is cents, and the sheet is where that gets enforced.** The last component is `gl_sub_cent`. The balance sheet quantizes each account's balance to the cent while the P&L carries full precision into the result, so a journal line that is *not* a whole number of cents lands on one side only — e.g. a conversion line written with a quantity's precision (three or six decimals of a euro), which leaves a standing cent that an aggregate check cannot attribute. `_check_sub_cent_journal_amounts` lists the offending lines by entry, date and account, because the aggregate residual can be zero when two fractions cancel while both lines are still wrong. Non-EUR lines are exempt by design: their debit/credit columns hold original-currency quantities (up to 8 decimals) and their EUR value comes from the position register.

**The guard is at write time, and it rejects rather than rounds.** `journal._validate_lines` refuses a EUR (or untagged) debit/credit that is not a whole number of cents. Rejecting is deliberate over silently quantizing: money is never altered without a record, and two legs rounding in opposite directions would unbalance the entry the guard is meant to protect. Callers that divide (FX conversion, proration) must round to cents *before* posting, which makes the rounding decision explicit and reviewable at the point where the business meaning is known. The audit check covers rows that reached the database another way.

**Coverage gap:** the VAT expansion and the tax provision are not decomposed as separate terms. They are covered indirectly — the per-year identity `Δ(class 1-5) + Δ(net VAT) − Δ(depreciation) + Δ(positions) == pretax result` holds to zero once the sub-cent term is accounted for — but a drift inside either surfaces as an unattributed residual rather than a named one.

## A global audit check must name the years its failure lands in

**Context:** the sanity page runs two families of checks. An annual check is already scoped — the page says "FY 2024" above it. A **global** check scans every exercise at once, and *how many* subjects it found ("12 sign mismatches") is the wrong altitude for the decision the reader makes, which is *whether this is urgent*. A defect in an open year is work to do; the same defect in a BNB-filed year cannot be fixed by editing the books at all (the filed-year guard, the closed-year snapshot) and has to be handled as a correction or a réclamation, on a deadline. Two failures with identical wording can need opposite responses.

**Decision:** `AuditCheck` carries `years: list[str]` — the calendar years a failure's subjects fall in, ascending — and every failing global check populates it from the dates it already reads (tx date, document date, entry date; the archive's *declaration* year for "Deducted invoices missing from komptine", since that is the year whose VAT position is exposed). The sanity page's global table has a **Years** column; the annual table has none, its year being the page's. `details` states the years inline too, so the CLI (`komptine audit`) and the JSON `/audit` endpoint carry the attribution.

**An undated subject is `"?"`, never silently absent** (`_years_from`): if a check reports subjects, its year list must account for all of them, otherwise an empty list would read as "no years affected" rather than "not datable".

**Two checks have no year and say so in their details rather than guessing.** An orphaned journal line has lost the entry that dated it. "FX bank position coverage" compares two cumulative balances *as of today*, so the gap belongs to no single exercise. Attributing either would be inventing precision — the failure text states the reason instead, and the column shows a dash.

## Re-accounting an entry keeps `accruals.pnl_account` in step

`accruals` stores the P&L account its deferral relates to, and `accrual_drift_audit` resolves the *current* net base through it (`_net_pnl_base_for_tx(bank_transaction_id, pnl_account)`). `update_journal_entry` replaces an entry's lines wholesale, so re-accounting an accrual's bank entry — or either OD leg — could leave that column pointing at an account the entry does not carry, which would surface much later as phantom drift (or an outright resolution error).

**Decision:** `update_journal_entry` ends by calling `_resync_accrual_pnl_account`, which updates any `accruals` row referencing the entry (as `entry_id_source`, `entry_id_target`, or via the entry's `bank_transaction_id`) to the entry's new P&L account. It syncs only when that account is **unambiguous** — exactly one line that is neither the 49x accrual account nor a 55x bank account. An ambiguous multi-line edit is left untouched and logged at WARNING: guessing which of two expense lines the deferral tracks would be worse than letting `accrual_drift_audit` flag it. It tolerates the table being absent (hand-built test schemas), as `vat.load_vat_deductibility_overrides` does.

This is a derived cross-reference, not an accounting figure — keeping it correct is maintenance, not a silent data edit. The audit remains the backstop for the ambiguous case.

## Display and export are the same figure

**Context:** Several surfaces claim to be "the books": a web page, its Excel download, the general-ledger workbook, the P&L. An amount added in one of them only (a side panel in a template, say) makes them disagree.

**Decision:** Every user-visible figure has exactly one producer; the web page and the download both call it. For depreciation that producer is `fixed_assets.derived_depreciation_atoms` → synthetic `AMO` rows with `source="depreciation"`, injected into `account_ledger`, the trial balance, the ledger index and `_journal_rows` (journal.xlsx). The diamond-marked `AMO` lines in the main table *are* the display, and the export is a pure serialisation of those rows.

**Rule:** Never attach derived amounts only in a template. If a surface needs a read-time layer (VAT expansion, positions, FA shortfall, tax provision), put it in the shared report function the export already calls — or extend that function — in the same commit as the UI. A test that writes the xlsx and asserts its totals equal the in-process report is the guard.

**Same rule for enrichment ladders, not only money:** the bank page's doc-status (Documented / Partial / Undocumented / Offset / Implied / N/A) is derived by `dashboard._enrich_bank_txs`. `GET /export/bank.xlsx` must call that function (or a shared helper it is a thin alias of) — never re-derive status in the route, where Implied VAT would diverge. Likewise `computed_vat_detail` is a projection of `account_ledger("411")`, not a second raw-document VAT path.

## A ledger row is a posting; supporting documents are an attribute of it

**Context:** Several listings show a supporting-document reference next to a posting: the account ledger, both journal `.xlsx` exports, the pending fixed-asset list. Joining `allocations` straight onto the row query repeats the *line* once per allocated document: a transaction settling three invoices would print each of its lines three times, each carrying the **full** line amount, and the running balance would count the amount three times.

**Decision:** The row query returns one row per journal line and never joins `allocations`. `journal.line_documents(conn, entry_ids)` resolves the documents separately, keyed by line id. `LedgerRow` keeps `document_id` as the single-document shorthand (`None` when there are several, so no caller silently reads one of many as "the" document) and carries `document_ids` with the full set.

**Why not one row per document with the amount apportioned:** the apportionment weights would make such rows sum correctly, and every document would keep its own clickable row. But a ledger is the account's history of *postings*, and a posting is a journal line — that is what a reader reconciles against the journal. Splitting one posting into three document-shares invents rows that exist nowhere in the books. Documents are attributes of a posting, not postings.

**Which documents a line gets:** the non-zero support of `split_entry_document_weights()`. For a **split** entry that means only the documents that actually funded the line — the interest account shows the interest statement and not the two equipment invoices paid with it. An entry booking its counterpart to one line carries every document allocated to it, which is what the weights say too (empty map ⇒ weight 1).

**Verification:** the ledger's closing balance must equal the trial balance for the same account — two independent code paths, compared by the audit check "Ledger vs trial balance" (`design/vat.md`).

## Only a balance-sheet account has an opening balance

**Context:** A result account has no opening. Class 6/7 balances are appropriated to equity at close, which is why a trial balance never opens a class 6/7 account (`journal_trial_balance` takes its opening from `OUV` entries alone, and `trial_balance` opens result accounts at zero), and why the ledger index and `GET /export/ledger/{code}.xlsx` are period-scoped. A page that opened one at the sum of its earlier postings would carry prior exercises into the current one, and its closing figure would disagree with the year's trial balance, P&L, ledger index row and its own export.

**Decision:** the account-ledger page (`/dashboard/ledger/{code}?year=Y`, `dashboard_ledger`) resolves `account_type` alongside the label and, for `income`/`expense`, sets `opening_balance = 0` and shows no "Prior year entries" panel. Balance-sheet accounts open at the balance carried from the years before — their carry is real.

**The "Ledger vs trial balance" audit check does not cover this:** it runs both sides **inception-to-date** (`from_date=None`), where the cumulative TB period movement equals the cumulative ledger for a result account. The guard is a route test asserting no opening row on a class-6 account with prior-year postings, and one on a class-4 account in the same DB.

**Rule:** an opening balance is a balance-sheet concept. Any surface that carries one must scope it to classes 1–5; a result account starts each exercise at zero on every surface, and its closing figure must equal that exercise's trial-balance movement.

## The trial balance opens at the balances on its eve

**Context:** a trial balance is read as "where each account stood when the year opened, what moved, where it stands at the end", and SAF-T says so explicitly (opening/closing balances of the year). The OUV entries alone give that opening only in the takeover year: in every later year they would leave a building at its takeover value and a bank account whose closing disagrees with the balance sheet.

**Decision:**
- `trial_balance` with a `from_date` opens a balance-sheet account at its closing over every entry before the window (an OUV dated inside the window stays in the opening) and closes it at its balance on `to_date`, the balance sheet's. It computes this as the closing over everything up to `to_date`, less the window's movements.
- A result account (income/expense, 69/79 included; by code when the chart lacks it) opens at zero. The earlier years' result it carried opens on 141, `CARRIED_RESULT_ACCOUNT`, where `balance_sheet` groups it, so the opening balances. The trial balance stays raw-journal: no synthetic 670/450.
- `journal_trial_balance` is the form whose opening is the OUV entries alone. The BNB appropriation (the 69/79 movements and the 14 fallback) reads it.
- The integrity check compares a closed year's trial balance on the year's movements, which do not depend on how the opening is computed. Its diff keys are `closing_*`.

**Why:** SAF-T, the trial-balance exports, `GET /reports/trial-balance?from=`, the CLI and the snapshots all read this function, and the balance sheet carries the earlier results on 141 too, so the two agree account by account.

## An empty overlay is not automatically a no-op — say which kind it is

**Context.** komptine has a family of per-row overlay tables and
per-year recorded-decision sections: `account_vat_deductibility`,
`account_income_deductibility`, `filed_provision`, `sme_rate`, `liberalites`,
`small_company`, `fixed_assets.deduction_attestation`,
`fixed_asset_deduction_verdicts`. They share a posture — *the
fact is recorded, never assumed* — and they all ship empty.

**The trap.** "Ships empty" reads as "changes nothing", and for most of them it
does. For some it is the opposite: the empty state IS an answer, and it moves
figures.

**The two kinds, and both must be stated at the top of whatever introduces one:**

- **Additive overlay — empty is a strict no-op.** The table can only *add*
  information the computation did not have. `account_vat_deductibility` and
  `account_income_deductibility` are byte-identical to the pure-prefix
  behaviour with zero rows. `filed_provision` computes the provision as usual
  with no anchors. `small_company` = None changes no Cadre VI figure.
- **Corrective overlay — empty is the answer.** The column's absence is a
  *finding*, not a neutral default. `fixed_assets.deduction_attestation` is
  this: an asset with no attestation falls back to the ordinary 275U column.

**Rule.** Whatever introduces an overlay states which kind it is, in the first
lines of its docstring and of its `design/` entry, in those words. "Zero rows ⇒
byte-identical" is a claim to be made explicitly when true — and conspicuously
withheld, with the effect described, when it is not. A reader must never
have to infer it from the code.

**Why it matters beyond tidiness.** A corrective overlay that reads as additive
will be landed without re-verifying the figures it moves, and its effect will
surface later as unexplained drift in a filed year.

## The net-assets alarm bell is an audit warning, never a year-close gate

**Context:** art. 7:228 CSA (NV: net assets below ½ or ¼ of capital), art. 7:229 (below the €61.500 legal minimum) and art. 5:153 (SRL: negative net assets) each oblige the board to convene a general meeting and write a special report — a report that then belongs in the BizTax 275.1.B attachments. The board needs to know the year in which the net assets cross a threshold.

**Decision:** `audit._check_net_assets_alarm`, a global warning that names its years. Net assets per art. 7:212 = equity (rubrics 10–15, the year's result included) less unamortised formation expenses (20) and R&D (210); capital = rubric 10; the rule follows `company_info.legal_form` (`kap` / `app`, a missing value fails the check rather than guessing). **A closed year reads its current `year_snapshots` balance sheet** — the figures its accounts were filed on, and no remote recomputation (a live balance sheet costs tens of seconds per year) — only open years are computed live.

**Not a readiness gate.** The books are not wrong when the bell rings; the obligation is a procedure outside them. A company whose net assets stay under a threshold trips it every year, so as a year-close warning it would demand `force_warnings` on every close and teach the override. It lives on the audit surfaces instead.

## A rule changed after a deposit keeps its old form for the BNB-filed exercises

**Context:** komptine recomputes every year on every read — the dashboard, the integrity check against the year-close snapshot, the `prior_override` a later year derives from N-1, the fiscal chain that carries losses forward. A changed computation rule therefore moves the figures of an exercise that is already deposited at the BNB, and the year-close snapshot of that exercise "must keep matching the filed XBRL" (`year_close.close_year`).

**Decision:** such a rule keeps its old form for a calendar year of a BNB-filed exercise whose snapshot was frozen without it, `year_close.old_form_years(conn, rule)` (exercise-aware: the member years of a long first exercise are filed with its end year and read its snapshot). The snapshot records the rules it was frozen with (`metadata_json["rules"]`, `year_close.SNAPSHOT_RULES`, each with the moment it reached `master`, in UTC). A snapshot from before that record is read by what it holds where it can tell: its P&L kept 69/79 apart (`appropriation_rows` came with that rule) and showed 752 and 652 side by side, or a line of them below zero, which the net form never leaves (a reversal of 90 on 652 reads −90 on 652 gross, +90 on 752 net), or it did not. Its frozen trial balance is always gross and gives each account's signed amount for the year, which fixes both forms' lines: the P&L matching the gross lines is the gross form, matching the net line the net form (300.00 on 752 and 100.00 on 652 read 200.00 on 752 netted; a reversal of 90 credited on 652 reads 90 on 752 netted, −90 on 652 gross). One of them alone, or a trial balance without the lines the positions derive (older snapshots left them out), does not tell. Such a snapshot is read by when it was closed: before the rule no P&L was gross, after it every one was until snapshots recorded their rules. That reading assumes the installation ran the rule from the moment it reached `master`. One that upgraded later closed some snapshots after that moment with the older code: where such a snapshot's own figures cannot tell (one line of 752/652, or no trial-balance line for them), it is read as gross though it was netted. Its own year reads the same either way, so no integrity check shows it; only a window over several filed years, or a long first exercise, can net differently from what was deposited. Such an installation compares those windows with the deposits once upgraded, and reopens and closes the affected years again where they differ (a BNB-filed year is withdrawn first), so their snapshots record their rules. It matters beyond its year: a window over several filed years nets them together when all keep the old form (300.00 on 752 in 2024 and 100.00 on 652 in 2025 read 200.00 on 752), and a long first exercise is one deposit (300.00 / 100.00 over 2023 and 2024 read 200.00 / 0.00 netted). A filed year with no snapshot of its own reads the latest snapshot of its exercise. For the rules a snapshot does not show (the wrong-side rule, note 6.1.3, rubric 19, 66/76) its `closed_at` is read against that moment, to the second: #12 reached `master` at 17:40:22 UTC on 24 December 2026, so a close at noon that day was without it. A filed year with no snapshot keeps the old form. A year closed and deposited with the rule keeps the rule, so recording its filing, or the partners' approval of a partnership that owes no deposit, moves none of its figures. The guard sits in the rule itself, not in a display layer, so every consumer — the P&L, the fiscal engine and its loss chain, the balance sheet, Cadre I, the BNB sections and the `prior_override` derived from them — sees one consistent filed figure. With no BNB filing, or no affected posting in a filed year, the guard is never reached. This is the `filed_provision` posture applied to rules: a filed year is corrected by the next return or a sanctioned correction, never by recomputation. Six rules work this way: classes 69/79 stay out of the result (`reports._appropriation_split`), the wrong-side rule follows `accounts.is_contra_account` (`reports.filed_wrong_side_rule`), note 6.1.3 reads the 28x9 write-downs (`bnb.compute_annual_accounts`), rubric 19 sits inside 10/15 (`bnb._advances_as_deposited`), the non-recurring rubrics 66A/66B/76A/76B follow the legal chart (`bnb._non_recurring_split`), and the realised gains and losses 752/652 show gross (`reports._pretax_pnl`). Until January 2027 they kept the old form for every BNB-filed exercise, whatever its snapshot: recording the deposit of a year komptine had just computed with the rule changed that year's result and tax, and its snapshot no longer matched (#74).

**A dated rule** of the other kind keeps its old form only for the exercises deposited **before** the day it was introduced: an exercise deposited after that day was deposited with the rule and keeps it. The day is a constant beside the rule:

- `vat.VAT_LINE_RULES_SINCE` (`bnb_filed_calendar_years(conn, filed_before=…)`), for the VAT line rules of the payment-linked engine: two identical VAT lines of a document count twice, a sale line on a non-VAT grid stays out of the return, and once a payroll entity is set the VAT of a payment with no entity is kept in the trial balance. The guard sits in each resolver: `compute_vat_return`, `vat_grid_detail`, `compute_vat_accrual_comparison` and `journal.vat_expansion_atoms` (`tests/test_vat_rules_filed_years.py`).
- `write_downs.RULE_SINCE`, `vehicles.INACTIVE_CAR_RULE_SINCE` (an inactive car keeps the years it was held) and `biztax.FISCAL_RULES_SINCE` (the loss limit by period, its start-up exception, the investment-deduction rates of a company that is not small), on the ISoc return (`biztax_filed_calendar_years(conn, filed_before=…)`).

**A recorded rule** of the ISoc return does better than a date: a date says when a return was marked filed, not which computation it was filed from, so a return marked filed by an older version on or after the day would read the rule it never had. An ISoc return records the rules it is computed with when it is marked filed (`annual_filings.biztax_rules`, `year_close.BIZTAX_RULES`), as a snapshot records its own: a filed return lacking a rule keeps the form it was filed with (`year_close.biztax_old_form_years`), every return recorded before the record included, whatever its date; withdrawn and filed again, it takes the rules in force. A year is read in the form of its own filed return once that return is filed, and in the form of the return being computed otherwise (`vehicles.car_rate_year(…, read_by=…)`, `form_year`): a disposal's ratio reads what the earlier filed returns accepted, and a filed return that reads a year whose return is open keeps its own form. A change to a filing that would make another filed return read differently is refused by the filed-return judge (« A filed ISoc return is judged by its own figures », above); a withdrawal that would move a deposited exercise's provision is refused by the accounting one until `filed_provision` records it, which may be done while the return is filed. Two rules work this way: `car_rate_by_period` (a car's art. 66 rate goes by the year its taxable period begins in, `vehicles.period_start_year`) and `car_costs_shared_by_car` (a shared vehicle account adds back what each car's share does, `vehicles.car_cost_shares`). A BNB-filed exercise whose return is open gets them; the fill sheet then names the provision its snapshot holds until `filed_provision` records it (`biztax_fillsheet._deposited_provision_blocker`).

**When not to guard:** a change that brings the display back to what *was* deposited needs no guard.

## Page JavaScript escapes every value it puts into HTML

**Context:** Many pages build rows and detail panels in JavaScript: strings are concatenated and assigned to `innerHTML`. Jinja's autoescape protects what the template renders on the server; it does nothing for a string the browser assembles. Bank lines (counterparty, free and structured communication, references), invoice fields, file names and server messages all go into those strings, and third parties write them: a free communication is whatever the sender of the money typed, and unescaped it would run as script in the session of the user who expands its row. Escaping `<` and `&` alone is not enough, because the same values also land in attribute values.

**Decision:** `base_ledger.html` defines `escHtml(v)` in `<head>`, before any page script runs: `& < > " '` become entities, `null` and `undefined` the empty string. Each page's helper (`escapeHtml`, `esc`, `_escapeHtml`) is a one-line delegate to it. Every value from data that reaches `innerHTML` goes through it, in text and in attribute values alike; an id placed in a URL goes through `encodeURIComponent`.

**Data reaches the script as JSON.** A value the template hands to a script is written with `| tojson` (`{code: {{ a.code | tojson }}, label: {{ a.label | tojson }}}`), never as `"{{ a.label }}"`. The quoted form arrives already HTML-escaped: the page's `escHtml` would then show « d&#39;établissement » for every apostrophe, and a backslash or a newline in the value would break the whole script. Escaping happens once, where the HTML is built.

**No text in an inline handler.** The browser decodes an `on…=` attribute before it compiles it, so the template's HTML escaping does not hold inside a handler's JavaScript: `onsubmit="return confirm('Delete rule for {{ r.entity_name }}?')"` loses its confirmation at the first apostrophe, and a crafted name runs as script. Text goes into a `data-` attribute and the handler reads `this.dataset`; a handler's source holds ids and years only (a test lists them). The same holds for a handler that page JavaScript builds: `'onclick="f(\'' + escHtml(code) + '\')"'` gives the quote back to the script, so the value goes into a `data-` attribute there too. `| tojson` is no way out either: it writes a string between double quotes, which end the attribute. A value put into a URL path goes through `encodeURIComponent`: a file id read from the query string and pasted into `/files/<file_id>/parse` could otherwise send that POST to another route (`file_id=../journal/…`).

**An exception's text is text.** A dashboard route that refuses with the message of the exception it caught answers `PlainTextResponse`: the message quotes what was typed or uploaded (a joint-committee number, a file name), and as `HTMLResponse(str(exc))` that input would become markup in the user's own session. The one refusal that keeps HTML, for its line breaks (the 275U's list of blockers), goes through `html.escape` before `\n` becomes `<br>`.

**Rule:** In a template's JavaScript, whatever is concatenated into HTML is either a literal, a number the script computed itself (`toFixed`, `.length`), or wrapped in `escHtml`. A server message (`detail`) is data too: it echoes input. Use `textContent` when a node holds text only. Do not write a second escape helper: delegate to `escHtml`. Tests check that every page helper delegates, that the helper loads before the page scripts, that the script data is JSON, that no handler takes text (neither `{{ … }}`, `| tojson` nor an escape helper's output) and that no dashboard route answers an exception's text as HTML.

**Why not a Content-Security-Policy instead:** the templates carry inline scripts and `on…=` handlers, so a policy strict enough to stop an injected script would stop the pages. The headers komptine does send are in `design/auth-and-sessions.md`.

## An Excel export stores text as text, never as a formula

**Context:** openpyxl stores any string that starts with `=` as a formula. komptine writes no formula of its own, so such a cell is always data — a counterparty name, a bank communication, a document number — and a third party wrote it. The exports go to other people, accountants first: the formula would run on their computer when they open the file.

**Decision:** Every writer of `excel.py` saves through `_save_workbook`, which turns each formula cell into a string cell before the save. The text is stored exactly as written: nothing is prefixed and nothing is stripped, so the export still shows what the books hold. In an `.xlsx` only a leading `=` makes a formula; a string that starts with `+`, `-` or `@` is already a string cell.

**Rule:** No workbook is saved outside `_save_workbook` (a test counts the saves in `excel.py`). A writer that one day needs a real formula sets it after the guard, on a cell it names — never by letting data through.
