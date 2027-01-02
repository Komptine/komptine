# VAT System Design Decisions

Design decisions related to the Belgian VAT system: journal storage, VAT expansion, grid codes, and foreign VAT handling.

## Recording an external receipt after close

JSON import and individual edits can record a dated SPF return after fiscal close or BNB filing. An undated empty marker still needs an open year. Import preserves the marker's id and refuses to replace a filed return, including a dated nil return. Quarters prepared by komptine keep their dedicated filing writer. The audit log records the operator, timestamp, row id, field changes and reason. A source note supplied with the change records its basis.

Close and integrity checks both use the four computed quarterly returns. The external receipt changes the submitted side of reconciliation and can inform deduction time-bar analysis. It creates no journal entry or write-off. The dashboard shows escaped source notes below the reconciliation table.

## A VAT period is checked before any quarter is expanded

`vat.check_vat_period` (year 1971 — Belgian VAT in force — to five years from now; quarter
1–4, month 1–12; type `quarter` or `month`) runs at the top of `compute_vat_return`,
`reconciliation_summary`, `vat_filing.prepare_return` and `record_filing`, and the two loops
over quarters (`vat._iter_quarters`, `vat_filing._covered_quarters`) check their own end year.
Both loops build one item, and `prepare_return` one query, per quarter from the start: with no
end to komptine's filing, `year=999999` would run millions of iterations on a server worker, and
the `lecteur` role reaches these reads. Five years ahead, not one: a return
prepared over a deduction's time-bar names a year that far ahead (`tests/test_vat_filing_record.py`).
A rejected period answers 400 (`ValidationError`).

## Gross 2-line journal entries with read-time VAT split

**Context:** Belgian accounting requires VAT to appear on separate 411/451 lines. The system stores journal entries as 2-line gross (bank ↔ target account) and derives the VAT split at read time from `document_vat_lines`.

**Decision:** No 411/451 lines in stored journal entries. `expand_entry_vat()` derives the split per-entry; `vat_expansion_adjustments()` derives batch adjustments for aggregate reports. API endpoints return expanded lines by default (`?raw=true` for stored gross).

**Why:** The VAT split depends on `document_vat_lines`, which can be corrected after the fact (e.g. wrong VAT rate on a document). Storing 411/451 lines would require cascading updates whenever a document's VAT lines change. The 2-line gross format also simplifies the booking engine — `book_bank_transaction()` doesn't need to know about VAT at all. See also "Derived entries are computed at query time, never persisted."

**Trade-off:** Every report and API response that shows journal entries must apply expansion. Forgetting to expand (or expanding incorrectly — see "VAT expansion net-result adjustment is P&L-only") produces wrong numbers silently.

## Derived entries are computed at query time, never persisted

**Context:** VAT splits (411/451 lines) and fixed-asset depreciation are not stored as journal entries. They are computed on the fly by `expand_entry_vat()`, `vat_expansion_adjustments()`, and `accumulated_by_account()`.

**Why:** Persisting derived entries creates a sync problem — any change to a document's VAT lines or a fixed asset's schedule would require cascading updates to journal entries. Computing at read time guarantees consistency with the source data and avoids stale derived state.

**Trade-off:** Reports are slightly more expensive to compute, and the expansion logic must be applied consistently across all report paths (trial balance, P&L, balance sheet, ledger). Every new report that touches VAT or depreciation must use the same expansion functions.

## A split entry's documents are apportioned across its lines, not broadcast to each

**Context:** The gross 2-line convention assumes a bank entry books its counterpart to *one* account. It does not have to: komptine supports splitting a payment (partial capitalisation — a machine and its installation on 230, the maintenance contract billed with them on 611; the interest and insurance of a supplier credit carved out onto 6501 and 616). Nothing in the schema associates a document with a *line* — `allocations` links a document to the bank **transaction**, `entry_document_links` to the **entry**.

**Problem:** Applied to *every* expandable line, the whole document set would multiply base and VAT by the number of lines: a payment split *n* ways would expand to *n* times its amount in debits against a single credit, the split accounts could show **negative** in the trial balance, and 411 would carry *n* − 1 spurious copies of the payment's VAT — in every report, not just the on-screen entry.

**Decision:** `apportion_document_weights()` is the single rule, and every path goes through it:

1. a document whose allocated amount equals the sum of an **unambiguous set** of lines is bound to those lines, split among them by their own amounts. The search runs smallest set first, so a document equal to one line binds to that line rather than to some larger combination that happens to reach the same total;
2. everything left over is spread across the still-unbound lines pro rata by their share of the unbound total.

Each line then carries its own slice plus its own undocumented remainder, and resolves VAT deductibility against **its own** account (a split entry can mix a deductible expense with a capped one).

**Why binding before pro rata:** pro rata alone is exact whenever the documents share one VAT rate and the entry is fully documented. It is *not* exact in two shapes:

- **part of the payment is undocumented** — a payment of one invoice plus a small undocumented extra would smear part of the invoice's VAT onto the extra line and understate the invoice's own account. A single-line match fixes it.
- **the documents do not share a rate** — e.g. one payment of €28,330 for two 21 % invoices, a machine (€20,000 + VAT) and its installation with a year's maintenance (€2,000 + €1,000 + VAT), plus a VAT-exempt statement for the credit that financed them (€400 interest, €100 credit insurance), booked 230 €26,620 (the machine and its installation), 611 €1,210, 6501 €400 and 616 €100. No document equals a single line, and the statement equals 6501 + 616 *combined*, so single-line matching alone leaves everything to pro rata, putting part of the machine invoices' VAT onto two lines that legally carry none. Subset matching binds the statement to the pair, the two invoices spread over 230 and 611, and the entry lands exactly.

The equality test is what komptine's own splitting workflow leaves behind, so it is meaningful evidence rather than a coincidence — and binding aborts as soon as a set size yields more than one candidate, so a coincidence never decides the split; pro rata does. Subsets are enumerated exhaustively, capped at `_MAX_SUBSET_SEARCH_LINES` (12) counterpart lines.

**VAT charged where none was due:** compensation for damage — moratory interest, a contractual penalty clause, damages — is not consideration for a supply, so it is outside the scope of Belgian VAT: VAT charged on it was never legally due and is never deductible. Such a document is recorded with its whole gross as base at 0% on the non-VAT grid `OTHER`; its gross and its journal booking are unchanged, because an irrecoverable VAT charged in error is simply part of the cost, and the amount stays out of the recoverable-input-VAT analysis.

**Why not an explicit document↔line link:** it would make the inference unnecessary, but the user would have to record it on every split booking. The apportionment is a read-time rule that asks nothing of them.

**Invariant:** every document is distributed exactly once and in full, so the expanded entry nets to the cash leg.

**The ordinary entry:** `split_entry_document_weights()` returns an empty map for a ledger whose entries each have a single expandable line, and every consumer falls back to a weight of 1.

**Shared rounding:** `expand_entry_vat()` renders the same `vat_expansion_atoms` as the aggregate reports. It groups the resolved atoms by posting, rate and purchase/sale VAT account, and subtracts their sum from the stored gross posting, preserving its undocumented remainder and non-deductible VAT. The entry balances without moving a rounding residual between lines. Register overrides are applied once per entry/account by the resolver, then rounded per document VAT atom: two postings on one asset account share one cap, and two same-rate atoms are rounded before their display grouping. The entry-scoped resolver does not restrict recognition dates, so a payment still displays VAT recognised in another year; it keeps the resolver's payroll, opening-entry and dated filed-year exclusions.

## The VAT return resolves deductibility per line, like the accounts

**Context:** the rule above says each line resolves VAT deductibility against **its own** account. The return must follow it as the trial balance does: a €121 restaurant invoice and a €121 maintenance invoice paid together (booked 6130 + 6110) give €21 of input VAT, the maintenance's, in the accounts and in the declaration. One rate per *entry* would fail in three ways, all silent: the split entry, the entry mixing two differently capped lines (6130 at 0 % and 6141 at 35 %), and a chart that books under a longer code than the capped prefix (a car on `241000`).

**Decision:** `journal.expansion_document_shares(conn, entry_ids)` returns `(entry id, document id) → ((share, account code), ...)` — the document's side of the same apportionment, defined for **every** entry, not only the split ones (a single expandable line yields that account at a full share, so the two views agree by construction). `vat.document_deductibility_rates` averages the lines' rates by share and hands one rate per `(entry, document)` to the three consumers: `compute_vat_return`, `vat_grid_detail` and `compute_vat_accrual_comparison`.

**Why a share-weighted rate rather than per-line cents:** the return declares a document, not a posting — one base and one VAT amount per invoice line — so the deduction is quantized once, at document grain, exactly as INTERVAT expects. Where a document binds to a single line (the common split shape) the weighted rate *is* that line's rate, so the return and the trial balance agree to the cent; where pro rata blends two rates they can differ by a cent, a rounding-granularity trade-off. Shares are renormalised before averaging: a pro-rata share is an exact fraction, so a set of them sums to 1 only to `Decimal`'s working precision, and multiplying by 0.999…9 could otherwise shift a cent.

**Direct and implied documents are apportioned separately.** The shared atoms and the per-entry view count *both* branches, as does the aggregate return. A transaction carrying its own invoice **and** an implied link (a fuel payment on 6140) would otherwise find no share for the inherited document and deduct it in full.

**Only capped entries are resolved, and the map is period-independent.** An entry with no line on a `DNA_VAT_DEDUCTIBILITY`-prefixed (or overridden) account deducts in full, which is what the caller's default already says — so `_capped_entry_ids` narrows the ledger-wide lookup to those entries first. The resulting map does not depend on the period, so the three round trips it costs are paid once: `compute_vat_return`/`vat_grid_detail`/`reconciliation_summary` take a `_cache` dict, threaded by the VAT dashboard page and `year_close`'s four-quarter loops. Resolved per period, it would add its round trips to *every* quarter of a reconciliation page.

## VAT expansion net-result adjustment is P&L-only

**Context:** Journal entries are stored as 2-line gross (bank ↔ target account). VAT is derived at read time from `document_vat_lines` via `vat_expansion_adjustments()`. The expansion subtracts VAT from the target account and adds it to 411, where input and output VAT are consolidated (the net is presented as 411 or 451 by its sign).

**Problem:** The balance sheet's net-result line (`Résultat de l'exercice`) needs a VAT correction because the P&L query reads gross amounts, but not for all of the extracted VAT:

- For **expense** accounts, the P&L query sees the gross amount and the correction is needed: gross 121 → base 100 + VAT 21 to 411.
- For **asset** accounts (class 1-5, e.g. 221 Constructions, 240 Mobilier), the P&L query sees nothing. The VAT move from 221→411 is purely within the balance sheet (asset to asset). Including that VAT in the net-result adjustment would inflate equity with no corresponding asset-side change, breaking the balance.

**Decision:** `vat_expansion_adjustments()` returns two sets of 411 totals:
- `d411/c411` — from all account types, used for the 411/451 balances on the balance sheet and trial balance
- `pnl_d411/pnl_c411` — from expense/income accounts only, used for the net-result correction

**Rule:** Any code that adjusts P&L or net-result for VAT expansion must use the `pnl_*` values, never the full totals.

## No 411/451 opening balances

**Context:** A filed XBRL shows zero balances for 411 (TVA à récupérer) and 451 (TVA à payer). Opening balances do not include derived VAT accounts.

**Why:** VAT receivable/payable at year-end is settled via the VAT return. The opening balance reflects the post-settlement state. VAT expansion derives 411/451 from current-period transactions only.

## Foreign VAT is not reclaimable

**Context:** Documents from foreign suppliers may carry non-Belgian VAT rates (e.g. 19% German, 20% French).

**Decision:** Only Belgian rates (6%, 12%, 21%) flow into the VAT return. Documents with foreign VAT rates must have their `document_vat_lines` zeroed out — the VAT amount is treated as part of the expense, not as a reclaimable receivable.

**Why:** Belgian VAT returns only report domestic input/output VAT. Foreign VAT reclaim is a separate cross-border procedure (not implemented). Letting foreign VAT into 411 would overstate the reclaimable balance and produce incorrect grid 59/71 figures.

## Autoliquidation vs irrecoverable foreign VAT

**Context:** Both autoliquidation (reverse charge) and irrecoverable foreign VAT result in `vat_rate = 0` and `vat_amount = 0` on `document_vat_lines`, because the "Foreign VAT is not reclaimable" rule zeroes out non-Belgian rates at parse time. But they require different VAT return treatment.

**Two cases, same stored rate:**

1. **Irrecoverable foreign VAT** — supplier charged local VAT (e.g. 20% French hotel, 24% Greek car rental) which was zeroed during import. The foreign VAT is folded into the base amount. The expense stays on grid 82/83 at 0%. No Belgian VAT to self-assess — the service was consumed abroad.

2. **Autoliquidation (reverse charge)** — the supplier billed without VAT and the declarant owes it: intra-EU B2B (goods/services) or domestic co-contractor works received. The VAT line keeps `vat_rate = 0` and `vat_amount = 0` (nothing was charged), but `vat_grid_code` is set to 86 (intra-EU goods), 88 (intra-EU services), or 87 (co-contractor received + other reverse charge). The self-assessed Belgian VAT (21% of the base) is **derived at report time** by `compute_vat_return()` — tax due flows into grid 55 (from 86+88) or grid 56 (from 87), and the *deductible fraction* into grid 59 — a net wash in grid 71 when the expense account is fully deductible. Document headers (`amount_incl_vat`) stay unchanged since the self-assessed VAT was never invoiced. The three grids (86/87/88) differ only in which box the base and its VAT due land on.

**How to distinguish:** The original invoice determines the treatment. An invoice that says "autoliquidation", "reverse charge", "article 196/44", or shows 0% with an EU VAT number is reverse charge → grid 86/87/88. An invoice that charged a local rate (20% TVA, 19% MwSt) had its foreign VAT zeroed and folded into the base → stays grid 82. The grid code is the sole marker.

**Rule:** To correct a document from irrecoverable (82) to autoliquidation, change only the `vat_grid_code` to 86, 87, or 88. Do not change `vat_rate` or `vat_amount` — the self-assessed VAT is derived, consistent with "Derived entries are computed at query time, never persisted."

## Reverse-charge box mapping (55/56 split, grid 45 sale-only, deductibility-scaled 59)

**Decision:**
- Official box split, derived in `_finalize_derived_grids` (and per-line in `vat_grid_detail`): **grid 55 = 21% × (86 + 88)** (intra-EU), **grid 56 = 21% × 87** (co-contractor received / other reverse charge). Grid 45 is the declarant's own co-contractor **turnover** — the customer owes that VAT — so it never generates 55/56 and is a sale-only grid, absent from `PURCHASE_GRIDS`: incoming co-contractor works go to 87.
- **Grid-59 deduction is deductibility-scaled**: accumulation tracks `Σ base × deductibility` per box group (86+88 vs 87) using `resolve_vat_deductibility` on the booked account, and 59 gets 21% of those totals. Tax due (55/56) always stays the full 21%. On fully-deductible accounts the scaled base equals the tax-due base *exactly* (same Decimals), so the two cancel in 71; a capped account (e.g. a 35% vehicle) raises 71.

**Why the per-group bases (not per-line quantization, not `59 += 56`):** the net VAT (71) can be right while the individual boxes are wrong, and INTERVAT receives the boxes. Quantizing once per box group keeps the deduction equal to the tax due to the cent whenever deductibility is 1.

## TAX and OTHER grid codes — non-VAT documents

**Context:** Not all documents in the system are commercial invoices subject to VAT. Government tax assessments (corporate tax, property tax, municipal taxes, road tax, précompte immobilier, avertissement-extrait de rôle, taxe de circulation), fines, court fees, and other non-commercial levies also flow through the document pipeline. These have no place in the Belgian VAT return.

**Problem:** Using `NULL` for `vat_grid_code` on these documents is ambiguous — it could mean "not yet classified" (a data quality issue to fix) or "intentionally excluded" (correct state). This ambiguity makes it impossible to audit for incomplete classification by querying `WHERE vat_grid_code IS NULL`.

**Decision:** Two sentinel grid codes mark documents intentionally excluded from the VAT return:
- `"TAX"` — government taxes and levies (corporate tax, property tax, road tax, municipal charges)
- `"OTHER"` — other non-VAT charges (fines, penalties, court fees)

Both require `vat_rate = 0` and `vat_amount = 0`. The base_amount equals the full document amount.

**Why explicit codes instead of NULL:** `NULL` means "needs attention" — the document hasn't been classified yet. `"TAX"` or `"OTHER"` means "this was classified and it's correct." Querying `WHERE vat_grid_code IS NULL` reliably finds documents that need work, with no false positives from tax bills.

**Downstream safety:** `compute_vat_return()` and `vat_grid_detail()` use explicit `if/elif` chains matching specific grid codes (81/82/83, 86/87/88, 45, 01/02/03/46/47). TAX and OTHER fall through without contributing to any grid — they are invisible to the VAT return. `expand_entry_vat()` operates on `vat_amount` (which is 0 for these lines), so no spurious 411/451 lines are generated. Sale grid enforcement (`_enforce_sale_vat_grids`) explicitly preserves TAX/OTHER codes without overriding them.

**Rule:** When the LLM parser identifies a document as a government tax or levy (not a commercial invoice), it should emit `vat_grid_code: "TAX"`. For fines, penalties, or other non-commercial non-tax charges, use `"OTHER"`.

## WRITEOFF grid code — rounding write-offs

**Context:** When a bank transaction amount differs from the document gross by a few cents (rounding in payment systems, carried-over balance cents on recurring invoices), the difference is absorbed entirely on the document: a VAT line with a small `base_amount` at 0% (negative when the bank paid less than the parsed total, positive when it paid more) and `amount_incl_vat` adjusted to the amount actually paid. The journal entry stays 2-line gross at the bank amount — there is no allocation- or journal-level write-off mechanism (see `design/bank-and-matching.md`).

**Decision:** `"WRITEOFF"` is a third member of `NON_VAT_GRIDS = frozenset({"TAX", "OTHER", "WRITEOFF"})`. Like TAX and OTHER, it requires `vat_rate = 0` and `vat_amount = 0`. The `base_amount` is typically negative (a few cents).

**Why a separate code instead of TAX or OTHER:** WRITEOFF represents a mechanical rounding adjustment, not a government levy or non-commercial charge. Mixing it with TAX or OTHER would misclassify the nature of the amount. Having a distinct code lets audit queries distinguish "intentional rounding adjustment" from "government tax" or "non-VAT charge."

**Downstream safety:** Identical to TAX/OTHER — falls through all grid-code `if/elif` chains without contributing to any VAT return grid. No 411/451 expansion (vat_amount is 0).

## A filed VAT return records what was filed; it is not the source of the books

**Context:** VAT returns filed outside komptine (by an accountant) are stored in `vat_submissions` with `grid_data` JSON. The three-way reconciliation compares computed (from document_vat_lines) vs filed (from vat_submissions) vs paid (from 451 journal entries).

**Decision:** Filed VAT submissions are treated as a historical record of what was submitted, not as a source of truth. When the computed return disagrees with a filed return, the difference is examined document by document: a document's VAT lines are corrected where they were wrong, even when this departs from a filed return, and the reconciliation shows each difference.

**Why:** Filed returns may carry classification errors (e.g. intra-EU reverse-charge purchases coded as domestic grid 81/82 instead of on the reverse-charge grids). Treating filed returns as authoritative would lock in those errors. The document-level VAT lines are the real source of truth — they reflect the actual invoices. Filed returns are nothing more than what was filed.

**Trade-off:** The reconciliation view will show computed-vs-filed differences for corrected periods. These are expected: they show where a filed return and the documents differ, for the human to correct where the return was wrong.

## The not-filed marker carries neither a date nor grids; a dated empty return is a nil return

**Context:** `vat_submissions` keeps a row per quarter: either the filed return — its accusé date and grids — or the deliberate *explicitly-not-filed* marker, whose `submission_date` is empty and whose `grid_data` is `''` or `'{}'`. No grids is also how a filed **nil return** is stored: `import_submissions_csv` drops blank cells and dates the row (at quarter end), and `POST /vat/submission` stores `grids: {}` as sent. Read on its grids alone, a nil return would count as never filed: reconciled as unfiled, left out of the VAT-period-bleed warning, the deductions booked into it read as never claimed.

**Decision:** `submission_is_filed(grid_data, *, submission_date)` — a row is the not-filed marker iff it has **neither** a `submission_date` **nor** a grid. A dated row without grids is a filed nil return and reports its zeros; a row with grids but no date stays filed, its timeliness unknown (the time-bar counts it in time). Every reader of `vat_submissions` decides through it and passes the row's date; a quarter with no row reads like the marker.

**Why both signals:** grids alone cannot tell a nil return from the marker, and the date alone would turn an undated row with grids — a filing whose accusé date is unknown — into a quarter never filed.

**Trade-off:** a row dated by mistake but holding no grids reads as a filed nil return, not as the marker; `submission_date` decides filed-ness only where the grids are empty.

## Computed-vs-filed reconciliation uses the grid engine

**Decision:** `reconciliation_summary()`, the "computed" column of the three-way reconciliation (dashboard VAT page, CLI, Excel, API), derives from `compute_vat_return()` — `computed_pay = grid 54`, `computed_recover = grid 59`, `computed_net = grid 71 − grid 72` — mirroring how the filed (submitted) column is read from `grid_data`. Summary net equals the per-grid detail shown on the same page by construction, and inherits deductibility scaling, reverse-charge derivation, wage VAT and FX-anchoring.

**Why the grid engine is authoritative:** `compute_vat_return()` is the function that produces the return (`GET /vat/return`) and the year-close VAT snapshot. Any "computed-vs-filed" comparison must use the same numbers a filed return would carry, or it compares a proxy to reality. A shortcut that sums document VAT by the sign of the bank transaction would know no deductibility cap, no reverse-charge self-assessment (55/56/59) and no wage-redistribution VAT, and would inflate the very gap the view exists to measure.

## The read-time "TVA à récupérer" is not a recoverable asset — reconcile it to the SPF account

**Context:** komptine never posts output VAT to the ledger (compute-on-the-fly). Real VAT **cash payments** to the Treasury, however, *are* posted — as debits to 451 ("Bank: BTW-ONTVANGTEN") or 411. The balance-sheet VAT line is `net_vat = real_411/451_postings + (read-time d411 − c411)` (`reports.py`). Whenever a company has paid the Treasury more than the net liability komptine's documents accrue, the excess cash lands on the asset side as "TVA à récupérer" with **no offsetting posted output-VAT liability**. The number is arithmetic residue (cash paid − accrual), not a refund claim.

**Where such a gap comes from:** the **timing** of sales and purchase claims between quarters, which washes out cumulatively; and any VAT the Treasury collects on a basis komptine holds no document or return for — a return filed outside komptine, a regularisation. Either can leave a read-time "TVA à récupérer" that is no asset at all: if the documents of a year accrue €4,000 of net VAT and the company pays the Treasury €6,500, €2,500 of it for an earlier period, komptine shows €2,500 that no refund claim stands behind.

**Rule:** the balance-sheet VAT position must be reconciled to the authoritative **SPF "compte courant TVA" extract** (MyMinfin) before annual accounts are published, not taken from komptine's read-time 411. Where the two diverge because komptine accrues less liability than the Treasury collected, the difference is corrected with an OD (it is settled VAT with no modelled liability), not carried as a receivable. Filing correctives is out of scope — for companies whose returns are filed by external accountants from their own records, komptine's computed return is a *check*, never the filing baseline.

## Accrual-basis VAT recognition (document date, not payment date)

**Context:** Journal entries are stored as payment-dated 2-line gross entries (bank ↔ expense), and VAT is derived at read time from `document_vat_lines`. Belgian VAT law recognises input/output VAT by the **invoice date** (accrual basis): a December invoice paid in January belongs in the December (Q4) return, not the January (Q1) one.

**Decision:** A directly-allocated document's VAT is recognised in the period of its own `documents.document_date`, never the period of the bank payment (`je.entry_date`), everywhere a document's VAT is attributed to a period:

- `compute_vat_return()` and `vat_grid_detail()` — the periodic VAT return and its detail breakdown (regulatory; the primary reason for the rule).
- `vat_expansion_adjustments()` — the read-time 411/451 balances and P&L net-result correction.
- `pnl_by_entity()` — in lock-step with `vat_expansion_adjustments()` so the per-entity P&L reconciles to the total P&L.
- `reconciliation_summary()` — through the `compute_vat_return()` grids.
- The synthetic VAT rows of the 411 ledger, so the ledger matches the 411 balance.

**What is recognised at another date:**

- **Implied VAT** on `je.entry_date`. The target transaction has no invoice of its own; its VAT is recognised in the target's payment period (see "Implied VAT", Period attribution). Using the *source* document's date would collapse every recurring payment into the one source invoice's period.
- **`entry_document_links`** on `edl.vat_date`, the explicit per-link VAT date.
- **Wage-redistribution VAT** and **standalone 411/451 postings** on `je.entry_date` — they are entry-based, with no document of their own.
- **A document dated before the books** on the date of the entry that pays or links it (below, « A document dated before the books »).
- The **per-entry ledger adjustment** is attached to the entry's own gross line (it is `expand_entry_vat()` semantics, not period attribution) and stays on `je.entry_date`.

**Trade-off:** The gross 2-line journal entry is payment-dated; only the derived VAT slice follows the invoice. For a document whose invoice and payment fall in different periods, the gross expense (the journal line) and its VAT correction (read-time expansion) therefore land in different periods. The periodic VAT return is accrual-correct, but **sub-annual (and year-boundary) account reports do not internally reconcile** — the gross-vs-VAT period skew. A true accrual P&L would require splitting purchase/sale recognition (invoice date) from payment (cash) into separate journals, which is out of scope.

## VAT-expansion rounding granularity — one cent-quantized atom per contribution, never dropped

**Context:** `vat_expansion_adjustments()` feeds both the P&L path (per-account expense netting) and the balance-sheet path (411/451 totals). Re-classing journal lines between sibling expense accounts (a pure `journal_entry_lines.account_code` UPDATE) must change no net result, not even by a cent: the assets = liabilities + equity check would break.

**Rounding granularity:** every VAT contribution is quantized to `0.01` **once, per (journal line × allocation × VAT line) row** — `(vat_amount × allocated/amount_incl_vat).quantize(0.01)`, then `(× deductibility).quantize(0.01)` — and both the per-account adjustments and the d411/c411 totals are sums of these identical atoms. `sum(per-account) == total` therefore holds *by construction* for any grouping of lines into accounts; the granularity must never be coarsened to per-account or per-report aggregates (proportions of partial allocations are non-terminating decimals — aggregate-level rounding would make totals depend on how documents happen to be grouped).

**Why an atom can be dropped:** because of the accrual-basis period skew above, an account can carry a VAT adjustment with no *gross* journal row in the report window (a document dated in year Y, its payment booked in Y+1 — or an account whose gross lines are all non-EUR-tagged). A consumer that looks adjustments up over the accounts that happen to have gross rows drops those atoms from the P&L while the 411 totals keep them, which shifts the result and unbalances the equation.

**Rule:** every atom returned in `adjustments` must be applied exactly once by every consumer. `profit_and_loss()`, `trial_balance()` and `balance_sheet()` materialise adjustment-only accounts with zero gross (a small negative expense row is correct under the accepted period skew: it is the invoice-period VAT slice of a payment booked in another period). Any new consumer of `vat_expansion_adjustments()` must not filter the adjustment map by gross activity.

**A document dated before the books** (issue #64): the balance sheet replays yearly P&Ls from the exercise of the first journal entry. A document dated before that exercise and paid inside it (an invoice to the company in formation, a supplier's last invoice before the opening) used to put its atom in the cumulative 411 total while no replayed year held it in its result: every balance sheet was out by that VAT, and the first year bore the recoverable VAT as a cost. Its atom is now counted on the **date of the entry that pays it** (or, for an `entry_document_links` row whose `vat_date` is before the books, the OD entry's date): `journal.vat_books_start` gives the first day of the books' first exercise, and `_vat_expansion_rows` reads the same first exercise in its query and moves an earlier recognition date to `je.entry_date`. Every view over the atoms (trial balance, P&L, balance sheet, ledgers, 411) counts it in that year, with the cost it is taken off. The alternative — a « Result » for the year before the books — was rejected: it keeps the VAT in the first year's cost (and in its corporate tax), and the annual accounts would carry a result brought forward from a year the books do not hold.

- **Why the payment's date, not the books' first day.** The first day was tried and dropped: it puts the VAT slice in a year that may hold none of its cost, and the consumers that read a year through its gross postings then miss it. An outside review of that version found four: the non-deductible expense report skipped an account with no gross posting in the year; the balance sheet before the first entry had a 411 balance and no result; a fixed-asset VAT override split over two windows was applied in full in each; and the P&L by party had no payment to name the supplier from. On the payment's date, the VAT is in the year and on the entry of its cost.
- **A reverse charge's instalments are rounded once.** Paid in several instalments, a partly deductible reverse charge dated before the books has instalments on different days, possibly in different years. Each report window used to round only its own instalments (6.82 + 6.82 against 13.66 for the invoice), and the second year did not balance. The resolver now reads every instalment of such a line for the rounding, whatever the window. Each day of payment, in order, takes what it adds to the rounded running total, and spreads it over that day's instalments by the largest remainders, one cent each in turn until the day's share is reached (`journal._reverse_charge_shares`, `_spread_reverse_charge`): a day with one instalment may need two cents (50.02 + 50.29 rounds to 13.70, not 13.69). Every window then reads the same shares, they add up to the line's one rounding, and a later payment never changes an earlier one, down to the account of each instalment. #110 took the running total instalment by instalment, and a second payment moved a cent between the two accounts of the first (1.37 / 1.37 became 1.36 / 1.38). A closed year keeps the rounding of the release that froze it, for its own instalments. A snapshot records its own (`metadata_json.reverse_charge_rounding`: `"day"`); before that record the release tells (`year_close.vat_reverse_charge_rounding`). #110 recorded the payment's date: `"instalment"`, the instalments the line held when the year was closed (its own, the earlier ones, and a later one already written: `allocations.created_at` and `journal_entries.created_at`, the later of the two), one spread when they shared a day, else one by one. #106 recorded nothing and counted on the payment's date: `"year"`, the year's instalments rounded on their own (two instalments of 32.50 at no deduction froze 6.82 each). #106 and #110 spread a day's cents one each at most, and their years keep that too. Every other day takes what it adds to the line's rounded total after what those years hold, so the line still adds up to its one rounding (the year after the two 6.82 reads 6.84, for 20.48 on 97.50), and a payment written after a close never moves that year's accounts. A line paid on one day is rounded exactly as it always was.
- **The rules still read the document's own date** (`rule_date`): the account's dated deductibility, the company's VAT status and the rounding group are those of the invoice.
- **The VAT return is unchanged**: `compute_vat_return` keeps the invoice's quarter, as the law dates the deduction; only the accounts count that VAT on the payment's date. So the payment's entry is still read by the invoice's own VAT period, and `journal.payment_document_hold` still holds it while that year is closed or BNB-filed, a year before the books or a member year of a filed long first exercise included.
- **Three forms, and a snapshot keeps the one it was frozen with.** Before #106 the VAT stayed at the document's date, outside every year of the books, and the VAT of several documents could cancel out in 411 (a purchase and a sale before the books), so such a year could balance, close and be filed. #106 brought the payment's date, #109 the books' first day, and #110 the payment's date again. A snapshot records its form (`metadata_json.vat_before_books`: `"document"`, `"payment"`, `"any"` for one whose figures read alike in both, or as #109 wrote it, `true` for the first day and `false` for the document's date). One without the record was frozen by a release before #109 and reads as the document's date, the form every release had before #106. Its close time cannot tell more: an installation can run an older release after a newer one reached `master`. So a snapshot without the record closed after #106 reached `master` (`year_close.VAT_BEFORE_BOOKS_PAYMENT_SINCE`) may hold the payment's date, and where a document dated before the books makes the forms differ (one the VAT reads, holding a VAT amount or a grid of the return: not a void one, one that is no invoice, or one `vat.document_is_vat_neutral`), it is listed by the audit check « VAT before the books: form to settle » (an error, which also keeps a year from closing) until its form is settled. Snapshots whose forms disagree are listed by the same check (`year_close.vat_before_books_conflicts`). `komptine year-end vat-before-books YEAR` (`year_close.settle_vat_before_books_form`, audited) settles only such a year. It computes the year in each form, inside a savepoint undone after, and records the one that adds no difference to its snapshot, or `"any"`; a difference waived but still there counts, as the judge of locked years counts it. On a snapshot #106 closed, which recorded no reverse-charge rounding either, it records #106's (`"year"`, above) with the payment's date, in the same audit row, and weighs the payment's date with that rounding: until it is settled, such a snapshot reads as the document's date. When the figures cannot tell, it asks for `--form` with a `--basis`; a stated form the figures contradict is refused. Since the books read one form, the other current snapshots are settled with it. One whose form is not known either is read from its own figures and recorded in the same form, or `"any"` (two years #106 closed are settled together). One frozen with another form that reads alike in the settled one holds none of that VAT and is recorded `"any"` (a 2026 closed by #110 after a 2024 closed before #106, say). Any other cannot hold with the settled year, and nothing is recorded. Nothing is recorded either if a current snapshot would read with a difference it does not have now, or a filed ISoc return of a year without a snapshot would move. Settling writes only those records, never a figure. Moving that VAT changes the year it is counted in and, through the result brought forward, every year after it, so the form cannot differ between years: the books keep the form of their current snapshots (`year_close.vat_before_books_in_force`, read inside the resolver's query, one read of the snapshots serving this rule and the credit-note rule). Should two disagree, the one closed last decides and the other reads with differences. A snapshot of a year before the books, or one recorded `"any"`, decides nothing. Reopening supersedes the snapshot, and the next close records the form in force.
- **An entry booked before the books' first exercise** moves the first day back: the document's own date returns, and `locked_years.hold` refuses the write if that changes a closed year. `year_close.post_closed_year_correction`, which otherwise writes into closed years without that judge, passes its entries through it when one is dated before the books' first day, the closed years it corrects exempt. A correction that moves a later locked year's figures, a filed long first exercise's included, is refused.
**Non-EUR counterpart:** the same per-atom rule governs the non-EUR P&L attribution — `position_pnl_breakdown` quantizes each anchor-flow attribution once per journal line, so re-classing foreign-currency lines between accounts is result-neutral too. See `design/positions-and-fx.md` ("Rounding granularity").

## One atom resolver for every expansion consumer — `vat_expansion_atoms`

`journal.vat_expansion_atoms(conn, from, to)` is the **single** per-(line × document VAT line) resolution — allocation proportion, apportionment weight, per-account deductibility, payroll/OUV exclusions, accrual recognition dates (`d.document_date` / `je.entry_date` / `edl.vat_date`) — and `vat_expansion_adjustments` (TB/P&L/B/S/DNA), `account_ledger` and the unified 411 ledger are all views over it, so they cannot drift. A report path with its own SQL would have to restate every one of those rules, and would diverge from the trial balance on every account where it forgot one.

An atom recognised in the window whose gross line is posted **outside** it (the accrual skew) appears in the ledger as a standalone `TVA` row reducing the gross side — mirroring the TB's adjustment-only accounts. The 411 ledger's synthetic rows are the deductible atoms themselves.

The invariant is enforced by the audit check **"Ledger vs trial balance"** (`_check_ledger_trial_balance_consistency`): for every account touched by a derived layer, the cumulative ledger closing balance equals the trial-balance closing balance to the cent, with the unified 411 ledger compared against TB 411 + 451. Never introduce a private VAT resolution in a report path — consume the atoms.

**Scope:** the atoms govern the *expansion* consumers. The VAT return (`compute_vat_return` / `vat_grid_detail`) declares documents and the fixed-asset register nets a booking's VAT; both read the same apportionment, at their own grain.

## Implied VAT: a recurring payment inherits a documented one's breakdown

**Context:** Recurring subscription payments (SaaS, rent, insurance) produce identical bank transactions each period, but often only one period has a supporting document. Requiring a document for every payment creates administrative burden with no new information — the VAT breakdown is the same.

**Decision:** `bank_transaction_implied_vat` links an undocumented target transaction to a documented source transaction. The target inherits the source's VAT breakdown for all VAT computations: the expansion atoms and `compute_vat_return()` include implied links via UNION ALL queries alongside direct allocations.

**Validation constraints:**
- Same `entity_id` (counterparty must match)
- Same signed `amount` (no partial links, and a refund cannot inherit purchase VAT)
- Source must have at least one allocation (documented)
- Target must have zero allocations (undocumented) and no offset
- No self-links

**Period attribution:** VAT from an implied link is recognized in the **target transaction's period**, not the source's. This is correct because the target is the payment that occurred in that period — the source merely provides the VAT breakdown template.

**A closed year that reads a source holds it:** the link is read again at every computation, so the source's documents reach the year of each target, whatever year the source and its documents are in. A payment of March 2025 matched to its invoice, read by a movement of June 2024: unlink the invoice in 2025, open, and the return of 2024, closed, goes from 21 of input VAT to 0. The guards on the payment's year and on the document's year see nothing, since both are open. So every writer that changes what a source carries asks `implied_vat` first, and is refused while a target sits in a closed or BNB-filed year (`year_close.year_lock` on the target's entry date):

| Writer | Check |
|---|---|
| `matching.delete_allocation` (the unlink) | `check_source_free` |
| `matching._create_allocation` (another document matched to the source) | `check_match_free` |
| `documents.void_document`, `dedup_void` (the cascade unlinks; the sweep lists the copy in `skipped`) | `check_document_free` / `document_refusal` |
| the API's VAT-line replacement and figure-field change (`_check_vat_lines_replacement`, `_check_document_field_changes`) | `check_document_free` |

There is no exception for a document that carries no VAT. It adds none of its own, but on a target booked over several accounts it changes how the VAT of the other documents is spread (`journal.apportion_document_weights` binds a document to the lines its amount equals), and so what is deductible: a target booked 100 deductible and 142 not, reading an invoice with 21 of VAT, deducts 8.68; a notice of 100 with no VAT matched to the source takes the first line, and the target deducts 0. One rule is also easier to hold: while a closed year reads a payment, that payment's documents do not change. The way through is the one of every closed year: reopen it (a superuser, with a reason), or withdraw the BNB filing first.

The target has its own case. A real match supersedes its link (`_create_allocation` deletes it), and `allow_closed_year` lets a VAT-neutral document be attached in a closed year « since it moves nothing »: on a target it would withdraw the VAT the year read. `check_match_free` refuses that match while the target's year is closed or filed.

In an open year nothing is refused: a source left without any document keeps its links, which then carry nothing, and the target reads as undocumented VAT-wise until the source is matched again (the matching page replaces a match by deleting and creating it in one transaction).

**Why not just duplicate the document?** Creating a synthetic document would pollute the document register with records that have no backing file. Implied VAT keeps the document register clean (one real document) while ensuring VAT coverage for the recurring payments. The link is explicit and auditable.

**Trade-off:** The UNION ALL approach doubles the complexity of VAT queries. Every new VAT query path must include the implied VAT join or it will undercount. The `implied_vat.py` module centralizes the link management, but the SQL joins are spread across `journal.py` and `vat.py`.

## Foreign-currency VAT base is FX-scaled via the bank settlement anchor

**Context:** A document records its amounts in its own currency (`documents.currency`, e.g. a taxi ride invoiced in a weak currency, a hotel in USD). `document_vat_lines.base_amount`/`vat_amount` are stored in that native currency. The bank transaction that pays it, however, settles in the bank account's currency — almost always EUR. Read-time VAT aggregation reads the document VAT lines, so adding them as they stand would put native-currency amounts into the (EUR) return grids: a ride costing a few dozen euros but tens of thousands of units of its own currency would inflate grid 82 by as many euros.

**Decision:** Scale each document VAT line to EUR at read time using the **bank settlement anchor**: the factor is `|allocated_amount| / |amount_incl_vat|` (helper `_fx_eur_proportion` in `vat.py`). `allocated_amount` is the value that settled on the bank account; `amount_incl_vat` is the document gross in its own currency. On an **EUR bank account** this single ratio folds together two things — the FX rate *and* the settled fraction — so `base × factor` yields EUR directly. For a fully-paid EUR document the factor is 1 (no change).

It is the same proportion everywhere: the expansion (`expand_entry_vat()`, `vat_expansion_adjustments()`) and the aggregate paths (`compute_vat_return()`, `_accumulate_vat_grids()` / `compute_vat_accrual_comparison()`, `vat_grid_detail()`, `vat_detail()`).

**Why the bank amount, not an FX table?** The bank settlement is the authoritative EUR figure — it is what actually left the account at the real card/settlement rate, and it requires no external rate source or value date handling. For reclaimable Belgian VAT the conversion rule of the law applies (art. 26bis CTVA, the official or ECB rate); this engine, which checks returns filed elsewhere, scales by the bank settlement, which differs from it only for a foreign-currency invoice carrying Belgian VAT — rare, as such purchases are mostly 0% foreign supplies. The return komptine prepares itself converts at the ECB rate of the document's date (`design/vat-filing.md`).

**Multi-mapping is handled by construction.** Because the factor is computed **per allocation row**, a document split across several bank transactions contributes `base × (allocatedᵢ / gross)` from each, summing to the EUR-equivalent of the paid fraction with each piece landing in its own bank transaction's VAT period. A bank transaction covering several documents scales each document by its own `allocated_amount`.

**Offsets are handled for free.** `manual_match()` computes `allocated_amount` on the *post-offset* remaining (`|amount| − allocations − offsets`), so an offset (deposit/refund pair) already reduces the settled amount before it reaches the VAT scaling. Example: a 400.00 USD hotel invoice charged 480.00 EUR with a 100.00 EUR refund offset has `allocated_amount = 380.00`, and `400.00 × (380.00 / 400.00) = 380.00 EUR` — the net economic cost. No offset-specific logic is needed in the scaling.

**Non-EUR bank accounts.** The ratio only yields EUR when the bank account is in EUR; for a non-EUR bank account (e.g. a USD card paying a USD invoice) it is a pure fraction with no FX component. `_fx_eur_proportion` then folds in the official rate, the nearest published on or before the document's date; without one it logs a loud warning and falls back to native-currency amounts. `entry_document_links` (OD entries) have no bank settlement, so they pass `bank_currency = NULL` and are never foreign-converted.

## Capital goods must be VAT grid 83 (enforced at fixed-asset registration)

**Context:** For the periodic return, the grid of a purchase follows the books. The SPF Finances notice of the return reads « bien d'investissement » for grid 83 « au sens comptable » (n° 155): the grid takes the movement of the class 2 accounts 20 to 27 (n° 156), as grid 82 takes the 61 accounts (n° 152 to 154) and grid 81 the accounts 600 to 605 and 608 (n° 151). A reader that sees only the invoice easily gives a capitalised purchase 81 (goods) or 82 (services). The misclassification has no effect on deductible VAT (grid 59), net VAT (grid 71), or any account balance; it only mis-states the informational base breakdown 81/82/83 on the periodic return.

**Decision:** When a fixed asset is linked to a bank transaction (`fixed_assets.bank_transaction_id`), the VAT lines of what that payment capitalises must be classified as grid **83** — or, when the purchase carries no reclaimable VAT (private-party sale, levy, rounding), as one of the non-VAT grids **TAX/OTHER/WRITEOFF**. Any other grid is rejected: 81/82 (goods/services), the reverse-charge regime grids 86/87/88/45, and an unclassified **NULL** grid. The check is enforced as a hard block in `add_asset()` and `update_asset()` (helper `_assert_fixed_asset_vat_classification`, predicate `fixed_asset_vat_grid_violations` in `fixed_assets.py`), so a mis-coded asset cannot be registered until the document VAT line is fixed. It is a no-op when no document is linked (the link is optional). The refusal gives the rule and its source, the documents, grids and amounts at fault, and both ways out: the line to grid 83 (`PUT /documents/{doc_id}/vat-lines`), or, when the company charges the purchase to the year instead, the payment to a class 6 account (`PUT /bank/transactions/{tx_id}/rebook`), where the line keeps its grid and no asset is registered.

**Only the capitalised part.** A payment may settle more than the asset: a laptop booked on 240 and paper booked on a 61 account, on one invoice or on two. Refusing the asset for the paper's grid 82 asked for a wrong grid. No stored link says which VAT line belongs to which line of the entry, so the rule compares amounts (`_OutsideGrid83`): the lines outside grid 83, VAT included and scaled to the share of their document the payment settles (the ratio of `_allocated_document_vat`), must fit in what the payment's entry books outside classes 20 to 27, to a cent a line. That amount is netted per account, so a credit note on a charge settled with the invoice counts as much as a debit. With nothing booked outside class 2 — a booking on one asset account, a booking split between two of them, a payment not booked yet — every line outside grid 83 is refused, as before, whatever its amount; and a cent charged to the year lifts nothing, since the lines must fit in that cent. Classes 28 and 29 are outside grid 83 by the same notice (n° 155 and 156), so their movement counts with the charges. The other direction is free: a charge may be declared on grid 83 (n° 157 adds to it what makes a capital good under revision, even outside class 2). The register still nets a split booking's VAT by the shares of the entry (`journal.expansion_document_shares`, the one rule for a split entry), not line by line: exact when the invoice bears one rate, approximate when its lines differ, where `recoverable_vat_override` states the figure.

**Why not the EUR 1,000 threshold?** For the revision of deductions, the notice (n° 158, referring to AR n° 3 art. 6 and to AM n° 1 of 2 September 1980) leaves out of the capital goods the small equipment, small tools and office supplies whose price per customary commercial unit does not reach EUR 1,000. That limit decides two things: no five-year revision for them, and, when the books charge them to the year, grid 81 or 82 instead of the grid 83 that n° 157 gives to capital goods booked outside class 2. It does not take a purchase booked in class 2 out of grid 83: n° 156 has no price condition. So a chair at EUR 600 the books capitalise on 240 goes on 83; the same chair charged to a 61 account goes on 82 and never reaches the register. Whether a company capitalises such equipment is its own valuation rule, and the grid follows that choice; a recorded exception that kept a class 2 purchase on 81/82 would prepare returns that depart from the notice. komptine does not compute the revision of deductions. (Read in the notice's edition of January 2014, whose numbering `design/vat-filing.md` cites; the two decrees are cited as the notice cites them.)

**Why reject reverse-charge grids?** In this system's autoliquidation model each VAT line carries a single grid, and a reverse-charge line is coded *only* 86/87/88/45 (never also 83). A genuinely Belgian-deductible capital good is therefore always grid 83; if a capital good is acquired under reverse charge the line is coded with the regime grid and is not a candidate for the register's 83 rule. Restricting acceptance to `{83} ∪ NON_VAT_GRIDS` keeps the rule simple.

**A closed year's line is taken as declared.** The lines of a document dated in a closed or BNB-filed year do not count (`year_close.year_lock`). Such a line can no longer be replaced (`YearClosedError`), and the payment that settles the document can no longer be rebooked while that year reads its VAT from the entry: an invoice of December read on grid 82, paid and capitalised in January, then the first year closed, had no way out but an asset without its payment, which the note check rejects (`audit._check_fa_note_ties_to_balance_sheet`). The base stays on the grid it was declared on, and no tax is at stake.

**A filed VAT quarter of an open year.** Moving a line from 81/82 to 83 changes no VAT. For a company whose return komptine files, the filed quarter keeps its filed grids and the next return carries nothing for it: a base already declared is never declared again, and the difference of tax is nil (`design/vat-filing.md`). For the other companies the recomputed quarter differs from the submitted one on 82 and 83 by equal amounts, with 59 and 71 unchanged.

## The fixed-asset register carries either basis — gross or VAT-exclusive

**Context:** entries are stored 2-line gross, so a debit to 220/221/270 includes input VAT.
`FixedAsset.acquisition_cost` is documented as the **gross** figure and `net_acquisition_cost`
subtracts the recoverable VAT at read time — but that netting is driven by
`bank_transaction_id`, so it only happens for a register row linked to its booking.

A slice carved out of a **partially capitalised** invoice cannot carry that link: the
transaction's recoverable VAT would be attributed to the row in full
(`_inject_recoverable_vat` maps per transaction, not per asset), and the grid-83 rule above
would reject an invoice that is mostly expense. Such a row must therefore store the
**VAT-exclusive** cost, or it would depreciate VAT the company reclaimed. A machine row carved
out of a 21% invoice that also bills an expensed maintenance contract, registered at its
VAT-exclusive cost, is exactly this shape.

**Decision:** both bases are legitimate, and `_check_fixed_asset_register_coverage` accepts a
register total anywhere in **[gross − recoverable VAT, gross]** per account and year, flagging
only a register that reconciles on neither (`_recoverable_vat_on_asset_debits` apportions each
transaction's recoverable VAT over that entry's non-bank debit lines by share). Comparing gross GL
debits alone would report, for every partially capitalised invoice, a permanent gap of exactly its
VAT rate — a false positive that invites "fixing" correct data.

The register-coverage band reads its split from `journal.split_entry_document_weights` — the
same apportionment the VAT expansion and the ledger use — rather than computing its own. A local
pro-rata is the obvious shortcut and is wrong: on a split entry with VAT-free lines (a credit's
interest and insurance) it puts VAT on those lines, which carry none, leaving the asset account
short of its own VAT and flagging a register row that is exactly right.

**One asset per booking, enforced.** `recoverable_vat` is derived per BANK TRANSACTION and
handed to every asset linked to it, so two linked assets would net the *same* VAT off both
depreciable bases. There is no stored asset↔document association to apportion by, and inventing
one would bury the ambiguity in a guess — so `add_asset`/`update_asset` refuse the shape
(`_assert_one_asset_per_booking`). When a payment really buys several assets, register the extra
rows **without** `bank_transaction_id` and enter their VAT-exclusive cost: an unlinked row gets
no read-time netting, so the stored cost is the depreciable base.

**A split booking nets only its own line's VAT.** A grid-83 invoice partially capitalised in a
split entry (asset line + expense line) passes both the one-asset guard and the grid-83 rule, and
netting the *whole* transaction's VAT off a **line-sized** `acquisition_cost` would understate the
depreciable base — feeding depreciation, Cadre VI and the BNB accounts — by the expense line's
share of the VAT, enough to drive a small asset line negative. `recoverable_vat_by_split_line`
reads the same apportionment the audit band reads, so the register and the band it is checked
against cannot disagree — scoped to the register's own bookings, because
the ledger-wide split map costs a full scan (seconds on a large ledger) that a register load has no
reason to pay. Three deliberate edge cases: an
**unsplit** booking still nets the whole payment, whatever sub-account the register names (its
single counterpart line *is* the acquisition, and re-keying on the account would silently stop
netting for a row naming a sub-account); a **split** booking with no line on the asset's account
nets nothing and logs a warning naming `recoverable_vat_override` (there is nothing to
attribute, and taking a neighbouring line's VAT would be a guess); an **override** wins
outright.

**Non-deductible VAT stays in the asset.** `recoverable_vat` is
*derived* — the VAT on the documents allocated to the asset's bank transaction, capped by the
account's deductibility — which silently assumes the VAT was recoverable because the invoice
charges a Belgian rate. Where the deduction was never available, Belgian GAAP puts that VAT in
the acquisition value (art. 3:13 KB WVV; IAS 16.16(a) says the same), so the asset must
depreciate the **gross**. `fixed_assets.recoverable_vat_override` records that decision per
asset: NULL derives, `0` means nothing is recoverable.
An override is taken as final — `_recoverable_after_cap` is not re-applied to it, because the
override *is* the answer the cap was trying to approximate. CLI:
`komptine fa set-recoverable-vat <id> <amount|clear>`.

Deliberately **per asset**, not per account or per document. Per-account
(`account_vat_deductibility`) cannot separate two assets on the *same* account whose VAT had
different fates — a machine used only for an exempt activity (never deductible) beside one used
for taxed sales (deducted). And the journal's
deduction fact records what the accountant did rather than what is recoverable; the
journal parser is blind here when the non-deductible VAT never touched 640. With an override,
the asset carries that VAT in its depreciable base while the VAT return still shows the VAT that
was charged and never deducted — the register and the return answer different questions
without contradicting each other.

**An immobilisation en cours (27) still belongs in the register** — as a row with
`is_depreciable = False`, the same representation used for non-depreciable land.
Depreciation starts when the works are commissioned and transferred to 22x, which is a
deliberate later act rather than a silent omission from the register.

## Passenger-car VAT is capped at 35% — on the purchase and the running costs

**Context:** Belgian law (Art. 45 §2 W.BTW) caps deductible input VAT on a passenger car at the professional-use %, never above 50%. The general lump-sum **forfait of 35%** is the no-records default (apply to all vehicles, 4-year commitment). This applies to *all* car VAT — the vehicle purchase and every running cost (fuel, maintenance, insurance) — not just fuel.

**Decision:** `DNA_VAT_DEDUCTIBILITY` caps the car accounts at 35%: **241** (matériel roulant — the capitalised vehicle), **6140** (carburant), **6141** (entretien véhicules), **6149** (autres frais de véhicules). 6134 (frais de déplacement / third-party transport) stays fully deductible. The non-deductible 65%:
- on **running costs** (class 6) stays in the expense — VAT expansion only moves the deductible slice to 411;
- on the **purchase** (class 2, account 241) is **capitalised into the asset**. `recoverable_vat_for_transactions` traces the full invoice VAT; `_recoverable_after_cap()` (in `fixed_assets.py`) then scales it by `resolve_vat_deductibility(asset_account, overrides, on_date=day)` before it is injected, so `net_acquisition_cost = acquisition_cost − recoverable_vat` rises by the non-deductible VAT and depreciation rises with it.

**Why both sides:** the VAT return scales the period's deductible input VAT via the same deductibility rate the asset capitalisation applies, or the asset cost and the return diverge. `resolve_vat_deductibility(account_code, overrides, on_date=day)` (in `vat.py`) is the single shared resolver used by both — and by every P&L/DNA path (`compute_vat_return`, `_accumulate_vat_grids`, `vat_grid_detail`, `expand_entry_vat`, `vat_expansion_adjustments`, `pnl_by_entity`, `dna_report`).

**Dated decisions for a purchase account**

An account can contain mixed-use purchases even when its prefix has no default cap.
Record the documented deductible fraction for the exact account and the first day
to which it applies. For example, on an ordinary €100 subscription with €21 VAT,
a documented 50% share gives €10.50 on 411 and €110.50 of expense. The fraction
must be established separately for the purchase under art. 45 §1 CTVA
([C-405/19, paragraphs 4–5](https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:62019CJ0405)).
A different use on the same day needs a separate account. Income tax rules are unchanged.

`accounts.set_vat_deductibility` records the rate, basis and user in
`account_vat_deductibility_periods` and the audit log together. A correction at the
same date replaces that decision only. The next decision still starts on its original
date. Closed years, BNB and BizTax filings, recorded returns and filed submissions
(including dated nil returns) protect all days through the latest locked period.
Use `accounts list-vat-deductibility` to see the schedule and any legacy decision.
The [booking playbook](../docs/playbook/05-match-and-book.md#mixed-use-purchases)
gives the command.

The company's own eligibility takes precedence. For eligible periods, the resolver
uses the latest decision in force on the VAT recognition date, then the legacy
`account_vat_deductibility` row, then the prefix cap, then full deductibility.
A payment can settle several invoices with different rates. Apply the rate on
each invoice's date to its share, including on split entries and credit notes.
Implied VAT follows the receiving entry and a journal link follows its VAT date.
The invoice-based return uses the invoice date even before payment. The cash
comparison uses the payment date. The asset register keeps each date until it
has grouped the payment's VAT by rate, retaining the original rounding when
the rate is constant. The DNA report displays the rate at the end of its window.

A dated decision on a reverse charge leaves the tax due unchanged. Its unrecovered
part increases the expense and the net VAT liability. For a booked purchase covered
by a dated decision, the unclaimed VAT report and any subsequent write-off use
only the recoverable amount on 411. A future decision cannot confirm an earlier
inherited prefix cap in the annual audit.

**Worked example (a car at €48,400 incl. 21% VAT, depreciated over 5 years):** full VAT €8,400 → recoverable €2,940 (35%); capitalised cost €45,460 (not €40,000); annual depreciation €9,092 (not €8,000).

**Not the income-tax side.** This is VAT deductibility only. The car's income-tax (CO₂-based) deductibility — a DNA add-back on car costs and depreciation — is a separate concern handled by `vehicles.py` (`compute_vehicle_deductibility`, `vehicle_income_deductibility_overrides`).

**Income-side sibling.** The same greedy prefix exists on the **income** table: `DNA_INCOME_DEDUCTIBILITY` caps `6131` at 50 % (frais de réception, art. 53, 8° CIR92) and `658` at 0 % (amendes, art. 53, 6°), and a longer code holding a *different nature* under those prefixes inherits the cap silently. The DNA report would then manufacture phantom DNA, which flows straight into `compute_fiscal_tax` and permanently *shrinks the fiscal loss pool* (DNA reduces a loss year's carryforward — the error costs real future deductions, unlike an overstated cap on a profit year, which at least overstates tax visibly). The `account_income_deductibility` table mirrors `account_vat_deductibility` exactly: a full-code rate that wins over the prefix, resolved by `vat.resolve_income_deductibility` (override → greedy 4-then-3-char prefix → 1.0). The **per-vehicle CO₂ mapping stays more specific than both** and is checked first by the two consumers (`reports.dna_report`, `vat._income_deductibility` for the 6403/6404 lost-VAT split) — a real vehicle's gramme-formula rate always beats a hand-set account rate. Zero rows ⇒ byte-identical. CLI: `komptine accounts set-income-deductibility <code> <rate> [--note]` (guarded by `is_income_capped`) / `list-income-deductibility`. There is no income-side inheritance audit check: the DNA report itself lists every capped account with its rate, which is the review surface.

## 6134 third-party transport is 100% income-deductible; hire cars get their own account 6145

Art. 66 CIR92 limits costs *afférents à l'utilisation des véhicules visés à l'art. 65* — i.e. the cost of using a passenger car the taxpayer disposes of. Buying a transport service from a carrier (air, rail, metro/tram/bus, taxi/VTC) is not such a cost and is 100% deductible. 6134 is where those tickets are booked, uncapped for VAT and for income tax.

**Decision:** `DNA_INCOME_DEDUCTIBILITY["6134"] = 1`. It is *listed* (rather than absent from the map) so the account surfaces in the DNA report with a zero add-back for review — the same treatment as 6135 (hotels).

Genuine art. 66 costs have accounts of their own, so that 6134 holds no car cost:

- **6145 "Location de voitures court terme"** (parent 614) — short-term passenger-car hire. `DNA_INCOME_DEDUCTIBILITY = 0.50` (the art. 66 floor: a hire car's CO₂ is generally unknown because it is a different car each time) and `DNA_VAT_DEDUCTIBILITY = 0.35` (the same Art. 45 §2 forfait as 6144). A `vehicle_expense_mapping` row overrides the income rate per vehicle when the car *is* identified, so the flat 0.50 is a floor, not a ceiling.
- **6149** — car parking and motorway tolls.

## A vehicle mapping applies only in the years that vehicle existed

**Context:** a mapped vehicle's CO₂ rate *wins* over the flat `DNA_INCOME_DEDUCTIBILITY` rate in `dna_report`. Applied to the account's entire history, one mapping of a mixed account to a low-emission car (low CO₂ ⇒ formula 100%) would hand **~100% deductibility to the years before the car existed** — and to costs of other cars: an account such as 6149 can be a catch-all holding hire cars, car-sharing, fuel cards, taxis and parking.

**Decision — two layers, because either alone is insufficient:**

1. **Code:** the override applies only to the years the car was held; any other year falls back to the flat rate. `vehicles.year_account_vehicles` decides which mapped cars take a year's costs: the cars held during the year (`held_during`). An inactive car counts through its disposal date; without one its end is unknown, so it takes no year. The override (`vehicle_income_deductibility_overrides`), the vehicle DNA table (`compute_vehicle_dna`) and the benefit reduction of `reports.dna_report` (art. 66 §3 3°) all read that one rule. A year whose ISoc return was filed before `vehicles.INACTIVE_CAR_RULE_SINCE` keeps the form it was filed with (`design/core-principles.md`, « A dated rule »).
2. **Data:** a mixed account is unbundled first — hire cars and car-sharing → **6145**, taxis/transit → **6134**, the company car's fuel cards → **6140** (mapped to that car), leaving 6149 with parking, tolls and the like. 6149 itself is not mapped: it is inherently multi-vehicle, so no single car's rate describes it.

`DNA_INCOME_DEDUCTIBILITY["6149"] = 0.50` supplies the fallback — parking and tolls for a passenger car are art. 66 costs too, and with the account mixed across vehicles the floor is the honest rate.

**Known limit:** **6141 and 6144 have income deductibility only via `vehicle_expense_mapping`**: an unmapped 6141/6144 resolves to 100%.

## 6430 « Amendes et pénalités » is a fines account: DNA 0 %, BizTax 1203

Art. 53, 6° CIR92, as rewritten by art. 8 of the law of 25.12.2017 (from AY 2021), excludes fines, including transactional fines and administrative fines imposed by public authorities, « même lorsque ces amendes n'ont pas le caractère d'une sanction pénale et même lorsque leur montant est calculé sur la base d'un impôt déductible » (a VAT fine). It also excludes confiscations, « pénalités de toute nature » and the majorations of social contributions. A contractual penalty (clause pénale, which compensates a loss) and late-payment interest are not in that list. They stay deductible under art. 49, except interest on ISoc (art. 198, account 6503).

**Decision:** `DNA_INCOME_DEDUCTIBILITY` lists three fines prefixes at 0 — **6430** (the bundled chart's fines account), **658** and **6640** (the non-recurring fines) — and all three go to **1203** in `_DNA_CODE_BY_PREFIX`. A test in `tests/test_biztax_fillsheet.py` checks the bundled chart against both tables: every expense account labelled as a fine must resolve to 0 and land on 1203.

**Why 6430 and 6640.** The IBR-IRE technical note of 30.06.2022 on administrative fines books them on 643–648 (autres charges d'exploitation) or 664–667 (non récurrentes). That makes 6430 the normal account for an ordinary fine (BNB 640/8) and 6640 the account for a non-recurring one (BNB 66A). Moving every fine to 6640 would put recurring fines among the non-recurring charges.

**663 is no fines account.** An earlier chart kept the exceptional fines on 663, and the prefix made every 663x non-deductible. The legal chart reads 663 as the losses on disposal of fixed assets, which are deductible: a loss booked there from an accountant's chart was added back whole. A book that still labels 663 as the earlier chart did, and posted on it, booked fines there: migration 501 gives each posted account an override at 0, so none of its figures moves. Once the fines are rebooked to 6640, `komptine accounts set-income-deductibility 663 1` lifts it.

**The prefix also catches every longer code under 6430.** One that holds a deductible cost needs `komptine accounts set-income-deductibility <code> 1`, and the DNA report lists every such account for review. Majorations inside such a payment are themselves art. 53, 6° and should be split out first.

**Known limit:** an override set by hand can lift a cap but cannot add one: `komptine accounts set-income-deductibility` refuses an account under no capped prefix, unless an override already exists for it. `dna_report` reads the accounts under a capped prefix, the vehicle mappings and every override below 1, which is how the fines of the earlier 663 stay in. A fine booked on any other uncapped code (640, 645 or 664) is deducted until it is rebooked to 6430 or 6640.

## Matching the accountant's journal to komptine: tiers, and what each is for

The missing-invoice alarm is only as good as the matcher behind it: every booking it fails to match reads as "this pièce cannot be produced". Most entries on an alarm list turn out to be matching failures, not missing invoices — and each failure has a nameable cause:

| Cause | Example | Tier that answers it |
|---|---|---|
| Formatting noise in the number | journal `0123456` vs komptine `123456`; `1234567890 [9876543210]`; `1234567` vs `999/1234567` | relaxed number (≥6 chars, zero-stripped, containment) |
| One number, several komptine rows | a re-scan plus the paid copy | the row carrying the **allocation** wins — that is the pièce, the rest are copies |
| No amount on the 440000 line | parse gap | narrow on the date instead |
| The "number" is not an invoice number | the social secretariat's affiliation reference, shared by unrelated invoices | fall through to supplier+amount+date rather than stopping at *ambiguous* |
| Two rows inside tolerance | two taxi receipts a few cents apart on one day | prefer the cent-exact row |
| Foreign currency | a SaaS invoice of 50.00 USD in komptine, its EUR equivalent in the journal | supplier + exact day, **only** when a single candidate exists that day |
| Booking split across a page break | two bookings of one supplier, each cut by a page break | re-join fragments on `(year, booking_no)` |

The guards matter as much as the tiers: containment is refused on short numbers, the supplier+day tier refuses to fire when several candidates share the day (a company can hold several invoices of one supplier dated on one day), and a booking whose evidence points nowhere stays *ambiguous* rather than being guessed at. Merging page fragments cannot move any period total — it regroups lines, it does not re-read them: the per-period reconciliation against the SPF accusés is the invariant to re-check whenever this matcher is touched.

**What nothing can resolve:** identical receipts on one day, and a fragment whose invoice is already in komptine. A missing payment is not evidence that a pièce is not the company's, while the accountant deducting its VAT is evidence that it is: a document voided for lack of a matching payment is restored on that evidence.

### An alarm that passes on a wrong match is worse than one that fires

Reaching "clear" is not the same as being right, and the two failure directions are not symmetric: a missed match costs a line on a worklist, while a **wrong** match silences the alarm *and* attributes someone else's deduction to an unrelated pièce.

The relaxed tier's two halves are not equally strong evidence. Zero-stripped equality is still equality — the same number written with a leading zero. Containment is a guess: one number happening to appear inside another. On its own it would let a booking for a supplier's invoice `202401007` claim another document numbered `2024-01`, because the six digits `202401` sit inside `202401007`.

So a containment candidate is kept only while the booking's own 440000 amount does not contradict the document's total (`_corroborated_by_amount`); with no amount in the journal there is nothing to corroborate with and the rows pass through. The strong tiers have no such check: an exact number legitimately meets a different amount (a social-secretariat fragment, a two-month telecom invoice booked in halves). The supplier's real pièce is then found one tier down, by supplier+amount+date — often the copy that carries the payment and no number.

Since the deduction fact is derived from the archive rather than stored, correcting a match corrects everything downstream on the next read. A re-import must leave every filed quarter reconciled to its SPF accusé to the cent.

**The corollary for anyone auditing this data:** a passing alarm only covers the bookings that matched *nothing*. Wrong matches are invisible to it, so the matched set needs its own checks — targets flagged `not_invoice_or_assimilated`, targets whose amount contradicts the booking, one document claimed by several deducting bookings.

## Lost VAT is booked split — the accessory principle decides what is DNA

Input VAT whose deduction window (art. 4 AR n°3) lapsed unclaimed — timebar
state D — is a definitive charge of the exercise the window expired. Like the ISoc overlay, it is a
**register-linked booking**, never a hand-typed OD: `vat_write_offs` owns
the entry it creates, `post_vat_write_off` recomputes the pool live from the
timebar and refuses everything unsafe, and the réclamation page shows a
due/booked answer that cannot advertise a pool already posted.

The non-obvious choice is the **split**. Non-recovered VAT is not a
standalone charge for ISoc: it is an *accessory* of the expense it sits on
and follows that expense's income-deduction regime — lost VAT on a
fully-deductible cost is deductible, lost VAT on a 50 %-capped car cost is
50 % deductible. Rather than special-casing the DNA report, the split is
resolved **at posting time** and encoded in the entry itself:

- `lost_vat_breakdown` resolves each document's booked expense account(s)
  through its allocations and entry_document_links, weighted by
  `split_entry_document_weights` so a split entry binds the document to ITS
  lines, and rates each account — vehicle CO2 override for the
  document's own year, else the `DNA_INCOME_DEDUCTIBILITY` prefix, else
  fully deductible;
- the deductible slice debits **6403** (absent from the DNA table →
  deductible, surfaces nowhere in Cadre III), the capped slice debits
  **6404** (listed at 0 % → the add-back is exact *by construction*, no
  report machinery needed);
- a document with **no booked nature** (never allocated, or entries without
  an expense line) cannot demonstrate its accessory's regime, so it goes to
  the DNA slice in full — the cautious default: the books do not show the
  expense's nature, and its deduction is the taxpayer's to substantiate
  (art. 49 CIR92) — and is flagged `resolved=False` on the page. Deleting
  and re-posting after the document gets matched upgrades it;
- a document booked on the costs of a car whose 0 % the law leaves open (a car with CO2
  emissions ordered from 1 January 2026, in a period begun before: `design/biztax.md`,
  « Car costs under art. 66 », point 6; `vehicles.open_rate_accounts`) has a nature but no
  settled rate: it goes to the DNA slice in full too, `resolved=False` and
  `open_vehicle_rate` (frozen in `breakdown_json`), and the fill sheet of the write-off's
  exercise blocks until its rate is recorded (`komptine vat set-lost-rate`, below; delete
  and re-post the write-off around it). The vehicle rates a split reads are those of the
  write-off's own return (`read_by`, `vehicles.car_rate_year`).

The per-document breakdown that produced the split is frozen into
`breakdown_json`, so the entry stays explainable years later even if the
matching state has moved on; the page warns when the recomputed pool
diverges from the booked amount (journals imported since can move documents
into or out of state D).

### The pool is two-tier: certainty is automatic, judgment is recorded

State D alone under-states the loss: an invoice the accountants **never
booked at all** (timebar UNKNOWN) whose VAT was claimable and never claimed
is the same forfeited receivable once the window closes, and restricting the
pool to D would book the loss years late. `_write_off_pool_documents`
admits, besides state D, an **expired, bank-allocated UNKNOWN**
document:

- **automatically when its own quarter was NEVER filed** — no return exists,
  so the VAT cannot sit in one; mechanical certainty, no human input;
- **by recorded decision when its quarter WAS filed**
  (`lost_deduction_confirmations`): the VAT could in theory
  be inside the filed grid 59 (komptine may merely lack that period's
  journal), so "never deducted" is a judgment —
  `vat.confirm_lost_deduction` records it per document with a mandatory
  basis, audited (`lost_deduction_confirm`/`_clear`), refused while the
  expiry year carries a booked write-off (the frozen breakdown must not
  silently diverge), and undone via `clear_lost_deduction_confirmation`
  (mandatory reason). Surfaces: the réclamation page's candidate queue
  (confirm/clear forms), `komptine vat confirm-lost <doc> --basis …` /
  `clear-lost-confirmation`.

Presence-only documents (never allocated) stay out whatever their state —
VAT is never tallied from the mere presence of a document.

### A rate decision replaces the full-DNA default where matching is forever barred

The split's designed upgrade path — match the document, read its booked
lines — is permanently unavailable for a pièce dated in a **BNB-filed
year**: closed-year attach requires VAT-neutral documents, cross-year
allocation trips the filed-year guard, and either would move filed figures.
For those, `lost_vat_rate_overrides` records the income-deductibility rate
as a per-document decision (`set_lost_vat_rate_override` /
`clear_lost_vat_rate_override`, CLI `komptine vat set-lost-rate` /
`clear-lost-rate`): mandatory basis, audited (`lost_vat_rate_set`/`_clear`),
locked while the expiry year carries a booked write-off, and **final** —
it wins over a derived nature too (the `recoverable_vat_override`
precedent: a decision is taken as stated, the derived account trace stays
visible on the split).

### Capitalised purchases: the acquisition date decides, and a lapse never re-grosses the asset

For input VAT on a **fixed asset**, the deciding test is: *was the VAT
refundable at the acquisition date?* The acquisition value is fixed at that
moment (art. 3:13 KB WVV — it includes non-refundable taxes, and only
those), and what happens to the claim afterwards does not reopen it:

- **Never deductible — state E by position** (e.g. VAT on a machine used only
  for an exempt activity, archived with `deducted_vat = 0`). The VAT was non-refundable from
  day one, so
  it belongs in the acquisition value: `recoverable_vat_override = 0`
  capitalises it, the expansion honours the override (no netting, no
  phantom 411), and the charge reaches the P&L through depreciation over
  the asset's life. **Nothing further is booked when the deduction window
  closes** — the "freeze" is already in the base.
- **Deductible at acquisition but never claimed — state D.** The asset was
  correctly capitalised **net** and stays net forever: the company did not
  pay more for the asset, it forfeited a *receivable* (the derived 411
  claim). When the window lapses, the loss is the write-off of that lapsed
  claim in the **expiry year** via the `vat_write_offs` register above —
  never a retroactive re-grossing of the asset, which would rewrite a
  fixed acquisition value and require a depreciation catch-up for the
  intervening years. (`lost_vat_breakdown` rates a class-2 booked account
  as fully deductible → the slice lands on 6403.)

The D/E boundary is a judgment about the *position*, not the paperwork: an
archived `deducted_vat = 0` is E only when it reflects a genuine legal
position (e.g. an asset used only for an exempt activity). A mere oversight
on claimable VAT is D however it was booked — which is why the override
notes on the register rows state the basis, not just the flag.

## The deduction fact is derived from the journal archive, never stored

Whether an accountant who files the company's returns deducted an invoice's input VAT is read from `accountant_journal_bookings`, the archive of the parsed purchase journals: every booking with its `matched_document_id`, deducted VAT and return period. No flag is stored on `documents`. A stored one would have three defects:

- **it would have to be propagated.** The accountant's journal matches an invoice *number*, which often sits on a different copy of the invoice than the allocation the reports read; spreading the fact along `duplicate_of` chains would carry it across distinct invoices wherever a chain is not a single pièce.
- **it would go stale.** Improving the matcher re-points bookings at better rows, and the old flags would stay behind, disagreeing with the archive.
- **it could contradict its own source**, with nothing to say which is right.

`vat._deduction_facts` derives the fact at read time. Several bookings can claim one document (a re-booking across periods, a credit note carrying the invoice's reference): a booking that deducted VAT beats one that did not, then the latest `(year, period, booking_no)` wins. The fact lands on the pièce's **canonical row**, the one the report shows, via the map `_canonical_copies` builds.

**One row per pièce, the copy matched to the money.** `_canonical_copies` picks the copy allocated to a bank transaction or a journal entry rather than the chain's original, which is not necessarily what the bank paid. Where a chain carries several allocated copies they are all kept: such a chain is in practice distinct invoices, each separately paid, since two copies of one genuine pièce cannot both be allocated without over-allocating the transaction, which the allocation audit refuses. **A kept row represents itself**: only a *dropped* copy collapses onto the first kept one. Keeping several rows is only honest if each is classified on its own evidence — collapsed, a row would read UNKNOWN, its VAT counted a second time in the totals, and would surface as a write-off candidate for VAT the archive says was deducted.

**A deducted invoice missing from komptine altogether is an alarm**, read from the archive directly: `audit._check_deducted_invoices_missing_from_komptine` (severity error).

**The archive is replaced per journal year.** The import parses and matches every PDF *before* any write, and replaces only the years actually re-parsed: a journal that is not being re-parsed is not being retracted, so a run pointed at the latest exports alone leaves the earlier years' bookings in place, and an interrupted run leaves the archive as it was. `--replace-all` drops the whole source first, for deliberately retracting a bad ingest.

## VAT-exempt, franchise, and non-VAT-registered companies (0% input VAT deduction)

**Legal basis:** under **art. 44 and art. 45 §1 CTVA**, a company performing exclusively exempt activities (`vat_regime = 'exempt'`) has **0 %** right to deduct input VAT; under **art. 56bis §4 CTVA** (introduced by art. 15 of the law of 10 February 2026), a small enterprise under the franchise scheme (`vat_regime = 'franchise'`) likewise has **0 %** right to deduct input VAT. Under **art. 50 §1, 1° CTVA**, an art. 44 exempt entity need not hold a Belgian VAT number. Quarterly, monthly and mixed regimes require a recorded VAT number.

**Incomplete franchise identification**

A business can record `franchise` with its enterprise number first. Setup and company updates flag the missing VAT number, and doctor step 10 stays open until it is supplied. [SPF Finances](https://finances.belgium.be/fr/entreprises/tva/assujettissement_a_la_tva/regime_franchise_de_la_taxe/) requires VAT identification under the franchise scheme. Komptine never infers registration from the enterprise number. Entering the VAT number later keeps the gross treatment and leaves periodic filing off.

**Acquisition cost** Under **art. 3:14 AR/CSA**, non-recoverable VAT is part of the acquisition cost of an asset or of the expense — never a recoverable receivable on `411`. Under **art. 51 §2 CTVA**, reverse-charge purchases (grids 86/87/88) still generate 21 % VAT due on `451`; with 0 % deduction that self-assessed VAT increases the cost/asset and creates the `451` liability.

**Effective-dated policy:** `vat.load_company_vat_policy(conn)` (`VatDeductibilityPolicy`) evaluates `deductible_on(date)` from `company_info.vat_deductibility_history` managed by `company.set_company`. Direct overwrites via `PUT /company-info/vat_deductibility_history` are refused with HTTP 400. On an upgraded database that already holds closed or BNB/BizTax-filed years with no `vat_deductibility_history` row yet, those pre-upgrade locked years keep their historical `deductible=True` treatment automatically while open years from the next January 1 onward use `deductible=False`. Before the first new year closes, `company.preserve_legacy_vat_policy` saves the inferred policy so that the new snapshot cannot move that boundary. Fresh non-deductible setups record `vat_deductibility_history` immediately. When `company.set_company` changes input-VAT eligibility across closed years, BNB/BizTax-filed years, or filed VAT quarters/months, it locks only through the exact end date of the latest locked period (so filing Q1 allows an April 1 transition and ends `vat_filing` from Q2), refuses transitions that retroactively cover existing payroll 411 VAT, expired-VAT write-offs, or positive fixed-asset VAT overrides, and auto-anchors omitted `effective_from` to the day after the latest locked period.

**Single rule across every consumer:**
- `vat.resolve_vat_deductibility(..., company_deductible=False)` returns `Decimal("0")` ahead of per-account overrides and prefix caps.
- `journal.vat_expansion_atoms` (feeding `expand_entry_vat`, `vat_expansion_adjustments`, P&L, `pnl_by_entity`, trial balance, balance sheet, ledgers, and BNB rubrics) keeps ordinary purchases gross (TTC, `411 = 0.00`) and expands reverse-charge purchases (`86/87/88`) during non-deductible periods into `+21 %` cost/asset and `Cr 451` liability. Instalments of the same invoice VAT line on the same recognition date share the rounding residual. An entry viewed alone uses all those instalments to allocate the cents, with ties decided by entry and posting identifiers. Two €50.03 payments against one €100.06 line therefore show €21.01 in total, whether viewed separately or together. Each implied payment rounds independently on its own VAT date. A new implied payment in another period cannot move a cent into or out of the source period.
- `fixed_assets` evaluates `policy.deductible_on` on each allocated document's `document_date` (or implied `entry_date`, matching `journal.vat_expansion_atoms` even when acquisition/payment crosses a regime change), and enforces non-deductibility ahead of `recoverable_vat_override` on both read and write.
- `vat._timebar_documents` excludes non-deductible-period purchases so expired VAT write-offs (`post_vat_write_off`) cannot double-expense VAT that was never on `411`.
- `year_close.redistribute_wages` refuses `vat_lines` (real `411` postings) for non-deductible periods.
- `doctor.books_fingerprint` hashes the exercise's effective VAT eligibility (`policy.for_span(start, end)`) so changing VAT eligibility invalidates review (step 06) and handover (step 09) for affected years without disturbing earlier years.

## Preparing a VAT claim

On `/dashboard/vat/reclamation`, choose the year in which VAT became chargeable. The page opens on the cohort whose ordinary deduction window ends this calendar year (art. 4 AR n° 3). The deduction must be exercised in a periodic return **filed** by that 31 December, so a December or fourth-quarter return filed in January is too late; the page says so beside the countdown. For additional VAT first charged on a rectifying invoice, check whether the recipient could have exercised the deduction earlier and whether the conditions of circular 2025/C/23, paragraphs 10–16, are met (CJEU C-8/17, Biosafe). Each company's review records the applicable procedure and the action its representative must take.

The page also shows the periodic returns recorded for the selected year, their dates, references and grid 59. A grid recorded as zero shows 0,00 €. A blank one reads « non reprise · à vérifier sur l’accusé »: the CSV import keeps a cell entered as `0,00` and leaves a blank cell out. That import dates a return at the period end, so check the receipt for the effective filing date.

A receipt establishes the filing date. When a complete quarter has no recorded amount in grid 59, a journal booking showing a deduction needs reconciliation against the receipts, including any later return that carried it. The time-bar report gives it state `GRID_59_UNCONFIRMED`. The archive report lists it under « à rapprocher » outside the claim totals. A zero or missing grid can reflect netting or incomplete evidence. The booking alone cannot establish a deduction, an available claim or a write-off.

The purchase journal identifies entries in periods without a recorded return. The archive knows each entry's quarter, not its month, so `vat.filed_quarters` reads a monthly filer's returns per quarter: the quarter's own return or all three monthly returns settle it, and one or two leave its entries « à rapprocher », outside the journal totals and in time-bar state UNKNOWN. When the booking month is unknown, the time-bar reports a late deduction only if every possible receipt was late. Mixed or missing monthly dates require checking which return carried the deduction (`TIMING_UNKNOWN`). A signed paper return, a later deduction, a limit on deductible use or VAT due on sales can change the claim. The review therefore gives each alternative's net deduction and signed change in principal before and after a specified adjustment. The cash effect depends on the administration's settlement and any offsets. Journal amounts, unclassified documents and scenarios can cover the same purchases. Only the accounting figures refresh from the books. The review displays its own evidence date.

### Providing the private dossier

Set `KOMPTINE_VAT_CLAIM_DIR` on the company's service to the absolute path of **that company's directory** outside the checkout and any public web root. Give the service read access. Put the reviewed `dossier.json` and its selected PDFs in a four-digit chargeability-year subdirectory. A server hosting several companies receives a separate directory setting per service. Keep the original working papers outside it.

A synthetic review for `<company-directory>/2024/dossier.json` follows.

```json
{
  "enterprise_number": "0123456749",
  "year": 2024,
  "reviewed_on": "2026-05-15",
  "objective": "Établir la déduction sur les achats de matériel professionnel.",
  "scenarios": [
    {"label": "Usage professionnel documenté", "deduction": "84.00",
     "principal": "84.00", "adjusted_principal": "63.00"}
  ],
  "adjustment": "La seconde variation comprend la correction d’une vente.",
  "cash_note": "Le service doit encore établir les imputations.",
  "questions": [
    {"question": "La vente a-t-elle déjà été régularisée ?", "owner": "Comptable",
     "action": "Vérifier les déclarations suivantes."}
  ],
  "evidence": [
    {"period": "T2 2024", "source": "MyMinFin · accusé de réception",
     "finding": "La copie confirme le dépôt du trimestre.", "file": "accuse-t2.pdf"}
  ],
  "steps": [
    {"when": "Avant signature", "owner": "Mandataire",
     "action": "Pointer les grilles avec le relevé des factures."}
  ]
}
```

Use decimal strings for euro amounts and `null` for an unknown figure. A positive change in principal favours the company. Cite the source, period and finding for each reviewed reading of a MyMinFin extract, receipt or paper filing. `file` is optional on evidence and steps. Use a PDF copy with a simple basename of letters, digits, hyphens or underscores. Include only copies intended for the users of this company's dossier. A scan or OCR finding can explain an amount without changing the recorded grids.

The reader checks the review's enterprise number and year against the books and the requested year. The PDF route serves only files cited in the validated review. A missing copy leaves the source finding visible. To refresh the dossier, put the new copies in place first, then replace the JSON file atomically so that readers see a complete review.
