# CLAUDE.md

Guidance for agentic coding in this repository.

This file is the **index**. It states what exists and the rules you must not break before knowing
where to look; the detail lives in four reference files, and you are expected to read the relevant
one before working in that area:

| Read this | When you are working on |
|---|---|
| [`design/schema.md`](design/schema.md) | any table: field lists, writers, guards, and why each exists — plus the read-time data flow (doc status, implied VAT, matching engine, VAT expansion) |
| [`design/modules.md`](design/modules.md) | any module in `src/komptine/`: the long form of the table below |
| [`design/api-surface.md`](design/api-surface.md) | any endpoint: full REST + dashboard surface with guards, mandatory bodies, role restrictions |
| [`DESIGN.md`](DESIGN.md) | rationale behind architectural choices, organized by topic under [`design/`](design/) |

Any agent new to the repository — and every agent keeping a company's books — starts with
[`AGENTS.md`](AGENTS.md) (the rules every agent follows) and the step-by-step
[`docs/playbook/`](docs/playbook/README.md).

The shared workflow index in `AGENTS.md` makes the `.claude/skills/` instructions accessible to
Codex and other agents by direct file reading; keep one source for each workflow.

## No real names

Never write the name or data of a real company or person (a client, a supplier, an accountant,
an official, staff) in code, identifiers, comments, tests, docs, migrations, commits, branches,
pull requests or issues. Say "a company", or use synthetic data (`Alpha NV`, `Jean Exemple`). The
banks and platforms whose files komptine reads are not client data. Nor a company's story without
its name (its figures, events, dealings, tax positions): write the rule and its reason, with a
synthetic example.

## GitHub comments

`gh` publishes a comment as the logged-in user. Leave that author as it is. Any issue comment, pull request comment, or review you post has the same trailer as its first line and its last line, with a blank line between the trailer and the text. Name the agent that is writing: `— Grok`, `— Claude`, or `— Codex`. The trailer is ordinary visible text.

## Project Overview

`komptine` is a Belgian double-entry accounting system:
- Click CLI (`komptine ...`); FastAPI REST API + Jinja2 web dashboard (`komptine serve`)
- libsql (Turso) remote DB, or a local SQLite file in **local mode** (`komptine setup`); schema + migrations, no ORM
- LLM document parsing (Anthropic, `docparse.py`); Cloudflare R2 file storage (S3 via boto3), or a local folder in local mode
- Domains: documents, bank, journal, matching, VAT, implied VAT, reporting, FX, entities, rules, fixed assets, accounts, opening balances, accruals, wage redistribution, audit, biztax, vehicles, fee fiches (281.50/Belcotax)

Agents and API clients are the main users. The `GET /guide` endpoint (`api.py`) is a
machine-readable workflow guide — keep it consistent with the actual API surface (esp.
`additional_endpoints`, `agent_workflows`) in the same commit as any endpoint change.
Route docstrings also publish this guidance at `/openapi.json` and `/docs`.

## Tech Stack

Python >=3.11 · libsql/Turso · Click · FastAPI + uvicorn + python-multipart · Jinja2 (`src/komptine/templates/`) · markdown-it-py · xmlschema (Intervat XML checked offline) · openpyxl · boto3 · anthropic · pytest + ruff.

## Database Schema — index

Full field lists, writers and guards: [`design/schema.md`](design/schema.md).
`src/komptine/schema.sql` is the starting state; `migrations/500_first_rows.sql` is the first migration and the next one is `501`.

### Financial core
- **accounts** — Chart of Accounts (PCMN), PK `code`. `doc_required` = read-time documentation *policy* only, set via `accounts.set_doc_required` (audited, username + reason), **never raw SQL**. Seeded chart and an SRL's apport on 1109 / 1119: `design/schema.md`.
- **bank_accounts** — IBAN→GL mapping, PK `(iban, currency)`. Must be registered before bank import; auto-creates/removes the 55xx GL account.
- **bank_transactions** — Bank statement lines, UNIQUE `(bank_account, currency, bank_ref)`. ⚠️ `account_code` is the tx's **own** 55xx bank account, NOT the booking attribution (derive that from `jel.account_code NOT LIKE '55%'`). `doc_not_required` written only via `bank.set_doc_not_required` (`username` + `reason`, audited). An import refuses look-alike movements held from another kind of export (`bank.check_other_exports`). Never deleted, except an unused statement reading the human replaces (`--replace --reason`, audited).
- **bank_statements** — Each statement imported from CODA or a statement file, with or without movements (balances, dates, number; `statement_key` = prefix of its movements' `bank_ref`). Written only by `bank.import_bank_csv`; the next import chains with it, and a different reading of it is refused.
- **documents** — Invoices and credit notes, PK `id` (= file hash). `duplicate_of` (date, currency, exact Decimal amount, side, polarity and own-sale number, with payment links and filed periods protected), `addressee_entity_id` (NULL = pending-addressee queue, never defaulted to own company), `not_invoice_or_assimilated` (audited setter). Filtered `is_void = 0 AND not_invoice_or_assimilated = 0` throughout.
- **accountant_journal_bookings** — an accountant's purchase-journal parse. ⚠️ **Whether an invoice's input VAT was deducted is DERIVED from here at read time** (`vat.vat_timebar_states`), never stored. The document and journal detail pages use the same classifier on the linked pièces.
- **document_vat_lines** — VAT breakdown per doc: `vat_rate`, `base_amount`, `vat_amount`, `vat_grid_code`.
- **journal_entries** — Double-entry postings. `journal_code` (ACH/VEN/FIN/OD/OUV), `bank_transaction_id` UNIQUE.
- **journal_entry_lines** — Debit/credit lines. Document link derived via `allocations` or `entry_document_links`.

### Linking & matching
- **allocations** — Bank tx ↔ document (many-to-many). ⚠️ **Removal goes through `matching.delete_allocation(conn, alloc_id, *, username, reason)` and nowhere else** — unlinking un-documents a payment AND withdraws that document's VAT from the computed return; audited on **both** sides.
- **entry_document_links** — Journal entry ↔ document directly (no bank tx). `vat_date` controls VAT recognition independently of `je.entry_date`. Unlinking requires a reason, audited on the entry link and the document.
- **entities** / **entity_aliases** — Canonical counterparty master (`is_intermediary` allows cross-entity manual allocations) + aliases (`alias UNIQUE COLLATE NOCASE`).
- **counterparty_rules** — Auto-booking rules per entity or category (mutually exclusive). Resolution: entity rule > category rule > none.
- **bank_transaction_offsets** — Two bank txs that cancel out. No VAT implications; create/delete audited on both transactions.

### Support
- **vat_submissions** — External receipts audited even after close. Filed status via `vat.submission_is_filed`.
- **vat_write_offs** / **lost_deduction_confirmations** / **lost_vat_rate_overrides** — the lost-input-VAT write-off overlay (6403 deductible / 6404 DNA split) and its per-document decisions.
- **vat_regularisations** — grid 61/62 regularisations of a company whose VAT komptine files, each with its basis; writers `vat_filing.add_regularisation` / `delete_regularisation` (audited, refused on a quarter not covered or filed), **never raw SQL**.
- **vat_filings** / **vat_filing_lines** — a quarter filed from komptine and its manifest. **Only writer `vat_filing.record_filing`** (audited; from the stored export of the file uploaded, never a re-render). ⚠️ A filed quarter never changes: late documents and corrections go to the next return (61/62).
- **vat_exports** — every VAT return file handed out, by SHA-256, with what it declares (`record-filing` takes the file's latest); only writer `vat_filing.export_return`.
- **tax_write_offs** — Register-linked ISoc write-off overlay for a lapsed AER (671 debit / 412 credit; 671 is DNA at 0 %).
- **biztax_filing_data** — PK `(year, section_key)`. Manual/recorded cadres (dividends, DRD, cotisation distincte, advance payments, withholding) and the recorded decisions `loss_deduction`, `opening_losses`, `enrolled_tax`, `va_majoration`, `sme_rate`, `small_company`, `linked_companies`, `liberalites`, `car_benefit`, `filed_provision`. ⛔ `small_company` (art. 1:24 CSA) is **not** `sme_rate` (art. 215 al. 3) and neither is art. 218 §2 — three distinct tests, never gate one on another. ⚠️ Each decision has a **dedicated writer** with a mandatory `basis`; the generic `save_biztax_filing_data` and `delete_biztax_filing_data` refuse them. Read `design/schema.md` + `design/biztax.md` before touching any of these.
- **playbook_steps** — PK `(year, step)`. The review (06) and the handover (09), the two playbook steps no table can prove: marked done by the agent, lapsed once the year's books change. Writers `doctor.mark_done` / `clear_done` (audited), **never raw SQL**.
- **tax_advice** — PK `year`. The tax advice the agent writes from `komptine tax facts`, shown on the « Conseil fiscal » page to superuser and user (not to `fiscaliste`). Writer `tax_advice.publish_advice` (audited), **never raw SQL**.
- **annual_filings** — Two sequential stages, BNB then BizTax; withdrawal in reverse order. For a partnership's year that owes no deposit, stage 1 is the partners' approval (`design/partnerships.md`). A year's state derives from `year_snapshots` + `annual_filings`.
- **year_snapshots** — Frozen annual accounts, historized (reopen supersedes, never deletes). `metadata_json.mixed_credit_notes` records the VAT rules in use at close. CURRENT = `superseded_at IS NULL`. `reopen_year` needs a reason (audited), reopens every later closed year too, and is refused while that year or a later one is BNB-filed.
- **integrity_waivers** — Accepted integrity-check discrepancies, excluded from `is_clean`/`diff_count`. Writers `year_close.create_integrity_waiver` / `delete_integrity_waiver` (audited, username + reason).
- **fixed_assets** — Asset register + depreciation; `deduction_category` (`none` = out of Cadre VI) and `deduction_attestation` (absent = the ordinary 275U column, never excluded) are non-financial metadata; a change that moves a locked year's provision is refused (`locked_years`). `vehicle_id` = the asset IS a registered car (art. 66 cap): set only via the audited `vehicles.set_asset_vehicle`. `full_first_year`: a whole first annuity, PP only.
- **`VI_carryforward`** (a `biztax_filing_data` section) — ⚠️ only the **first exercise's opening anchor**: the carryforward is **derived** lot by lot (`biztax.carryforward_stock`), and a later year's row is inert — retire it via `biztax.delete_biztax_filing_data` (audited, **never raw SQL**). ⛔ Expiry follows (regime, acquisition date), never the 275U column, and is reported, never silently subtracted: `design/biztax.md`.
- **fixed_asset_disposal_proceeds** — PK `asset_id`. The price one disposed asset fetched, excl. VAT, with a mandatory `basis` (a sold car's loss is limited on 1205, art. 66 §1). Writer `fixed_assets.set_disposal_proceeds` (audited), **never raw SQL**.
- **fixed_asset_deduction_verdicts** — PK `asset_id`. The art. 75, 3° CIR92 cession-of-use verdict behind Cadre VI (`verdict`, `kept_fraction`, mandatory `basis`): zero rows = retained in full; `a_verifier` computes as claimed but blocks the 275U. Writer `fixed_assets.set_deduction_verdict` (audited), **never raw SQL**.
- **positions** / **position_closures** — Lot/holding register; the **sole source of non-EUR value**.
- **accruals** — Forward/backward deferrals; source (Dec 31) + target (Jan 1) entries created/deleted together.
- **open_item_settlements** / **year_end_answers** / **receivable_write_downs** — what a closing date holds beyond the payments: the payment of an invoice booked unpaid (settled on 400 / 440, ⚠️ never an `allocations` row), the stock and provisions answers, the write-down decided per customer invoice. Writers `open_items.settle` / `unsettle`, `year_end.set_stock` / `set_provisions` / `set_write_down` (audited, each owns its entry, never deleted or rewritten by hand), **never raw SQL**. ⚠️ An entry is the answer minus the books: never changed while a later year holds an answer or is closed; a document booked unpaid is not voided or excluded until undone (`open_items.booked_unpaid_hold`). See `design/year-end.md`.
- **wage_redistributions** / **wage_redistribution_vat** / **wage_reconciliation_waivers** — Document-driven payroll ventilation, its authoritative input VAT, and the reconciliation waivers. ⚠️ Reconciles over the fiscal **EXERCISE**, not the calendar year; `no_payroll` is a user-answered question, **never** derived from the ledger. See `design/payroll-reconciliation.md`.
- **bank_transaction_implied_vat** — A tx without its invoice in komptine takes the VAT of a documented one (same entity + same signed amount), never in a return komptine prepares; guarded against offsets and sign mismatch. ⚠️ A closed year that reads a source holds its documents (`implied_vat.check_source_free`).
- **account_vat_deductibility_periods** — `accounts.set_vat_deductibility` records a dated input VAT rate for a purchase account (basis + username, audited). `vat.resolve_vat_deductibility` uses the recognition date. Company ineligibility wins. Before the first decision, `account_vat_deductibility` overrides the prefix cap.
- **account_income_deductibility** — Separate per-account income tax override, applied before prefix caps by `vat.resolve_income_deductibility`.
- **vehicles** / **vehicle_expense_mapping** — Vehicle register; CO2 overrides beat the flat DNA rates. ⛔ The art. 66 schedule is the loi du 25.11.2021 one, by ORDER date (`order_date`, else the acquisition date); a plug-in hybrid's fuel is capped at 50 %; the plug-in hybrid relief of the loi du 18.12.2025 is for individuals only. See `design/biztax.md`.
- **bnb_filing_data** — Manual/semi-auto BNB XBRL sections (`pnl_disclosure`, `13`/`14`, and `debt_maturity`, the **recorded** reassessment that gates the XBRL export — writer `bnb.save_debt_maturity`, **never raw SQL**; `no_deposit`, a partnership's recorded art. 3:9 CSA decision — writer `bnb.save_no_deposit`). Detail: `design/schema.md`, `design/bnb-xbrl.md`.
- **fiche_beneficiaries** / **fiches_filing_data** — 281.50 beneficiary identity + per-year filing data.
- **form_275f_beneficiaries** / **form_275f_data** — Tax-haven payment declaration scope + per-year filing data.
- **company_info** — Per-company settings (`bank_accounts`, `journal_source`, `intercompany_canonical`, `constitution_date`, …) in `design/schema.md`. `company.set_company` records dated changes in `vat_deductibility_history`. The first close after an upgrade preserves inferred exemption dates.
- **audit_log** — `username`, `action`, `entity_type`, `entity_id`, `changes` JSON.
- **sessions** — Server-side login sessions, revocable (`revoked_at`, never deleted). See `design/auth-and-sessions.md`.
- **login_links** — One-time login links (`komptine auth login-link`; `komptine serve` in local mode): token hash only, used once, revocable. See `design/auth-and-sessions.md`.
- **document_files**, **document_parse_attempts**, **entry_deletions**, **bank_transaction_notes**, **document_notes** — file metadata (MD5 = id = R2 key), LLM parse history, hard-delete snapshots, per-record notes.
- **document_read_failures** — billed `doc ingest --read` readings that gave no document (calls, usage, cost, error); read again only with `--retry-failed`. Writer `ingest.read` only.
- **ai_document_check_runs** / **ai_document_check_results** — AI random-review control (Sanity tab); writes only its own findings, never the ledger. See `design/ai-review.md`.

## Domain Concepts — Data Flow

Full rules in [`design/schema.md`](design/schema.md).

### Booked vs Documented
- **Booked** = a journal entry exists (derived from `journal_entries.bank_transaction_id`).
- **Documented** = a supporting document attached via `allocations`.
- **Offset** = explained by `bank_transaction_offsets` alone.
- **N/A** = booked account `doc_required = 0`, OR a `accounts.DOC_EXEMPT_PREFIXES` prefix (class **62** staff costs), OR `doc_not_required = 1`. N/A takes precedence over all other statuses, read-time only, routed through `DocExemptInfo.is_exempt()`.

### Document lifecycle
Import (documents CSV / PDF+Claude parse; `file_hash` of a file already stored + `vat_lines` mandatory) → duplicates marked
(same date, amount, polarity) → entity linking → R2 file storage → matching → journal posting (2-line gross;
VAT derived at read time). The entity recheck rescans document duplicates only on apply.

### Matching engine (`matching.py`)
One progressive pipeline backs `find_match_candidates()` and both auto-match previews:
(1) structured comm, (2) payment reference,
(3) document number, (4) entity + amount, (5) amount + date; 2–5 require **exactly one** candidate,
and a reference carried by more than one open document is non-identifying. Layered on top: the
invoice-reference contradiction rule, the VAT-period-bleed warning, the **filed-year guard**
(`check_document_year_not_filed`, enforced in `_create_allocation` — the choke point for ALL
allocation paths), the **closed-year document guard** (`check_document_year_not_closed`: reopen
first; unlinking refused too; the payment's entry is held, `journal.payment_document_hold`)
and the **closed-year attach** gate. Read `design/schema.md` +
`design/bank-and-matching.md` before changing any of it.

### VAT system
- VAT amounts live on `document_vat_lines`; entries are stored **2-line gross**; no 411/451 in the DB.
- **VAT expansion is read-time** (`expand_entry_vat()`), proportion-aware, over both `allocations` and `entry_document_links`.
- **Accrual basis**: directly-allocated doc VAT is recognized at `documents.document_date`, not payment date. Implied VAT uses `je.entry_date`; `entry_document_links` uses `edl.vat_date`.
- **Grid codes**: purchases 81=goods, 82=services, 83=capital goods; sales 01/02/03 at 6/12/21 %; 59=total input; 54=output; 71=54+55+56−59. Autoliquidation 86/87/88 (45 = co-contractor **sales only**). Exports 46/47. Non-VAT grids TAX/OTHER/WRITEOFF excluded from the return.
- **Foreign VAT**: only Belgian rates (6/12/21 %) reclaimable; foreign rates zeroed and folded into base.
- **Companies whose VAT komptine files** (`vat_filing`, from their start quarter): the return is on the **invoice basis** (`vat_filing.py`), every invoice once at its date, paid or not; everything above is the payment-linked engine of the other companies. `vat prepare` → `vat export-xml` → the human uploads it in Intervat → `vat record-filing --xml`: `design/vat-filing.md`.

⚠️ Four invariants to keep — the detail is in `design/schema.md` and `design/vat.md`:
1. **A ledger row is a posting, documents are an attribute** — never join `allocations` onto a row query; use `journal.line_documents`.
2. **Split entries are apportioned, never broadcast** — `journal.apportion_document_weights` / `split_entry_document_weights` is the single rule.
3. **Deductibility is resolved per line everywhere, including the VAT return** — via `vat.document_deductibility_rates`.
4. **`journal.vat_expansion_atoms` is the single deductible-VAT resolver**, including the per-entry view (`expand_entry_vat`) — never re-implement a private VAT carve-out in a report path.

### Entity & rule resolution
Bank line → entity by IBAN, else alias = counterparty name (no name: an alias in the communication).
Rules: entity > category > alias text (first wins); no entity, never booked. Mass-seedable from
verified booked history via `matching.seed_rules_from_history` (`komptine rules seed-from-history`).

## Python Modules

Long form — the rules, guards and lessons inside each — in [`design/modules.md`](design/modules.md).

| Module | Responsibility |
|---|---|
| `api.py` | FastAPI REST endpoints |
| `dashboard.py` | Web UI routes + template rendering |
| `matching.py` | Matching engine, auto-book, rules, booking, bulk-rebook |
| `documents.py` | Document CRUD, import, dedup, void; `create_internal_document` (self-issued file-less pièce) |
| `notes.py` | Document and bank-transaction notes: `add_note`, attributed, audited (exceptions: `design/schema.md`) |
| `docparse.py` | Claude API integration for PDF/image parsing, with exact VAT-rate validation (`PARSE_MODEL`, `validate_parsed`) |
| `ingest.py` | `komptine doc ingest`: a folder into komptine — plan, store once by MD5, merge named scan parts, read with the API within `--max-usd`; `komptine doc record`: the agent's own reading, checked like `POST /documents` |
| `ai_review.py` | AI random review of document↔entry bookings (Sanity tab); never mutates the ledger |
| `bank.py` | Bank import (aion/bnp/kbc CSV, pleo + ibanfirst CSV **and** XLSX, Belfius PDF in French or Dutch, CODA and the statement file via `statements.py`), transaction CRUD |
| `statements.py` | CODA (Febelfin v2, every Belgian bank) and komptine's statement file (JSON the agent writes from any bank's PDF). Nothing imports unless every statement foots and chains, within the file and with the statements held (`bank_statements`) |
| `ubl.py` | Deterministic UBL e-invoice parser + batch importer (**LLM-free**). Uses document-level VAT subtotals once, including e-FFF. Handles purchases (the Belgian reverse charge on grid 87), credit notes, the company's own sales by tax category. ⛔ A line whose tax category names no single grid (a sale's, a reverse-charged purchase's) goes to the review list, never guessed |
| `accountant_journal.py` | Deterministic, LLM-free parser for an accountant's purchase-journal PDFs. Writes `accountant_journal_bookings` **and nothing else** |
| `stripe_payouts.py` | Payment-processor settlements through `499 Compte d'attente` (a net payout can never carry its gross sales). ⛔ Buyer identity is never recorded |
| `pleo_pack.py` | Pleo pack importer (`komptine import pleo-pack`); skips + reports, never guesses |
| `journal.py` | Journal entry CRUD, validation, hard-delete with audit, batched period reads and VAT expansion (`vat_expansion_atoms`, `line_documents`) |
| `entities.py` | Entity master, aliases, VAT numbers, aggregation; `learn_iban`; `find_entity_by_llm` |
| `vat_claim_dossier.py` | Reviewed scenarios and MyMinFin evidence on `/dashboard/vat/reclamation`, scoped to the company and chargeability year |
| `vat.py` | VAT computation, reconciliation, submission tracking, deductibility resolvers, time-bar states and grid 59 reconciliation, write-off pool |
| `vat_filing.py` | The return of a company whose quarterly VAT komptine prepares: invoice basis, Intervat grids per the SPF notice, blockers. `compute_vat_return` branches to it for covered quarters only. See `design/vat-filing.md` |
| `intervat.py` | The Intervat XML files (`render_vat_return`), validated offline against the official SPF schemas vendored in `schemas/intervat/` (`SOURCES.md`). komptine never files: a human uploads them |
| `vat_listings.py` | The VAT listings from the same documents as the return: `client_listing` (Belgian VAT-registered customers above €250 a year), `intra_listing` (per EU customer: goods L, services S) |
| `reports.py` | Trial balance, P&L, balance sheet, ledger. `profit_and_loss` adds synthetic 670 only for companies. ⛔ **komptine shows only the balance sheet as filed**: every surface uses `filed_balance_sheet()`, raw `balance_sheet()` only feeds the BNB rubric aggregation and book audits |
| `accounts.py` | Chart of accounts, `is_contra_account` (wrong-side rule, register, audit), `is_appropriation_account` (69/79 stay out of the result), audited input VAT decisions via CLI or superuser `PUT /accounts/{code}/vat-deductibility` |
| `fixed_assets.py` | Asset register, depreciation schedules |
| `fx.py` | Rate writers preserve all history through the latest closed or BNB-filed year; identical direct writes pass, imports and seeds skip protected history |
| `positions.py` | Position register, partial closures, revaluation — **sole source of non-EUR value** |
| `implied_vat.py` | Implied VAT links: set/clear/get/eligible-sources |
| `audit.py` | Consistency checks (fixed fields bound once); modification audit trail |
| `year_close.py` | Year-close: historized snapshots, integrity check, two-stage filing (`is_bnb_filed` for publication), accruals, wage redistribution + reconciliation; closed-year corrections commit entries and generated audited waivers together |
| `locked_years.py` | ⛔ A closed or BNB-filed year reads as its snapshot after any write: `hold` judges a writer by the integrity check and undoes it (`design/core-principles.md`) |
| `storage.py` | Document files: a local folder (`KOMPTINE_FILES_DIR`, local mode) or R2/S3; `is_configured()` = can files be stored, `is_r2_configured()` = R2 only |
| `auth.py` | Session + API token auth, rate limiting, role-based access (superuser/user/fiscaliste/lecteur): dashboard matrix `is_dashboard_allowed`, API matrix `is_api_allowed`. ⛔ Any other users.json role is refused on every route, checked first in the middleware (`has_known_role`). Basic auth needs `KOMPTINE_BASIC_AUTH=1`; `KOMPTINE_AUTH=1` fails closed |
| `excel.py` | Excel export (openpyxl); every save goes through `_save_workbook` |
| `saft.py` | OECD SAF-T 2.00 XML export |
| `turso_http.py` | Turso HTTP for hosts without native `libsql`. A lost transaction invalidates batch writes |
| `console.py` | `compta <société> <commande komptine>` — one komptine command with ONE company's `.env` loaded (the repo's `<société>.env` or the local workspace's; both existing is refused) |
| `branding.py` | `KOMPTINE_DISPLAY_NAME` (« Komptine »): what pages, messages and generated files call the product; the cookies' names (`design/naming.md`) |
| `i18n.py` | The dashboard's languages: English in the templates and `dashboard.py`, one `locales/<code>.json` per other language (FR, NL), the top-right switch's cookie; an engine's message a page shows is `M_(…)`, printed unchanged by the CLI/API; `tests/test_i18n.py` keeps every catalogue complete (`design/i18n.md`) |
| `workspace.py` | Local mode: `komptine setup <slug>` creates `~/komptine/<slug>/` (SQLite DB, documents folder, users, logs, `.env`) and bootstraps the company; refuses a cloud-synced folder, a network share and a git checkout |
| `demo.py` | `komptine demo`: an invented company with one year of books, kept by running the playbook's own commands on statements and e-invoices it writes; its test is the playbook's end-to-end run. ⛔ Identifiers are computed at run time, never written out |
| `fiches.py` | 281.50 fee-fiches / 325.50 relevé (Belcotax) generator |
| `form275f.py` | Form 275F (tax-haven payments, due once their **total** reaches €100k) computation + official PDF |
| `form275u.py` | Relevé 275 U (déduction pour investissement) on the official codes 8310→8370 + per-asset annex. Refuses to **emit** over an undecided art. 75 verdict, an unrecorded `small_company` or an acquisition with no recorded category. Such acquisitions compute at the ordinary rate. Superuser+user only |
| `vehicles.py` | Vehicle register + art. 66 deductibility (fuel vs other costs, car depreciation via the asset link); API/dashboard writes commit with their audit row |
| `biztax.py` | ISoc/VenB computation (no XBRL export); `compute_fiscal_tax` is the engine behind the synthetic 670/450 |
| `write_downs.py` | Write-downs and losses by asset: shares (280/282/284; booked 510/519) → DNA 1217, a reversal → 1052 blocker; bonds (529) → taxed reserve 1020; receivable contras (409/419/28x9) → art. 48 blocker. A return filed before `RULE_SINCE` keeps its filed form |
| `open_items.py` | Invoices unpaid at a closing date: `book_unpaid` books them on 400 / 440 with their document; their payment is a settlement, and auto-book settles before any rule |
| `year_end.py` | The closing questions no payment answers — stock, provisions, doubtful customers: the state at the closing date, recorded with its basis and booked from it; taxed ones feed codes 1009 / 1020 |
| `biztax_fillsheet.py` | The return on the **official** 275.1.A / 275U codes, amounts as `1234,56`, to TYPE into BizTax. ⛔ komptine's Cadre line numbers (1301, 1701, 1801…) are NOT official codes. Reports what it cannot map (`blockers`), never guesses |
| `doctor.py` | `komptine doctor` / `GET /doctor` (`komptine-doctor/1`): each playbook step's status from komptine's own checks and the step to work on now; read-only, no rule of its own. See `design/doctor.md` |
| `tax_advice.py` | `tax_facts`: the figures behind the tax advice, from the return and the accounts — no tax rule of its own; `publish_advice` / `render_advice` for the « Conseil fiscal » page (Markdown, HTML inside it shown as text) |
| `biztax_pdf.py` | The ISoc computation's PDF for the administration |
| `bnb.py` | BNB XBRL/iXBRL export: PCMN→rubric aggregation, reclassifications, identification guard, annex text |
| `bnb_import.py` | Import of a filed CBSO XBRL by **inverting `bnb`'s emission tables** (never a second mapping): comparatives + identity (`import_prior_xbrl`, audited) and the opening draft (`opening_draft`) |
| `exercise.py` | The closing date (`financial_year_end`): exercise ↔ dates. ⛔ Never `date.year` or `f"{year}-12-31"` for an exercise (`design/financial-year.md`) |
| `company.py` | Settings in `company_info`. `is_sole_proprietor` selects books only (`pp`, owner equity 109). One validated, audited writer `set_company` (`komptine company set/show`), never raw SQL. The deposit's only source of name and numbers; numbers and model refused once anything is filed. `is_partnership`: an SNC/VOF or SComm/CommV, from the form's name (`legal_form_code`) |
| `bnb_identity.py` | The yearly BNB identity from the CLI: identification, directors, annex texts — audited writers that start from the inherited copy (`komptine bnb identity` / `directors` / `set-text`); never a write a BNB-filed year inherits |
| `intercompany.py` | Cross-company reconciliation; config single-sourced in the canonical company's DB (`company_info.intercompany_canonical`) |

## API Surface

Full surface with guards, mandatory bodies and role restrictions:
[`design/api-surface.md`](design/api-surface.md). Groups: Documents · Bank · Matching · Journal ·
Rules · Accounts · Reports · SAF-T · BNB annual accounts (XBRL) · Fiches 281.50 · Form 275U ·
Form 275F · VAT · VAT time-bar (art. 4 AR n°3) · Entities · Positions · FX · Fixed Assets · Files ·
Auth · Audit · Accruals · Tax advice · Biztax · Vehicles · Wage Redistribution · Year Close ·
Opening balances · Feedback · Intercompany · Doctor · System · Notes.

Cross-cutting API rules:
- Several destructive endpoints take a **mandatory reason** in a JSON body (400 on blank): removing an allocation or an entry's document link, toggling doc-N/A, un-voiding or excluding a document, deleting an integrity waiver — each is in `design/api-surface.md`.
- Date-windowed `.xlsx` exports accept **whole calendar years only** (`_validate_export_window`) — a partial window would silently drop the year-granular position layer.
- ⛔ Stored bytes are served through `utils.stored_file_headers` (`design/documents-and-files.md`).
- PII and internal working views are for superuser and user only (fiches, coverage page, Form 275F, workbook/SAF-T bundle): absent from the `fiscaliste` allowlists **and** 403'd in-route.
- Any route may answer **503** (`Retry-After: 5`) when every pooled database connection of its worker stayed in use (`design/db-transport.md`): nothing ran, retry.
- ⛔ **Every route outside `/dashboard` is filed in the API role matrix** (`auth._API_FISCALISTE_ROUTES` / `_API_USER_ROUTES` / `_API_SUPERUSER_ROUTES`) under the least role that may call it; unfiled, it answers 403 to `user`/`fiscaliste` and `tests/test_api_role_matrix.py` fails. What stays superuser-only in-route: `design/api-surface.md`.
- Each `GET /guide` `agent_workflows` step states its `role`.

## Important Implementation Facts
- Journal voiding = hard delete with snapshot into `entry_deletions`. Documents soft-voided via `is_void`; no cascading deletes. `void_document`/`dedup_void` require `username` and audit-log every void with its reason (action `void`).
- `Decimal` for money, stored as TEXT. A SQL money sum is `db.sql_money_sum` (exact cents), never `SUM(CAST(x AS REAL))` — but not for native non-EUR quantities (8 decimals); see `design/core-principles.md`.
- **Classes 69/79 are the appropriation, not the result**: out of the P&L rows/totals, the ISoc base and 9904/9905 (`PnlReport.appropriation_rows`). A computation rule changed after a deposit keeps its old form for BNB-filed exercises (`year_close.bnb_filed_calendar_years`) — see `design/core-principles.md`.
- Matching is idempotent. Manual match auto-computes `min(remaining_bank, remaining_doc)`. New allocations link to the existing entry without rebooking; the FA register is synced if the entry targets class 2.
- Bank import is atomic (parse fully before any DB write).
- VAT expansion + position values are read-time only — never posted. B/S non-EUR = `all_position_carrying()` (signed) and raises on an uncovered non-EUR balance (`coverage_check()`); I/S non-EUR = `position_pnl_breakdown()`. Paired positions void/close together.
- **The deposit's FA-note footing is a standing audit check** (`audit._check_fa_note_ties_to_balance_sheet`), not a deposit-time surprise. A disposal entry credits the asset at the B/S's **VAT-netted** cost, never the booked gross. See `design/bnb-xbrl.md`.
- **A failing global audit check names its years** (`AuditCheck.years`) — a defect in an open year is work to do, the same defect in a filed year is a correction on a deadline. Undated subjects are `"?"`, never silently absent. See `design/core-principles.md`.
- Remote DB round trips ~85 ms. Dashboard's `_conn(request)` wraps in `RenderCacheConnection` (db.py), memoising SELECTs and flushing on writes. Report functions recomputing the same year's P&L must thread a shared `_cache`/`_pnl_cache` dict. See `design/core-principles.md`.

## Connecting to the Database

Remote (libsql/Turso). Needs `TURSO_DATABASE_URL` + `TURSO_AUTH_TOKEN`. Credentials in one env file per company at repo root, `<company>.env` (template: `.env.example`; `*.env` is git-ignored).

**CRITICAL**: env files may use `export KEY=value` lines: load one with `set -a; source <company>.env; set +a`, and strip the leading `export ` when parsing them programmatically. **Switching companies mid-session**: `komptine.db._invalidate_cache()`, then the other env. Both recipes: `design/db-transport.md`.

**Read-only**: no read-only token exists (no `TURSO_READ_ONLY_TOKEN_*`): use the normal `TURSO_AUTH_TOKEN` and refrain from writing.

**Transport** (`KOMPTINE_DB_TRANSPORT`, see `design/db-transport.md`): `auto` uses the native `libsql` extension and falls back to `komptine.turso_http` **only on Windows**. A DML holds a transaction until `conn.commit()`, and **`close()` rolls back**: commit is mandatory, an ambiguous outcome is never retried, and a server request's uncommitted writes are lost, even on a 2xx.

**Local mode** (one computer, `design/db-transport.md`): `KOMPTINE_DB_PATH` names a SQLite file and `KOMPTINE_FILES_DIR` a documents folder, both created by `komptine setup <slug>`. Never both `KOMPTINE_DB_PATH` and `TURSO_DATABASE_URL` (or both stores): it raises.

**One company per invocation without sourcing anything**: `compta <société> <commande komptine>` loads `<société>.env` after purging every inherited company variable, and closes the connection at the end; `compta <société> --python script.py` runs a script.

## Build & Run

`pip install -e .` in the main checkout (never a worktree, below), then `CONTRIBUTING.md`'s « Before you push » (ruff, pytest, the privacy guard). `komptine db init` creates the schema.

## Testing guidance
- Tests isolate company credentials and block Python socket/DNS calls, including `httpx`; stub outgoing transports (see `CONTRIBUTING.md`).
- Prefer real SQLite tests (in-memory where practical). Extend `tests/` for every domain behavior change.
- Monetary assertions as Decimal/string-safe values (no floats).
- Test data is synthetic (« No real names » above): IBANs and enterprise numbers from `tests/synthetic.py`, a national register number computed at run time (never one with valid check digits written out, in any spelling; keys and base64 documents built at run time), reserved domains (`.example`, `.test`). The privacy guard refuses anything else.

## Coding style
- A message names the product by `display_name()`, a command by `komptine …` (`design/naming.md`).
- A page's text is English, marked `_()` in a template, `_t(request, …)` in `dashboard.py` and `M_(…)` in an engine (French kept as `fr=`), and translated in every `locales/*.json` in the same PR (`python -m komptine.i18n update <code>`; `design/i18n.md`).
- Prefer explicit function arguments/API parameters over implicit defaults or ambient state. Pass values through the call chain rather than reading globals or re-querying when the caller has the data.
- Explicit addressing: avoid `.get()` when the key must exist — use `d["key"]` so missing keys surface as errors. Never silently fall back (`or "anonymous"`, `or ""`) for values that must be present; assert or fail early.
- ⛔ Template JavaScript wraps data in `escHtml` before `innerHTML` (`design/core-principles.md`).
- Robust by default: if a required value is absent (authenticated user, entity reference, account code), raise — don't silently degrade.

## Working conventions
- Add migrations for schema changes; don't edit DB state manually in code paths. Keep SQL explicit and readable. A migration is recorded by its file name: never rename one.
- **Migrations run against every company's database: never hard-code a per-database autoincrement id (`entity_id`, `tx_id`, `position_id`, …) in a seed.** Reference a natural key (entity name, PCMN account `code`, VAT number) or `INSERT…SELECT` from existing rows; company-specific seed data doesn't belong in a shared migration. Enforced by `tests/test_migrations_no_hardcoded_ids.py` (a seed that names one company's rows would reach every company's database).
- Preserve backward compatibility for import workflows unless a migration path is provided.
- Close issues when demonstrably fixed/processed. When done, push a branch and open a pull request — never push to master and never merge your own PR (see `AGENTS.md`). Run `CONTRIBUTING.md`'s « Before you push » locally and say in the PR what ran.
- In a GitHub worktree: pull from master first, and run tests with `PYTHONPATH=src python -m pytest` from the worktree dir. **Never run `pip install -e .` from a worktree**: the shared `.venv`'s editable install must keep pointing at the main checkout — why, and how to check and restore it: `CONTRIBUTING.md`.

## Maintaining this file and the reference docs

**This file must stay under 40,000 characters** (`tests/test_claude_md_size.py`) — it is loaded into every session's context. It is an
index of *what exists* and the rules you must not break before you know where to look; anything
longer than a line or two belongs in a reference file.

When you add/remove a table, module, endpoint or template, update **both** the one-line entry here
**and** the matching reference file in the same commit:
- a table or a read-time data-flow rule → [`design/schema.md`](design/schema.md)
- a module → [`design/modules.md`](design/modules.md)
- an endpoint → [`design/api-surface.md`](design/api-surface.md) **and** the `GET /guide` dict in `api.py`

When you make a non-obvious architectural choice with trade-offs, add it to the appropriate file
under `design/` (create one + add it to the `DESIGN.md` index if none fits) in the same commit.

Stale docs mislead future sessions.
