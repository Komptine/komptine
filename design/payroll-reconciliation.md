# Payroll Entity Reconciliation

## Problem

Social secretariats combine two distinct cash flow streams into a single entity relationship:

1. **Salary payments** — monthly bulk transfers ("SALAIRES <secretariat> YYYY/MM <affiliation no.>") that bundle net wages, employee ONSS, employer ONSS, and précompte professionnel into a single bank transaction. No individual invoice corresponds 1:1 to these amounts.

2. **Service fee invoices** — monthly invoices for management fees (frais de gestion Secrétariat Social), subject to 21% VAT, often bundled with payroll cost declarations at 0% VAT on the same document.

The document-bank matching engine is designed for 1:1 or M:N relationships where document totals should reconcile to bank transaction totals. Payroll entities break this assumption: the salary TXs contain wages (no invoice), and the invoices mix service fees (small, VAT-bearing) with payroll declarations (large, informational). Forcing partial allocations would flood the allocation audit with warnings and misrepresent the nature of the relationship.

## Decision

The payroll entity is excluded from the document-bank matching workflow entirely. Reconciliation happens annually through two mechanisms:

1. **Payroll entity designation** — a `payroll_entity_id` entry in the `company_info` key-value table identifies the company's payroll provider. This entity is filtered from auto-matching, the unmatched-by-entity report, and matching warnings. Documents and bank TXs remain in the system but are not expected to match individually.

2. **Annual wage reconciliation with booked VAT** — a dedicated section on the year-end page where the user validates total payroll charges against external references (Jaarsynthese), enters the wage breakdown into proper PCMN sub-accounts, and **books the management fee VAT** as a real journal entry. Cross-year timing differences are handled via accruals/deferrals.

3. **Documents are the source of truth — no balancing plug.** The wage breakdown is built **from the payroll documents** (pay slips, Jaarsynthese, fee invoices), never from "whatever sits on account 62". `create_wage_redistribution()` credits 62 for the **documented total** (sum of the lines); it does NOT read the 62 balance to size the entry, and it never requires the lines to match that balance. Whatever balance remains on 62 after booking is returned as `residual_62` — a **finding**, not an error to absorb. `wage_reconciliation()` confronts the documents with the cash three ways: (a) every pay slip is amount-matched against bank transactions of *any* entity, so a wage paid under a wrong entity or to a wrong account is still found (it would be invisible to a balance-based check); (b) payroll-entity cash booked outside 62 is listed; (c) the 62 period residual is computed. Every gap item must be **investigated, explained, and validated by the user** — validated explanations are persisted in `wage_reconciliation_waivers` (who, when, why); unexplained items stay on the year-end page until resolved by a real correction (a rebook, or a timing entry tied to named documents) or an explicit waiver. An entry forced to equal the 62 balance, with the gaps absorbed into derived "timing" figures, is prohibited: it would validate the books against the books.

## Design

### Payroll entity designation

The payroll entity is stored as a company-level setting in the `company_info` key-value table:

```sql
INSERT INTO company_info (key, value) VALUES ('payroll_entity_id', '42');
```

This is a company configuration choice ("who is our social secretariat?"), not a property of the entity itself. The `company_info` table stores per-company config (e.g. `bank_accounts` JSON for `/guide`).

Exclusion points:
- `find_match_candidates()`: skip candidates where either side's entity is the payroll entity
- `unmatched_by_entity()`: filter the payroll entity from results
- `_check_unmapped_documents()`: suppress warnings for payroll-entity docs
- `allocation_audit()`: exclude payroll entity from over/partial allocation checks
- `expand_entry_vat()`: skip expansion for bank TXs belonging to the payroll entity
- `vat_expansion_adjustments()`: exclude payroll entity bank TXs from all three UNION ALL branches (allocations, implied VAT)
- `compute_vat_return()` / `vat_grid_detail()`: same exclusion — payroll entity allocations are filtered from VAT return computation

Implementation: a helper `_payroll_entity_id(conn) -> int | None` reads from `company_info`. All filtering queries add `AND entity_id != ?` (or skip if no payroll entity is configured).

### VAT expansion exclusion for payroll bank TXs

Payroll bank payments to account 62 bundle wages (no VAT), director fees (no VAT), and service fees (with VAT) into a single amount. Documents may still be allocated to these bank TXs for tracking purposes, but their VAT lines must **not** flow through the automatic VAT expansion or VAT return computation.

**Why**: The VAT expansion derives 411/451 entries proportionally from the allocated document's VAT lines onto the journal entry's expense account. When the expense account is the 62 transit account (which gets fully redistributed at year-end), the expansion inflates account 62 with phantom VAT adjustments. The VAT on payroll service fees is instead handled via the annual wage breakdown, where the user verifies the total against the Jaarsynthese and books a real OD entry for the VAT reclassification.

**Mechanism**: `journal.vat_expansion_atoms`, which `expand_entry_vat()` and `vat_expansion_adjustments()` read, leaves out the bank TXs whose `entity_id` is the payroll entity; `compute_vat_return` and `vat_grid_detail` add the same SQL filter. A TX with no entity is not the payroll's. The entry_document_links branch (OD entries) is NOT filtered — that's how the wage breakdown VAT enters the system.

**Key invariant**: documents allocated to payroll bank TXs are visible for tracking and audit but have no VAT consequences. Only documents linked to the wage breakdown OD entry via `entry_document_links` contribute to the VAT return.

### VAT handling: booked through the wage redistribution

The payroll entity's documents are not trusted individually for VAT — they may contain duplicates, gaps, or parse errors, and are filtered out of the VAT return by `payroll_filter`. Instead, the user verifies the annual management-fee VAT total against the authoritative Jaarsynthese and **books it as a real journal entry** through the wage redistribution (`wage_redistributions`).

#### How it works

`create_wage_redistribution()` accepts optional `vat_lines`, each `{vat_grid_code, base_amount, vat_amount}` (grid must be a purchase input grid: 81/82/83). For each VAT line the OD entry books a **real debit to 411 (TVA à récupérer)** for the VAT amount, and the line is persisted in `wage_redistribution_vat`. The caller therefore enters the expense sub-account lines (e.g. 6184 honoraires secrétariat social) **net** of this VAT; the auto-generated 411 debit makes up the difference against the gross 62 balance, so the entry still balances:

```
620  Rémunérations        40 000.00
621  Cotisations ONSS     10 000.00
6184 Honoraires secr. soc. (net)   1 500.00
411  TVA à récupérer         315.00   ← auto-booked from vat_lines (grid 82)
62                           -51 815.00
```

#### Storage

```sql
CREATE TABLE wage_redistribution_vat (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    redistribution_id INTEGER NOT NULL
        REFERENCES wage_redistributions(id) ON DELETE CASCADE,
    vat_grid_code TEXT NOT NULL,   -- 81/82/83
    base_amount TEXT NOT NULL,     -- grid base (excl. VAT)
    vat_amount TEXT NOT NULL       -- deductible VAT → grid 59
);
```

#### Integration with `compute_vat_return()` and `vat_grid_detail()`

Both read the stored VAT lines via a join to the redistribution's OD entry, filtered by the entry's `entry_date`:

```sql
SELECT wrv.vat_grid_code, wrv.base_amount, wrv.vat_amount
FROM wage_redistribution_vat wrv
JOIN wage_redistributions wr ON wr.id = wrv.redistribution_id
JOIN journal_entries je ON je.id = wr.entry_id
WHERE je.entry_date >= ? AND je.entry_date <= ?
```

The base goes to grid 81/82/83 and the (fully deductible) VAT to grid 59. **Recognition: the whole amount lands in the period of the redistribution OD entry (dated Dec 31 → Q4)** — not spread across quarters. This ties the return exactly to the booked entry and avoids fractional-cent spreading.

To avoid double-counting in grid 59, `vat_grid_detail`'s standalone-411 branch (which surfaces real 411/451 movements) excludes journal entries belonging to a wage redistribution (`je.id NOT IN (SELECT entry_id FROM wage_redistributions)`); those 411 lines are surfaced — with their grid base and VAT — by the dedicated wage-VAT branch instead.

#### Why a real 411 line (not read-time derivation)

Normally VAT is derived at read time from `document_vat_lines` (no 411 lines stored). The payroll case is the deliberate exception: there is no trustworthy document chain to derive from (the docs are excluded), so the verified VAT is booked as a real, auditable OD movement on the VAT B/S account. This makes the 411 (TVA à récupérer) balance correct on the balance sheet and visible in the ledger, while the `wage_redistribution_vat` metadata drives the VAT return grids.

### Cross-year timing

The accrual system (`create_accrual()`) handles a payment that falls in another year than the wages it pays: the user identifies the cross-year TXs and creates accruals for 100% of their amount. No separate mechanism is needed.

### What the matching flow keeps doing

The excluded entity is filtered from **auto-matching** and **matching reports**. But:

- **Manual matching** still works if the user explicitly wants to link a specific doc to a specific TX
- **Booking** (`auto_book()`) still works: salary TXs are booked to account 62 via counterparty rules
- **Entity resolution** still works: TXs still get `entity_id` set via alias matching

### Where it lives

| Area | Role |
|---|---|
| `company_info` | `payroll_entity_id` |
| `matching.py` | Filters the payroll entity from auto-match, the unmatched report and the warnings |
| `wage_redistribution_vat` table | Management-fee VAT grid lines (grid code, base, VAT) per redistribution |
| `vat.py` | Wage-redistribution VAT in `compute_vat_return()` / `vat_grid_detail()`, recognized in the redistribution entry's period; guards the standalone-411 branch against double-counting |
| `year_close.py` | `create_wage_redistribution(..., vat_lines=)` books a real 411 line and stores the VAT grid lines; `get`/`delete` handle them |
| `dashboard.py` + `year_end.html` | Management-fee VAT inputs on the wage-redistribution form |
| `api.py` | `WageRedistIn.vat_lines` accepted by `POST /wage-redistribution` |

## "Did this company pay wages that year?" is asked, never derived

The audit check "Wage redistribution" fires on activity on the lump account **62** and demands the annual ventilation. Some years legitimately need none: a company with no staff can still pay the social secretariat, on the same account, in the same direction, to the same counterparty.

**The exemption may never be read off the ledger.** A gate on "this year shows no remuneration (no 620 activity)" is circular: 620/621/623 lines are written *by the redistribution*, so the condition is "this year has no redistribution" restated, and it passes precisely the years the check exists to catch.

No other ledger signal separates the two cases either:

- **Pay-slip documents** — real payroll years can hold no keyword-classifiable pay slip among the payroll-entity documents.
- **Net wages paid to named individuals** — a company may pay its wages through its social secretariat only, so no individual payee appears at all.
- **Volume** (a single small payment vs. many payments) — an arbitrary threshold in an audit rule is a guess waiting to be wrong.

Whether a company employed anyone is a fact about the world, and komptine models no employee register. So the question is **put to the user** and the answer stored the way every other payroll gap is: with a reason and a validator, in `wage_reconciliation_waivers` under `item_type = 'no_payroll'`, `ref_id = '62'` (`declare_no_payroll_year()` / `load_no_payroll_declaration()` / `clear_no_payroll_declaration()`; CLI `komptine wage no-payroll|clear-no-payroll|status`; API `POST/DELETE /wage-reconciliation/no-payroll`). The check then reports the year as *declared payroll-free by <who> — <reason>*, so whoever reads the year finds the reason beside it.

The declaration is deliberately **not** guarded by the closed-year lock: it is read-time metadata that moves no figure. It **is** refused for a year that already carries a redistribution (that entry is the company saying it had payroll) and for a year with no class-62 activity (nothing to explain). The generic `create_wage_reconciliation_waiver()` refuses the type so those guards cannot be bypassed — one writer per fact.

Two states resolve a year without any answer at all: a redistribution exists, or the year is **still running** (the ventilation is a year-end entry, so the current year is not yet late — derived from the calendar, never from the books). Everything else is reported, per year, with the amount seen.

### The declaration answers the 62 residual itself

The declaration exempts the *audit check*, and `wage_reconciliation()` reads it too. Items are paired with waivers by `(item_type, ref_id)`, and the residual is keyed `("residual", "residual")` while the declaration is keyed `("no_payroll", "62")`: pairing alone would never match them, and a year declared payroll-free would keep reporting its 62 balance as an unexplained residual. The guards above make that the normal case, not an edge case: a declaration is refused for a year with no class-62 activity and for a year that already carries a redistribution, so every legitimate declaration sits on a year whose whole 62 balance *is* the residual.

`wage_reconciliation()` treats a 62 residual as explained by the declaration(s) of the exercise's member years — read per **calendar** year, since `declare_no_payroll_year()` deliberately does not normalise to the exercise, so the exercise-keyed `waivers` map would not hold them.

⛔ **The cover is capped at the amount DECLARED**, not at whatever the residual has since become. 62 cash appearing after the answer was given is a gap that answer does not reach: the item stays unexplained and its detail names the shortfall (`declared payroll-free for X, which leaves Y unexplained`). The declaration is an answer about a sum the user saw, never a standing licence to absorb account 62. The residual is still reported in `residual_62` either way — explained, never erased.

The explained entry carries the declaration row as its waiver, so the page shows the reason and validator; the per-item **Revoke** button is suppressed for it, because withdrawal belongs to `clear_no_payroll_declaration()` via the declaration panel's own control.

**One writer per fact, on the way out as on the way in.** Hiding the button is presentation, not a guard, so `delete_wage_reconciliation_waiver()` **refuses** a `no_payroll` row outright — mirroring `create_wage_reconciliation_waiver()`, which refuses the type. The declaration is stored as an ordinary waiver row: without the refusal, `DELETE /wage-reconciliation/waiver/{id}` would delete the company's standing "this year paid no wages" answer through a route that neither names it nor runs its guards, leaving the year silently un-answered again. The refusal names the three correct surfaces (`clear_no_payroll_declaration(conn, Y)`, `komptine wage clear-no-payroll --year Y`, `DELETE /wage-reconciliation/no-payroll/Y`) and reaches the UI as a 400 through the global `KomptineError` handler. Both revokers share the internal `_delete_wage_waiver()`, the delete-side twin of `_insert_wage_waiver()`, so the dedicated writer is not locked out by its own guard.

## The reconciliation window is the fiscal exercise, not the calendar year

`wage_reconciliation()` reconciles over the **fiscal exercise** the requested year belongs to (`biztax.exercise_for_year`, i.e. `company_info.pnl_year_groups`), and keys waivers to that exercise's **END year**. For every ordinary year this is the calendar year; it matters only for a merged long first exercise.

The reason is structural: the ventilation is **one year-end entry covering the whole exercise**. The `Ventilation rémunérations` of a merged two-year first exercise is dated on its last day and clears the 62 cash of both halves at once. Reconciled per calendar year, that single fact necessarily splits into two equal-and-opposite residuals — the first year shows a balance on 62 and the second year the same amount with the opposite sign — neither of which is a gap, and both of which invite a correction that would break the other half. A residual is only meaningful over the period the ventilation actually covers.

The waiver namespace follows the same rule for the same reason. Waivers are keyed by year, so with two member years each reporting the exercise's items there are two places to file one explanation, and the year the user happens to be looking at would decide which: a payment of the **first** year (a registration fee, say, correctly not payroll) could be waived under the **second**, because the second year's page is the one that shows it. The first year's page would then re-report an item already investigated and explained. `create_wage_reconciliation_waiver()` therefore normalises `year` to the exercise end year, so a waiver lands in the namespace it will be read from whichever half wrote it. `declare_no_payroll_year()` deliberately does **not** normalise: "did this company pay wages in year Y?" is a genuinely per-year question with per-year guards.

The window comes from `pnl_year_groups`, the source the BizTax cadres use for the same reason (see `design/biztax.md`), in `wage_reconciliation()` and on the dashboard alike. It is never parsed out of the redistribution entry's description (`"Ventilation rémunérations 2018–2019"`): a human-typed string would decide a window, and a member year owning no redistribution row would get no window at all — the calendar fallback would then report the exercise's own ventilation as a gap.

## The redistribution checksum compares net movement on 62, not the debit column

The year-end page's "Redistribution total: X = theoretical" checksum asks one question: *does the ventilation clear exactly what sat on account 62?* The comparable quantity is therefore the entry's **net movement on 62** (its credit to that account), which is what the template says it shows ("Redistribution entry #N credits 62 for …").

`_compute_wage_debug` therefore never sums the entry's **debit column**. The breakdown is not one-sided: alongside the gross expense debits (620/621/623/6184/6185) it carries a 411 debit for the VAT paid through the social secretariat, and **credit** lines for the 740/744 subsidies and ONSS *réductions premiers engagements*, and for the 44x/45x provisions. Every one of those credits would inflate the total, and the checksum would turn red on entries that clear their theoretical to the cent.

A checksum that is red on correct entries is worse than no checksum: it trains the reader to scroll past the one place a real shortfall would appear. The net is taken over the 62 lines specifically (credit − debit) rather than netting the breakdown, so the figure means "what left account 62" by construction.

## Alternatives considered

**Direct document VAT path**: Extend `compute_vat_return()` to pull VAT directly from unmatched payroll-entity documents. Rejected because document data may contain duplicates, missing invoices, or parse errors — the Jaarsynthese is the authoritative source, and manually verified amounts are more reliable.

**Match everything partially**: Force partial allocations between salary TXs and payroll docs. Rejected because it creates persistent partially-allocated warnings, misrepresents the relationship, and doesn't solve the wage breakdown need.

**Implied VAT on salary TXs**: Use `bank_transaction_implied_vat` to inherit VAT from fee invoices onto salary TXs. Rejected because implied VAT requires same absolute amount between source and target, which never holds for salary vs fee invoice amounts.

**Boolean flag on entity**: Add `exclude_from_matching` to the `entities` table. Rejected because this is a company-level configuration choice ("who is our payroll provider?"), not an intrinsic property of the entity. The `company_info` key-value store is the right place for per-company settings.

**Category-based exclusion**: Use entity category to drive matching exclusion. Rejected because the decision to exclude is a deliberate per-entity accounting choice — other entities in the same category (e.g. a second social secretariat that only handles fee invoices) might not need exclusion.
