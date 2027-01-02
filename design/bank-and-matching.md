# Bank, Matching, and Booking Design Decisions

Design decisions related to bank import, entity resolution, counterparty rules, the matching engine, and the booking lifecycle.

## One auto-match pipeline

`find_match_candidates_progressive` runs the five strategies in priority order and
applies the sign and VAT-period warnings, capacity rules and closed/filed-year
filter before yielding each result. Both `POST /match/auto` and the SSE
`POST /match/auto-stream` enrich these same results. Strategy 1's ambiguous
transactions are excluded from strategies 4 and 5; strategy 5 is deduplicated
against strategy 4. Strategy 5 can resolve a strategy-4 ambiguity, so the engine
yields a final strategy-4 ambiguity update after strategy 5; the dashboard
replaces the earlier choices. The non-streaming consumers use that final view
(`final_strategy_results`). The closed and BNB-filed years and the filed VAT periods
are read once per run, into the `MatchContext`.
Entity-scoped previews filter the same full pipeline in both endpoints. The
streamed entity run (« Run for entity ») skips the global unmapped-counterparty
check and the unmapped-document warnings: unrelated transactions never block it.
The stream has no « Amount mismatch » warning; each proposal's `is_partial` says it.

## Booked vs Documented are independent states

**Context:** A bank transaction can have a journal entry (booked) and/or a linked document via allocation (documented). These are orthogonal.

**Decision:** "Booked" is derived from the existence of a `journal_entries` row — not stored as a flag. "Documented" is derived from the `allocations` table. Neither state implies the other.

**Why:** Bank fees need booking but have no invoice. A document can be attached before a journal entry is created. Coupling the two states would force artificial ordering constraints on the workflow and block valid intermediate states. Keeping them independent lets agents and people attach documents and book in any order.

## Counterparty rules as the learning layer

**Context:** When a bank transaction is manually booked to an account, that classification knowledge should persist for future transactions from the same counterparty.

**Decision:** The `counterparty_rules` table is the sole persistence layer for classification knowledge. Rules map entities (or entity categories) to default GL accounts (with direction-aware overrides for incoming/outgoing). They are manually created, not auto-learned — the system never guesses account codes from bank labels alone.

Rules can target either a single entity (via `entity_id`) or a category of entities (via `category`). Category rules avoid creating one rule per entity when many small entities share the same GL account. Resolution priority: entity-specific rule > category rule > no match. A line whose entity has neither may still take the rule of an entity whose name or alias its counterparty name, then its communication, contains (`_find_rule_by_text`, first match wins); a line without an entity takes none.

**Why:** A bank label is weak evidence of an account ("LOYER" can be a rent received or a rent paid). Requiring explicit rule creation ensures the human confirms the classification before it becomes a pattern. Category rules reduce rule maintenance overhead for entities with few transactions that all book to the same account.

## Entity mapping is a separate step from bank import

**Context:** After bank transactions are imported (`POST /bank/import`), each transaction has a `counterparty_name` but no `entity_id`. Both auto-match and auto-book refuse to run if any transaction carries a counterparty name no entity has. The question is whether entity resolution should happen automatically during import or as a separate user-triggered step.

**Decision:** Bank import inserts raw transactions without entity resolution (except for a hardcoded set of bank-fee names). Entity mapping is triggered separately via `POST /entities/aggregate`, which has two modes:
- **Full aggregation** (default): normalizes counterparty names, creates new entities and aliases, then links all unlinked bank transactions and documents.
- **Backfill only** (`?backfill_only=true`): links unlinked records using existing aliases and IBANs — no new entities created.

Matching is exact (`alias = counterparty_name`, case-insensitive), not fuzzy/substring. A bank transaction with counterparty "SUPERMARCHÉ EXEMPLE VILLE" will not match an alias "Exemple" — full aggregation handles this by normalizing names before creating aliases.

A line **without a counterparty name** (a bank's own fee, interest, a card settlement) is linked by its communication instead (`entities._link_by_communication`, at import and in `backfill_entity_links`): to the one entity with an alias the communication contains as a whole word, ignoring case. Never to the company's own entity — its transfers are recognised by IBAN, and a bank's communication may print the company's name; a communication that holds aliases of two entities links nothing. A line with a name is never linked by its communication: the name is the better evidence, and the rule above stays exact.

The normaliser (`entities._normalize`) strips, among others, a place at the end of a name, as card payments print the merchant's town. Which places is the company's: komptine strips Belgium's large towns, the municipalities of 100,000 inhabitants or more on 1 January 2026 by their official names (`entities.DEFAULT_PLACE_NAMES`, from the Registre national's population figures), and the company adds the places its own statements print, `komptine company set --place-names "…"` (the setting `place_names`, read by `entities.company_name_noise`). Each place is literal, in any case, accented or not. A list built from one company's statements would strip another company's supplier names, and a list of every municipality would strip names that are also words: hence a short neutral default and the company's own list.

**Why:** Entity resolution involves judgment calls — normalizing company names, grouping variants, deciding whether two similar names are the same entity. Running this silently during import would create entities the user never reviewed. Keeping it separate lets the user import quickly (idempotent, no side effects beyond inserting rows) and then explicitly trigger entity creation when ready to review the results.

**Trade-off:** Users must remember to call `/entities/aggregate` between import and auto-match/auto-book. Auto-match and auto-book enforce this by failing if a counterparty name no entity has exists, so the omission is caught early rather than silently producing incomplete results.

**A line without a name never blocks them.** Auto-book skips such a line while it has no party and lists it (`AutoBookResult.no_party`, `NO PARTY` in the CLI): it never books a line without an entity. The user gives it one with `komptine bank set-entity` (the PATCH route's writer, `bank.update_bank_transaction`) or with an alias its communication carries.

**Rule:** Do not add automatic entity resolution to the bank import path. The sequence is: import → entity mapping → auto-book/auto-match.

## Bank accounts own their GL accounts

**Context:** PCMN class 55 accounts (bank/financial accounts) have a 1:1 relationship with bank accounts (IBAN + currency). Creating the two separately invites orphaned GL accounts.

**Decision:** `POST /bank/accounts` auto-creates the 55xx GL account. If `account_code` is omitted, the next available 55xx code is assigned. `DELETE /bank/accounts/{iban}` auto-removes the GL account if no other bank accounts or journal entry lines reference it. The bank account is the single point of management for both records.

**Trade-off:** The GL account code can still be explicitly provided for cases where the user has a specific PCMN numbering preference. The auto-delete is conservative — it only removes the GL account when truly unused.

**Rule:** Never require a separate account creation step for class 55. Bank account registration is the single entry point.

## Bank import is atomic

**Context:** If rows were parsed and inserted one at a time, a parse error on row N would leave rows 1..N-1 in the database: a partial import, hard to diagnose and clean up.

**Decision:** `import_bank_csv()` has two phases: (1) parse every row upfront without touching the DB, (2) insert all parsed rows and commit. If any row fails to parse, the error includes the line number and no rows are inserted.

**Rule:** All-or-nothing for bank import. No partial file processing.

## A file wholly before the opening is refused, not warned about

**Context:** An import cannot be undone, so a statement of the previous year imported by mistake would stay in the books. A warning printed after the import would come too late.

**Decision:** `check_before_opening` runs in phase 1, before any write. It refuses a file when every one of its movements is dated before the opening of the books, which is the first OUV entry. A file that straddles the opening is imported, because a company's first statement often starts in December. Books without an OUV entry refuse nothing: a company constituted in komptine has no earlier year, and the capital deposit is often dated before the deed. `allow_before_opening` imports the file anyway, as the human's statement that its movements belong in the books, the same posture as `allow_lookalikes`. The Pleo pack importer reports such a file as an error and goes on to the next one.

## Sign-mismatch detection warns, never blocks matching

**Context:** A positive bank transaction (money in) should correspond to a sale invoice or purchase credit note; a negative bank transaction (money out) should correspond to a purchase invoice or sale credit note. But the document parser (LLM) often doesn't know whether a document is a purchase or a sale — it classifies based on the PDF content alone, without knowledge of the bank flow direction.

**Problem:** If the matching engine rejected sign-incompatible pairs, documents with a wrong `document_type` would remain permanently unmatched. The matching step is often the *first signal* that the classification is wrong — blocking it destroys that signal.

**Decision:** The matching engine matches on `abs(amount)`, entity, structured communication, etc., ignoring sign. When a match is created between a bank transaction and a document with an incompatible `document_type`, a warning is emitted instead of an error:

- `manual_match()` returns `(amount, sign_warning)` — the API surfaces the warning in the response.
- `find_match_candidates()` appends sign-mismatch warnings for auto-match candidates.
- `allocation_audit()` reports `sign_mismatches` in its errors section, catching the pairs already in the books.

**Sign compatibility rules:**
- `purchase_invoice` → bank amount must be negative (money out)
- `sale_invoice` → bank amount must be positive (money in)
- `credit_note_purchase_reversal` → bank amount must be positive (refund from supplier)
- `credit_note_sale_reversal` → bank amount must be negative (refund to customer)
- `tax_govt`, `receipt`, `other` → either sign (direction varies)

**Why warn, not block:** The parser operates without bank context. Blocking would force a manual reclassification step *before* matching, adding friction and leaving documents in limbo. Warning after matching lets the user (or an agent) fix the `document_type` with full context — they can see which bank transaction the document matched and infer the correct type from the payment direction.

**Rule:** Never reject a match solely because of a sign–document_type conflict. Always match, always warn. Reserve `ValidationError` for structural issues (missing data, duplicate allocations, entity mismatches), not for parser-derived classification that may be wrong.

## Amount+date matching never fuses two known entities

**Context:** Strategy 5 (`amount_date`) matches on amount within 0.01 and date within 62 days, deliberately ignoring entity so that it can catch pairs where one side's entity is missing or misassigned. Many of its candidates are therefore pure coincidences between unrelated counterparties: a taxi fare and an energy bill of the same amount two weeks apart. Merging the two entities to make such a pair fit would do more harm than the wrong allocation: every alias would move, and every later bank import would misattribute both counterparties. A coincidental amount+date collision is far more likely than a genuine cross-entity payment.

**Decision:**
- A pair whose TX and document have two different known entities is **never proposed** by strategy 5. It is emitted as a warning (`bank_tx_id` + `document_id` + explanation) so the user can fix the wrongly-attributed side (usually a mis-parsed document entity) or match manually.
- Exception: if either entity is flagged `is_intermediary` (payment processors like Wise, Pay.nl, card schemes), the pair is proposed and allocated **cross-entity without any merge** — mirroring `manual_match`'s entity rule, which `_create_allocation` enforces as the choke point.
- `_reconcile_entities_for_match()` never merges implicitly: a merge happens only on an explicit `entity_survivor` from the user (`POST /match/apply-selected`); a survivor id matching neither side raises. `MatchCandidate.entity_merge` remains in the schema but is always `None`.

**Why warn, not silently drop:** The warning preserves the signal — when the pair *is* the same purchase (e.g. an invoice whose supplier was parsed as the addressee), the wrong entity on the document is exactly what needs fixing, and the warning points straight at it. This follows the sign-mismatch philosophy above: surface, don't guess.

## A side without an entity is set first, never copied

**Context:** Strategy 5 proposes a pair as soon as one side has an entity, so the other side may have none. Copying the known side's entity onto the other one would let one coincidence of amount and date spread: the copied entity feeds strategy 4 and the per-entity booking rules, unlinking the pair does not undo it, and when the payer is an intermediary the invoice would get the intermediary as its counterparty.

**Decision:** one rule for `komptine match auto` and the matching page's `POST /match/apply-selected`: refuse. `_reconcile_entities_for_match()` never fills a side in, and the allocation is refused with its reason until someone sets the missing entity (an invoice's on its document page, audited; a payment's through an alias of its counterparty name) and selects the pair again. The pair is still proposed, so the page and the command show what waits for an entity.

**Trade-off:** one more step for a pair that was right, in exchange for no silent, unaudited attribution.

## A match selected on the matching page is all-or-nothing

**Context:** `POST /match/apply-selected` applies the pairs a user ticked on `/dashboard/matching`. For a replacement it unlinks the payment's current documents (`delete_allocation`), then `_reconcile_entities_for_match` (the survivor) and `_create_allocation` (entities, filed and closed years, both ceilings) judge the new pair. Committed step by step, a refused pair would leave the payment undocumented.

**Decision:** each selected match is committed on its own once the new allocation is accepted, and a refused one is rolled back: the unlinking, the merge and the allocation land together or not at all. `delete_allocation`, `entities.merge_entities` and `_reconcile_entities_for_match` take `commit=False` for this purpose; every other caller keeps the default, which commits. The matches selected before a refused one stay applied, as the page reports them.

## Cent differences are absorbed on the document, not the allocation

**Context:** Bank transaction amounts and document gross amounts sometimes differ by a few cents due to payment rounding, bank charges, or carried-over balance cents on recurring invoices. Something must absorb the gap so both sides reconcile to zero.

**Decision:** The difference is absorbed **on the document** with a `WRITEOFF` VAT line (`vat_rate = 0`, `vat_amount = 0`, `base_amount` = ±the gap) and `amount_incl_vat` adjusted to the amount actually paid (see `design/vat.md` "WRITEOFF grid code"). The journal entry stays the standard 2-line gross entry at the bank amount; the allocation covers the full bank amount. Nothing extra is stored on the allocation.

**Why not a write-off on the allocation:** an amount and an account stored there, with a 3-line journal entry (bank ↔ expense + a 659), would have to rebook the entry each time a gap appears, which conflicts with `account_locked`. The document-level WRITEOFF line covers both directions without touching the ledger.

**Rule:** A 1:1 allocation must satisfy `|bank_amount| - offsets == |document.amount_incl_vat|` (checked by `_check_bank_document_amount_consistency()`). When a cent gap appears, fix it on the document with a WRITEOFF line — do not invent allocation- or journal-level absorbers. Before matching, also consider whether the cents actually belong to the adjacent month's invoice (some suppliers carry small over/underpayments forward as "vorig saldo") — a cross-month allocation is more truthful than a write-off when both sides show the same residual.

## Offsets are metadata over the ledger, not a booking substitute

**Context:** `bank_transaction_offsets` links two opposite-sign, same-entity bank TXs that cancel out (payment ↔ refund, bounce ↔ re-debit). Offsets reduce a TX's allocable remainder (`_remaining_bank_amount`) and can mark a TX "Offset" on the doc-status ladder. They create no journal lines and have no VAT of their own. The audit exemption "unbooked is fine when fully explained by offsets" (`_check_unbooked_bank_txs`) makes their interaction with booking subtle.

**Decision / rules of use:**
- **Booked-ness must be symmetric within a pair.** Either both TXs are booked (each 2-line gross — P&L and the 55xx bank GL net out correctly; the offset is then pure doc-status/matching metadata), or both are unbooked and each is FULLY explained by offsets (net-zero wash that never touches the GL). *Mixed* booked-ness silently breaks the books: the booked side carries its gross into P&L and 55xx while the unbooked side's cash leg never posts — the bank GL diverges from the statement and P&L is over/understated by the offset amount, and no audit check catches it (there is no GL-vs-statement reconciliation).
- **Partial offsets therefore imply "book both sides".** A partially-offset TX cannot use the unbooked exemption (it isn't fully explained), so its partner — fully consumed by the offset — must be booked too, not left unbooked.
- **Cross-year pairs must be booked on both sides** (each year carries its own leg). A fully-offset-unbooked pair straddling Dec 31 would overstate the year-end bank balance by the in-flight amount. Large refund cut-offs use backward accruals, not offsets (see the accruals section of `design/core-principles.md`).
- **An offset TX must not also be an implied-VAT target.** The offset says "explained by another TX"; an implied link deducts the source document's VAT again in the target's period — a double count (an over-deduction on the transaction, and an inflated grid-82 base on a zero-VAT refund pair). **Guarded both ways:** `set_implied_vat` rejects a target with any offset (and a sign-mismatched source — a refund can't inherit purchase VAT), `create_offset` rejects a TX carrying an implied link, `get_eligible_sources` offers neither. The `_check_implied_vat_on_offset_txs` audit check (warning) surfaces a row written another way, to be resolved by deleting the link or the offset — the read-time VAT engine itself is offset-blind by design.
- **Both sides must be booked to the same non-55 account(s).** A wash nets inside one account; diverging accounts gross up both P&L lines and every per-account computation (DNA caps, 281.50 fiche totals, BNB rubrics), and a P&L↔B/S divergence corrupts the net result outright. `create_offset` enforces this when both sides are booked (`_booked_counterpart_accounts`); the "Offset account symmetry" audit check (warning, global) catches pairs that diverged later or were created raw. When documents exist for both movements (e.g. a sale invoice and its credit note, one side booked to an expense account and the other to a sales account), allocations are the mechanism, never an offset: delete the offset and allocate each document to its side.
- **Allocations + offsets may never exceed the TX amount.** The domain functions enforce it natively in both orders (allocation ceilings count offsets; `create_offset` caps at the remaining capacity), so "fully documented AND offset" is unreachable except by raw SQL — the "Offset over-explanation" audit check (error, global) catches exactly that (e.g. a batch offset laid over a correctly allocated invoice + credit-note pair).
- Create/delete are audit-logged on both TXs (`offset_create`/`offset_delete`; deletion snapshots the row — deleting an offset is otherwise unrecoverable since the table has no soft-delete).

**Rule of thumb:** an offset explains *documentation*, never *bookkeeping*. If a TX's money moved in a year, its journal entry must exist in that year regardless of any offset; the only TXs allowed to skip booking are within-year washes where both legs are unbooked and fully cancelled.

## XLSX statements normalise to the CSV row schema (hash parity)

**Context:** Pleo and IbanFirst export their statements as CSV or as XLSX. Both formats' dedup rests on content-hash `bank_ref`s computed from the raw CSV cell strings, and a company may import one period as CSV and again as XLSX.

**Decision:** The XLSX readers (`bank.py`) do not get their own parsers. Each workbook is normalised to the exact row schema the CSV export carries — Pleo: DictReader-style dicts keyed by header; IbanFirst: the 13 positional columns (the XLSX-only `Justificatif` column is dropped) — and fed through the existing per-row parsers. Cell values render to the *exact* strings of the CSV export (Pleo dates `DD.MM.YYYY`, all money columns 2-decimal), so a file imported once as CSV and again as XLSX hashes to identical `bank_ref`s and dedups fully.

Sheet selection is by header detection, not sheet order: a workbook may carry extra sheets (cover notes, a subset duplicating rows) that must not import. A sheet named "Pleo export" wins; otherwise the first sheet with a matching header.

**Raw zip/XML fallback:** some Pleo exports crash openpyxl outright (7-char `tabColor` violating its aRGB validation; "unsized" streaming sheets are handled with `reset_dimensions()`). When openpyxl fails, the workbook is read directly from the zip (`sharedStrings.xml` + worksheet XML). Dates then surface as Excel serial numbers — converted per known date column, deliberately avoiding `styles.xml` (the part that breaks openpyxl in the first place).

**Rule:** New statement-format XLSX support must reuse the CSV row parser via normalisation, and any value that feeds a content-hash `bank_ref` must render byte-identically to its CSV form.

## Counterparty accounts are validated, never trusted from the export

**Context:** IbanFirst's counterparty-account column (positional column 10) is not reliably an account: fee rows carry `FRAIS`, FX conversions carry `Achat / vente de devises`, and the exports with a `Justificatif` column shift some rows right by one — the expense attachment's *filename* sits in the account column and the real IBAN lands in the BIC column. Taken as it stands, the filename would become the `counterparty_account`, and entity-IBAN auto-learning would register it in `entity_ibans`, which raises a false IBAN-conflict on the coverage checks.

**Decision:** two independent layers, both shape-based (`utils.looks_like_iban` / `looks_like_account_number`):

1. **Parser** (`_ibanfirst_counterparty_account`): column 10 is accepted only when it is uppercase-alphanumeric with at least one digit (IBANs, plus bare account numbers of non-IBAN countries such as the US). Otherwise the IBAN is recovered from column 11 when that value is IBAN-shaped — unambiguous, because a BIC is at most 11 chars and the IBAN shape requires 14. The content-hash `bank_ref` hashes the **raw** column-10 value, so the filter never changes a reference.
2. **Auto-learn** (`entities.learn_iban`, used by backfill and the dashboard entity-assignment path): the normalized value must be IBAN-shaped or digits-only (6–20) before it may enter `entity_ibans`. Exotic real identifiers (e.g. a BIC concatenated with an account number) are deliberately not auto-learned — `add_iban` remains the explicit, permissive escape hatch.

The Belfius PDF parser needs no such filter: its counterparty extraction is already anchored on an IBAN-shaped regex with a 14-char minimum (regression-tested against attachment filenames in the narrative).

**Rule:** anything that writes `entity_ibans` automatically must shape-validate first; a statement parser must not store free text in `counterparty_account`; and parser-side filtering must never change what feeds a content-hash `bank_ref`.

## Pleo pack importer skips, never guesses

**Context:** `komptine import pleo-pack` automates the import of card expenses and the attachment of their receipts. A wrong automatic allocation is far more expensive than a skipped one.

**Decision:** every ambiguity is a reported skip, not a heuristic: receipt numbers shared by several transactions (the GENERIC export reuses a placeholder id on receipt-less rows), multiple *differing* files for one number (byte-identical copies are fine), file hashes that are already documents, composite duplicates (document still created, flagged, not allocated), incomplete LLM parses, and documents dated in another year whose BNB accounts are filed (`year_close.is_bnb_filed` — allocating would inject VAT into published figures at read time). Receipt pairing is filename-prefix on the export's Receipt-number column (leading dots stripped for hidden copies; the number must end at a digit boundary). Entity alignment before `manual_match`: the transaction's entity is authoritative for the document; an entity-less transaction adopts the document's. `--dry-run` computes the whole plan with zero writes and zero LLM calls.

## Filed-year documents cannot be allocated cross-year (universal guard)

**Context:** Accrual-basis VAT recognises a directly-allocated document's VAT — and the P&L net-of-VAT split — at the document's own `document_date`, at read time. Allocating a document dated in a BNB-filed year to a bank transaction in an open year therefore *retroactively changes the filed year's published figures*: its P&L moves away from its filed snapshot, and the integrity check shows the differences.

**Decision:** the hard block lives in `matching._create_allocation` — the single choke point every allocation path flows through (`manual_match`, `apply_match_candidate`, `POST /match/apply-selected`, the CLI interactive accept, pleo-pack). `check_document_year_not_filed` raises `ValidationError` when the document year differs from the transaction year and the document year is BNB-filed, a year of a long first exercise deposited under its last year included (`year_close.bnb_filed_calendar_years`), naming the document date and filed year. Two complements:

1. **Candidate filtering** (`find_match_candidates_progressive`): filed-year cross-year pairs are never *proposed* — they are dropped with a warning dict (`bank_tx_id`, `document_id`, text) so dry-run users see why, instead of aborting a whole auto-match application at the choke point.
2. **`entry_document_links`** recognise VAT at `edl.vat_date`, not the document date, so `POST /journal/entries/{id}/link-document` blocks (409) on a `vat_date` falling in a BNB-filed year, a year of a long exercise deposited under its last year included — a filed-year *document* linked with an open-year `vat_date` is fine (that is exactly the "fold the VAT into the open year" correction pattern).

Deliberate corrections use the explicit `allow_filed_year` override (API bodies, `manual_match` kwarg, CLI `--allow-filed-year`): superuser-only in the API, it needs a `username` and a non-empty `reason`, and `manual_match` writes the audit row itself (action `filed_year_override`), so the CLI is audited too. It changes a filed year's published figures, so it is never a user's (or an agent's) call. Same-year allocations into a filed year need no separate guard: filing requires the year closed, so the transaction-date `check_year_closed_for_date` already blocks them.

**Rule:** any new code path that creates or deletes an `allocations` or `entry_document_links` row must either go through `_create_allocation` / `delete_allocation` / the link-document endpoints, or apply `check_document_year_not_filed` and `check_document_year_not_closed` (resp. `year_close.year_lock` on the VAT-recognition date) itself.

## A closed year is reopened before a document moves it

**Context:** the filed-year guard above protects BNB-filed years. A document dated in a year that is closed but not yet filed moves that year just as well when it is allocated to a payment in an open year (or a link is given a `vat_date` in it, or either is removed): its VAT is recognised at its own date, so the closed year's figures would move and its snapshot silently stop matching.

**Decision:**
- `matching.check_document_year_not_closed` (in `_create_allocation`) refuses a cross-year allocation of a document dated in a closed year; auto-match drops such pairs into warnings; the link-document `POST` answers 409 for a `vat_date` in a closed year. Unlinking is refused the same way when the document's year (resp. the `vat_date`'s) is closed **or** BNB-filed: removing the link moves the year as much as adding it.
- The way through is to reopen: `reopen_year(conn, Y, *, reopened_by, reason)` supersedes Y and every closed year after it (a later year's opening carries Y's closing), refuses when Y or any later year is BNB-filed, and audits each year (action `reopen`, with the reason). `reopen_closed_year=True` on `manual_match` / `POST /match/manual` / the link-document `POST` (superuser-only, reason mandatory) reopens in the same call, committed with the allocation or rolled back with it. The dashboard's Reopen button asks for the reason.
- Two exemptions need no reopen: `allow_closed_year` (a VAT-neutral attachment moves no figure) and `allow_filed_year` (the superuser's deliberate filed-year correction: a filed year cannot be reopened, so the override leaves its snapshot current).
- A third year can move: the one of a movement that reads its VAT from the payment through an implied-VAT link, recognised at that movement's own date. `delete_allocation` asks `implied_vat.check_source_free` and `_create_allocation` asks `check_match_free`: a document is neither unlinked from nor matched to a payment that a closed or BNB-filed year reads, and a match on the reading movement itself, which would replace its link, is refused there too (`allow_closed_year` included). Detail and the document-side writers: `design/vat.md`, « Implied VAT ».
- The allocation is half of what the document's year reads; the other half is the **entry of the payment**. Without an entry the document is not in the return, and the account of each line says how much of its VAT is deductible and which account that VAT is taken off. An invoice of December paid in January therefore puts 21.00 of VAT in December's year from an entry of January: booked on a restaurant account instead, that year's input VAT goes to 0.00; on another account deductible at the same rate, the VAT leaves one account of that year for another. So while a payment carries a document dated in a closed or BNB-filed year other than its own, `journal.payment_document_hold` refuses the journal's three writers, which every path goes through: `delete_journal_entry` (unbooking, and every rebooking: by hand, in bulk, on a match, for a settlement, through the cascade of a void), `update_journal_entry` when accounts or amounts change (date and description stay free), and `create_journal_entry` for a payment matched before the close and still unbooked. `_entry_protected_reason` gives the same answer first, so `komptine match auto` leaves the candidate before writing its allocation. A VAT-neutral document holds nothing. One case passes: the **first** booking of a payment whose document of a BNB-filed year was matched to it by `allow_filed_year`. A filed year cannot be reopened, and booking that payment completes the correction the override stands for; once booked, the entry is held like any other. The override is read from its audit row (`filed_year_override` on the payment, `journal.override_matched_documents`), and it stands for one filing: the row records the document's exercise and when that exercise's BNB filing was recorded (`filed_year`, `filing`), and it answers only while the document is still dated in that exercise and that filing still stands. A filing withdrawn and recorded again, or the document dated since into another exercise, needs a new decision; a row from before that record answers only for a filing recorded in an earlier second than itself: its time is to the second, and within the same second which came first is unknown. A document matched while its year was still open, then closed and filed with the payment unbooked, carries no decision at all. In every such case booking the payment is refused like any other write that moves the deposited year.

**What these checks do not name, the judge catches.** The matching, unlinking, voiding, relining and journal writers run inside `locked_years.hold`: a write after which a closed or BNB-filed year no longer reads as its snapshot is undone and refused, whatever the path. So are one more document on a payment booked on several accounts that carries a document of that year, the other document of such a payment unlinked, voided or given another amount, and an open-year entry or document linked with a `vat_date` in that year. See `design/core-principles.md`, « A locked year reads as its snapshot after any write ».

**Why:** a closed year is the state the accounts were signed off in. Changing it should be a visible decision, by someone allowed to make it, with a reason on record, and it should carry the later years along, since their openings depend on it. A filed year, and every year before a filed year, never moves through this path: only withdrawing a filing, an explicit superuser step, opens the way.

## `komptine match auto` never rebooks a protected entry

**Context:** `komptine match auto` applies each accepted candidate with `matching.apply_match_candidate`, which rebooks a transaction that is already booked: `_rebook_on_match` commits the new allocation, deletes the journal entry and books it again. Some entries must not be deleted: a position closure, an accrual, a wage redistribution or a direct document link points to them (`_entry_protected_reason`). Without a check first, the delete would fail on the foreign key after the allocation is committed, and stop the run with the remaining candidates unoffered.

**Decision:** `apply_match_candidate` refuses such a candidate with a `ValidationError` naming the reason, before anything is written. The command skips a refused candidate with its reason and goes on with the next one. The dashboard and `POST /match/apply-selected` allocate without rebooking, so they do not need the check.

## Attaching documents to a closed year (`allow_closed_year`)

**Context:** Supporting documents routinely surface *after* a year is closed and BNB-filed — a supplier sends an invoice late. `manual_match` (and `_create_allocation`) block any allocation to a TX in a closed year (`check_year_closed_for_date`), and a full withdraw-BNB → reopen → attach → reclose → re-mark cycle is heavy: it regenerates snapshots and filing timestamps for a change that moves no figure.

**Decision:** `manual_match(..., allow_closed_year=True, username=...)` skips the closed-year block under two hard conditions, enforced in the function (not the caller): a `username` for the audit trail (action `closed_year_attach` on the bank transaction), and a **VAT-neutral document** per `vat.document_is_vat_neutral` — every VAT line has `vat_amount = 0` AND a grid outside the VAT return (`NON_VAT_GRIDS`: TAX/OTHER/WRITEOFF) or no grid. Real purchase/sale grids are rejected even at 0 VAT (their base feeds the computed return's informational grids), as are autoliquidation grids (55/56 derive from base at read time). `documents.unvoid_document` applies the same gate for reviving a voided document dated in a closed year (audit action `unvoid`; no cascade — former allocations are not recreated). The API (`POST /match/manual`, `POST /documents/{id}/unvoid`) restricts the flag to superusers.

**Why:** attaching a pièce justificative is documentation, not accounting — but only when the document expands to nothing. The VAT-neutral gate makes "this cannot change published figures" a structural property instead of an operator promise: the closed snapshot, the computed VAT return and the P&L net-of-VAT split are all provably untouched because every read-time expansion of the document is zero. Anything VAT-bearing still requires the full reopen cycle, which is exactly when its heavier ceremony is warranted.

**One more condition, on a payment booked on several accounts:** the document's own expansion is zero, but the split of a payment's documents over its accounts is read from their amounts (`journal.apportion_document_weights`), and a newcomer equal to a line takes that line. A payment of 242 booked 100 deductible and 142 not, matched to an invoice with 21 of VAT, deducts 8.68; attach a notice of 100 with no VAT and the invoice sits on the 142 alone: 0 deductible, in the closed year. So `_create_allocation` asks `journal.attachment_moves_shares` (the rule itself, run with and without the newcomer) and refuses the attachment when a document already there would change its share of a line, until the year is reopened. A newcomer that takes no line (121 in the example), a payment booked on one account, and one that carries no other document pass as before.

## FX over-allocation is judged at the payment-date rate, in the document's currency

**Context:** An allocation is stored in its bank transaction's currency; a foreign-currency invoice paid from the EUR account therefore has an EUR allocation against a `amount_incl_vat` that is not EUR. Converting the *document* at the fiscal **year-end** rate would need a tolerance wide enough to swallow a whole year of currency movement, in which a genuinely wrong FX match hides comfortably.

**Decision:** value **each payment at its own payment date** — the nearest X→EUR rate published on or before the bank transaction date, the same convention as `find_fx_match_proposals` — and compare in the **document's** currency, not in EUR. Two consequences allow a narrow band:

1. A multi-instalment invoice paid across a moving rate is not penalised for the movement, so the band only has to absorb the bank's spread over the ECB reference; it is **10 %**.
2. An allocation whose bank transaction is *already* in the document's currency is compared as it stands — translating it would invent a deviation (a USD invoice paid from the USD account would read as over- or under-paid by the rate's movement).

The check applies no `total_allocated > amount_incl_vat` pre-filter to foreign-currency documents: in a currency worth less than the euro the EUR sum stays *below* the face value while genuinely over-paying the invoice. A payment with no published rate (`MissingRateError`) falls back to face value under a deliberately loose 50 % band and is reported without the "at payment-date rates" label, so a comparison that could not be made never reads as one that was.

A card payment above its receipt (a receipt total that does not match what the card was charged) is an individual review item, not a reason for a global band.

## A recurring structured comm is a correspondence, not a pièce

**Context:** Several live documents can share one structured communication — the normal case for a permanent payer reference, see `design/documents-and-files.md`. Picking the first that carries it, or the first whose amount matches, would be arbitrary.

**Decision:** a reference carried by more than one open document is non-identifying.

- Pass 1 matches only when **exactly one** open document has the transaction's amount. Several is an `AmbiguousMatch` — the choice goes to the user, never to list order. None yields one warning per transaction that says what is actually true ("recurring reference carried by N open documents"), with **no** `document_id`, because there is no pièce to point at.
- Pass 2 (digits in free text) skips references held by several documents outright. Digits in free text are weaker evidence than a parsed reference field; combined with a reference that names a whole correspondence they are worth nothing.
- A transaction whose ambiguity strategy 1 has already surfaced is filtered out of strategies 4 and 5, so the UI never offers two competing choices for the same transaction.

**Why ambiguous rather than "pick the closest date":** these are re-statements of one debt — an account statement, a payment demand, a reminder — and which one is *the* pièce is a judgement about what the payer was acting on, not an arithmetic fact. A date heuristic would silently pick one.

**Effect:** matching an account statement to the payment that settles it documents the payment; it moves no figure.

## Payment-processor settlements: the net payout is not the sale

A processor (Stripe, and the same shape for any PSP) pays out **net**: one bank
credit per batch, already reduced by refunds and fees. Booking that credit to an
income account is the intuitive move and it is wrong three times over — the
turnover is understated by the fees, the refunds vanish, the fee expense and its
reverse-charge VAT never appear, and the income account ends up with no pièce at
all, the bank line being its own only evidence.

It cannot be repaired by attaching documents to the bank line. **Allocations may
never exceed the transaction amount**, so a net payout can never carry its gross
sales; there is no amount of matching that makes 3,000 of sales fit a 2,500
credit. The settlement and the sales are two events, and komptine models them as two
(`stripe_payouts.py`):

    bank credit   55xx debit net      / 499 credit net       (a transfer, doc-exempt)
    sales OD      499  debit gross    / 70xx credit gross    + one document per charge
    refunds OD    70xx debit refunds  / 499  credit refunds  + credit notes
    fees OD       656  debit fees     / 499  credit fees     + fee documents

`70xx` is the income account the import is given (`--income-account`).
`499` nets to exactly zero per payout **by construction** — that is the check that
the batch is fully explained, and it is asserted before anything is written.
Refunds and fees get their own entries rather than extra lines because
`entry_document_links` bounds a link set by the entry's own debit total: folding
them into the sales entry would put the documents over that ceiling.

Three rules that are not obvious:

* **The reconciliation report is authoritative for amounts; the fees report only
  splits them by supplier.** Attributing fees from the fees report directly
  double-counts, because a refund's balance transaction shares its original
  charge's 16-character id core; the plan's check against the booked bank
  credit catches it.
* **A fee is incurred when the charge is processed, not when the balance is paid
  out.** The two straddle a quarter boundary whenever a payout falls early in a
  new quarter, and dating the fee at the payout pushes its reverse-charge VAT
  into a period that may already be filed, which is why `PayoutPlan.fee_date`
  reads the fee's own `incurred_at` and falls back to the last charge date, never
  the payout date.
* **Validate before any write.** The remote connection holds a transaction from
  its first write until a commit (`design/db-transport.md`), but a write that is
  already committed cannot be taken back. So every account, grid, amount and
  duplicate check runs as a preflight over the whole batch: the import either
  starts clean or does not start.

**The documents' numbers** are `<prefix>-<core>[:<order id>]` for a sale and
`<prefix>-R-<core>[:<order id>]` for a refund. The prefix is the company setting
`ticket_document_prefix` (`komptine company set --ticket-document-prefix`), and
the counterparty of every ticket document is the setting `ticketing_platform`
(`--ticketing-platform`), never the buyer. komptine has no default for either, so
the import refuses without them. A prefix can change from one series or one year
to the next, so the number does not decide whether a payout is imported twice:
the preflight refuses a charge or a refund that the import has documented already
(same document type, id core and date), whatever the prefix and the order id its
number carries.

### Rates follow the item, not the ticket

A ticket order can bundle supplies taxed at different rates, and Belgian statutory
rates (AR n° 20 du 20/07/1970) split it: **access** to cultural/entertainment
installations at 6 % (tableau A, rubrique XXVIII — the art. 44 §2 9° exemption is
for non-profit operators only), **accommodation** at 6 % (rubrique XXX),
**activities** with no reduced rubrique at 21 %, and a **voluntary donation**
conferring no additional benefit outside the scope altogether (art. 2 CBTVA; CJEU
*Tolsma* C-16/93), carried on a non-VAT grid rather than at a rate. E.g. a concert
ticket sold with a hotel night, a workshop and an optional donation is four lines:
6 %, 6 %, 21 % and out of scope.

The item breakdown is not in the processor's reports — it describes every charge
by the checkout descriptor — so it comes from the ticketing platform's order
notifications (`--orders-dir`, a folder of one `.txt` file each), joined on that
same id core. An **unrecognised item label falls to the standard rate**,
deliberately: a reduced rate applies only to what the item is shown to qualify
for (AR n° 20, table A), and a rate too high only over-declares and shows up in
the dry run. A charge with no order at all falls to access, the main item of a
ticket, and is warned about (« whole charge treated as event access »).

**The words that give a nature.** komptine knows the legal categories' words in
English, French and Dutch (`DEFAULT_ITEM_WORDS`: entrance, entrée, toegang…;
accommodation, hébergement, overnachting…; donation, donatie…). A seller names
its own products, and those names are the company's: it records them once,
`komptine company set --ticket-item-natures "day pass=access"` (the setting
`ticket_item_natures`, `words=nature` pairs; access, accommodation or donation,
never activity, which is what a label without any word is already). The company's
words join komptine's, and its nature wins on a word both give. A label with
words of several natures takes the first of donation, access, accommodation,
whichever list the words come from.

## CODA and the statement file: one check for every bank

**Context:** komptine has a parser for some banks' own exports (AION, BNP, KBC, Pleo, IbanFirst; Belfius PDF). For most other banks the only file at hand is the PDF statement, whose layout differs from bank to bank (and from year to year). A deterministic parser per PDF layout needs real samples of each — which the repository must not hold — and would break silently on the next layout change.

**Decision:** two formats that cover every bank, both LLM-free inside komptine (`statements.py`):

1. **CODA** (Febelfin v2), the coded statement every Belgian bank delivers on request — the format the playbook asks for first. Parsed record by record; a total with details (globalisation code) is imported as its details, which must add up to it. The standard (§5.4) repeats the globalisation code on the last detail, which ends the globalisation — totals of several levels nest — and banks that leave it out end it with the movement: both layouts are read. A day without movement may come as an *empty file* (records 0, 1 and 9, no new balance): a statement without movement that keeps the date of the previous balance, still chained. A non-zero third decimal is refused rather than rounded.
2. **The statement file** (`komptine-statement/1`, JSON): when the PDF is all there is, the agent keeping the books reads it — text layer or scan — and writes the file. komptine does not try to read the PDF; it checks what was read.

Both go through the same gate before any write: **each statement foots to the cent and consecutive statements chain** — the next one opens on the day the previous one closes (a statement file may open on the day after: many PDFs print the first day of the period), at the balance it closed at, and its number follows (CODA: the coded statement's number, +1 per file, from 001 each year). IBANs and structured communications pass their check digits, amounts have at most two decimals, and every movement lies inside its statement. A misread digit, a skipped line or a wrong sign therefore cannot reach the books: the statement's own balances prove the reading, which is what makes an agent-read PDF as safe as a bank export. The agent is told never to adjust an amount to make a statement foot.

**The chain runs across imports** (`bank_statements`): balances alone would let a missing statement whose movements net to zero pass, and would hold within one file only. Every statement imported from CODA or a statement file — with or without movements — is recorded with its dates, balances and number, and the next import is chained to the statements held, on both sides (an earlier statement imported later must close where the held one opens). A statement that cannot be had passes only on the human's `--allow-gap`; overlapping statements and a balance that does not carry over never pass.

**References name the statement, then the movement:** `CODA-<closing date>-<statement>[-<coded number>]:<sequence>[-<detail>]` (the bank's own sequence numbers), `STM-<closing date>[-<number>]:<hash of date, amount, counterparty, communication>-<occurrence>` with `001` and `1` read alike. A statement-file reference says *what* the line is, not *where* it sits on the page, so a second reading of the same page gives the same references in any order. The movements held for a statement are those whose reference starts with its key, which makes a second reading comparable to the first: **read exactly as held, it adds nothing; read otherwise** — a line more or less, another amount, sign, date, value date, counterparty, communication or balance — **it is refused**, listing both readings, never silently inserted or skipped (a reference based on the line's position would store a shifted last line twice, and silently drop a corrected reading). If the file is the right reading, `--replace --reason` replaces the held one, audited (`audit_log` action `replace`, entity `bank_statement`, with every removed movement in full), only while none of the held movements is in use — booked, matched, offset, given implied VAT, linked to an asset or accrual, annotated, locked, or changed by hand (`bank._MOVEMENT_USES`, kept complete by a test against the schema's foreign keys). That is the one place a bank movement is ever deleted.

**Duplicates across exports:** each export has its own references, so the same movement imported from the CSV and from the CODA would be stored twice. **Every import, whatever its format**, refuses movements the account holds already with the same day and amount from another kind of export (`bank.check_other_exports`, the kind read from the reference's shape), listing them; the human's `--allow-lookalikes` imports them anyway once checked to be different movements. Between CODA and statement files the chain of statements decides instead. A statement lists every movement of its period, so a CODA or statement-file import also refuses a statement when the account holds, strictly inside its period, a movement of another export (`check_not_held_elsewhere`). The first and last days are shared with the neighbouring statements — a statement may list movements of its opening day, as the parser accepts — so there a movement of another export is refused when the file has one of the same day and amount.

**Rule:** a new bank needs no new parser: CODA, or its PDFs through the statement file. A per-bank PDF parser is worth adding only from anonymised samples, and must keep the same footing check.
