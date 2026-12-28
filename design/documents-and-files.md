# Documents and Files Design Decisions

Design decisions related to the document lifecycle, file storage, and the relationship between uploads and parsing.

## File upload is decoupled from parsing

**Context:** Document parsing via Claude API is expensive (token cost scales with page count) and slow (seconds per document). A single upload-and-parse call makes a bulk upload pay for parsing immediately, with no opportunity to review or filter.

**Decision:** File upload (`POST /files`) and parsing (`POST /files/{file_id}/parse-and-create`) are separate steps. Files land in `document_files` with a `skip_parse` flag and `page_count` (for PDFs). A review queue (`GET /files/unparsed`) lists files not yet parsed, sorted by size descending — large/junk files can be marked `skip_parse` before triggering any LLM calls.

**Why:** A 200-page annual report accidentally uploaded would burn thousands of tokens on a pointless parse. Decoupling lets a user or an agent upload a batch of files cheaply, review the queue to skip non-invoice files, and then parse one by one with full control over cost. The `page_count` column (computed at upload time via pypdf) gives immediate visibility into which files will be expensive to parse.

**Trade-off:** Document creation requires two steps instead of one, with an intermediate state (file uploaded, not yet parsed) that the UI must surface. The `POST /documents/parse` + `POST /documents` flow serves the upload-and-parse-immediately case.

**Rule:** Always count PDF pages at upload time. Never auto-parse uploaded files — parsing must be explicitly triggered.

**A `skip_parse` file is never to be read.** `documents.list_unparsed_files` leaves it out, so `komptine doctor` (step 04) does not count it as a file still to read, unless `include_skipped=True`: the two review queues pass it (`GET /files/unparsed`, the dashboard's unparsed page), where it is shown dimmed so that it can be unmarked. The API's reading refuses such a file (400), and so does `komptine doc record`: a second scan of an invoice must not become a second document.

## One set of checks for a document someone states

**Context:** a document reaches komptine stated by an agent through two paths, `komptine doc record` and `POST /documents`. A stated total of 242.00 with a single line of 121.00, a date written `2025-3-1` (komptine compares dates as text, so it would fall out of every VAT quarter and every year) or a date in a closed year must be refused on both.

**Decision:** one function, `documents.check_stated_document(conn, *, document_date, amount_incl_vat, vat_lines)`, used by both paths: the date is an ISO date of a real day (`YYYY-MM-DD`, so `2025-02-30` and a trailing newline are refused too), the stated total is the VAT lines' total within 0.02 (`STATED_TOTAL_TOLERANCE`), and the date's year is not closed (`year_close.check_year_closed_for_date`). It raises `ValidationError` or `YearClosedError`; the API answers both with a 400.

**And at the root:** `docparse._normalize_date` returns an ISO date (from ISO, or DD/MM/YYYY, DD.MM.YYYY, DD-MM-YYYY turned round) or nothing, never a string it could not read, and `validate_parsed` refuses the rest — for the API's reading too.

**Not done:** the machine readings (`parse_and_create_from_bytes`, the UBL batch) do not run the stated-document checks: they create the document at its lines' total and leave the closed year to the review.

## Files are identified by content hash, not filename

**Context:** The same receipt or invoice can be uploaded under different filenames — different naming conventions, different source workflows (manual upload, Pleo export, documents CSV import), or simply renamed files. Using filenames as identifiers causes lookups to fail when a file was uploaded through a different path than expected.

**Decision:** The `document_files.id` is the MD5 hash of the file content. This hash is the canonical identifier used everywhere: R2 object key, `documents.id`, `document_files.id`, file dedup (409 on re-upload), parse-and-create target, and cross-referencing between local files and R2. Filenames are stored for display only.

**Why:** Two files with different names but identical bytes are the same document. Two files with the same name but different bytes are different documents. Content hashing captures this correctly; filename matching does not: a file uploaded under one name is not found by a later phase that searches by another.

**Rule:** Never use filenames to look up or cross-reference files. Always compute or retrieve the content hash and use that. Filenames are metadata, not identifiers.

## A stored file is served as data, never as a page

**Context:** Stored files are written by third parties (a supplier's invoice, a bank's statement) and komptine serves them on its own origin: `GET /files/{id}` and `GET /documents/{id}/file`. An HTML, SVG or XML file served `inline` with its recorded content type would open as a komptine page, in the session of whoever clicked it, and could call every route that user may call. A cached file would stay readable after logout. A file name outside Latin-1 (« facture d’acompte.pdf ») cannot be written into the header as it is.

**Decision:** Every such route builds its headers with `utils.stored_file_headers(filename, content_type)`:

- **Only passive types open inline**: PDF and the raster images (`png`, `jpeg`, `gif`, `webp`). Every other type — HTML, SVG, XML, office files, an unknown type — is an `attachment` under `Content-Security-Policy: sandbox`, so the browser saves it, and even a browser that displayed it would run nothing of it.
- **The name goes out twice**: an ASCII fallback (`filename="…"`, any other character replaced by `_`) and the real name as RFC 5987 UTF-8 (`filename*=UTF-8''…`).
- **Nothing is cached**: `Cache-Control: no-store`, with `X-Content-Type-Options: nosniff` so the recorded type is the one applied.

**Why:** The recorded content type is what the upload stated or what the file's name suggests (`storage.upload_file`); komptine cannot vouch for what a third party put in the file. Serving it as an attachment is the one answer that is safe whatever the file holds. PDF and raster images stay inline because the browser's viewer runs nothing of theirs, and opening a pièce in a tab is how the books are checked.

**Rule:** A route that serves stored bytes uses `stored_file_headers`; it never writes its own `Content-Disposition`. A new inline type is added to `_INLINE_FILE_TYPES` only if a browser displays it without running any of its content — never SVG, never HTML. Generated exports (`.xlsx`, `.xml`, `.pdf` komptine builds itself) are not stored files: they keep `FileResponse(..., filename=…)`, an attachment under a name komptine chose.

## Not-invoice flag — excluding non-invoice documents

**Context:** Not all uploaded documents are invoices or credit notes. Delivery notes, account statements, order confirmations, and other reference documents flow through the same upload pipeline but should not participate in matching or VAT workflows. Voiding them (`is_void = 1`) would be semantically wrong — voiding implies the document was cancelled, not that it's a different type.

**Decision:** `documents.not_invoice_or_assimilated` (boolean, default 0) marks documents that should be excluded from matching, VAT computation, and reconciliation. The standard filter `WHERE is_void = 0 AND not_invoice_or_assimilated = 0` appears throughout the codebase (~25+ locations) in matching queries, VAT grid computation, entity linking, and audit reports.

**Why a separate flag instead of voiding:** Voided documents represent cancelled or erroneous entries — invoices that do not count any more. Not-invoice documents were *never* invoices. The distinction matters for audit: a voided document is an event that may need explanation; a not-invoice document is a classification. Querying `WHERE is_void = 1` should surface cancelled invoices, not delivery notes.

**User workflow:** Toggle via the document detail page checkbox ("Not an invoice — exclude from matching", which prompts for the reason), `PATCH /documents/{id}` with `{not_invoice_or_assimilated: true, not_invoice_reason: "…"}`, or `komptine doc set-not-invoice <id> --reason …`. When set, a gray banner replaces the matching UI on the detail page.

**Rule:** Always include `AND not_invoice_or_assimilated = 0` alongside `AND is_void = 0` in queries that feed matching, VAT, or reconciliation. Omitting it causes non-invoice documents to pollute match candidates and VAT grids.

## The not-invoice flag has one writer, and it is audited

**Context:** The flag above gates matching *and* every VAT computation: a flagged document without an audit entry would leave the VAT return with nothing to show who decided it.

**Decision: the flag has a writer.** `documents.set_not_invoice_or_assimilated(conn, doc_id, *, value, username, reason)` is the only supported way to change it — `PATCH /documents/{id}` routes through it (`not_invoice_reason` mandatory, 400 without one), as do the detail-page checkbox and `komptine doc set-not-invoice`. The write is audited with the reason, because a document that silently leaves the VAT return is otherwise indistinguishable from a booking mistake.

**The guard is keyed on consequence, not on the link.** Refusing to flag *any* document that carries an allocation would be too wide: an SPF Finances tax demand on TAX/OTHER grids at vat 0 — an avertissement-extrait de rôle — genuinely is not an invoice *and* genuinely is the pièce justificative for its payment. So excluding a document attached to a payment (an `allocations` row **or** an `entry_document_links` row — both, since both are ways a document funds a booking) is refused **unless the document is VAT-neutral** (`vat.document_is_vat_neutral`: every line vat 0 and only TAX/OTHER/WRITEOFF grids or none), the same gate the closed-year attach uses. A neutral document expands to nothing, so excluding it cannot move a figure. A document carrying real VAT-return grids is the harmful case: the payment would keep reading as *documented* while its VAT left the return and the coverage page stopped listing the real invoice as missing. Note a 0-VAT grid-82 line is **not** neutral — its base still feeds the return.

**Clearing the flag is always allowed**, whatever the links and whatever the grids: a wrong exclusion must be undoable. The global audit check *"Excluded documents still funding a payment"* surfaces the harmful combination as a warning and reports the neutral ones as fine, the pattern of the offset/implied-VAT guards.

**Rejected:** "no writer, use raw SQL" — the flag's blast radius (matching + every VAT grid) is exactly the profile that needs an audit trail, and a column mutated only by hand is a column nobody can reconstruct a return from.

## One convention for audited flag setters

**Context:** Five writers change consequential document or transaction state. Each needs the same answers: who, why, what a no-op does, which link tables it checks, and from which command or route it is reachable.

**Decision:** one shape, spelled out once in `audit.require_audit_identity(operation, *, username, reason)` and applied by all of them (`documents.void_document`, `unvoid_document`, `mark_duplicate`, `set_not_invoice_or_assimilated`, `bank.set_doc_not_required`):

- **`username` and `reason` are keyword-only, mandatory, and stripped.** Blank or missing raises `ValidationError` with one wording. `unvoid_document` takes a reason too: bringing a document back into matching and VAT moves the figures exactly as much as taking it out did.
- **Both link tables are checked** by any guard that removes a document from matching (`_payment_links`), never just `allocations`. `mark_duplicate` keeps the *strict* form of the guard (any link refuses, neutral or not): the problem there is structural, not fiscal — the surviving pièce must be the one carrying the link.
- **A no-op returns `False` without writing or auditing** (`set_not_invoice_or_assimilated`, `set_doc_not_required`, `mark_duplicate`). State *transitions* (`void`/`unvoid`) still raise on a document already in the target state — "void an already-void document" is a caller bug, not a no-op.
- **Every writer has a reachable surface**: API route + CLI command, so a decision never has to be made in raw SQL to be made at all.

**The one deliberate asymmetry — who commits.** The flag setters do not commit; the caller owns the transaction boundary and batches them with the rest of its work (the PATCH route writes other columns in the same transaction). `void_document`/`unvoid_document`/`dedup_void` *do* commit internally: their cascade spans documents, allocations and journal entries, and the bulk callers (`dedup_void` among them) void document-by-document inside a `try/except` and continue past failures — which is only correct if each successful void is already durable. The docstrings say "the caller commits" where that is the rule.

## Document addressee (beneficiary) — nullable as "not yet processed"

**Context:** A document records a cost or benefit, but *whose* cost or benefit is a separate question from who issued it (`supplier_or_customer` / `entity_id`). For an ordinary own-company cost the answer is the own company. But a company sometimes pays a cost on behalf of a related company (intercompany): the invoice is in the payer's name, yet the cost economically belongs to the other company. That attribution drives downstream booking (own → expense; related company → intercompany receivable) and VAT treatment, and getting it wrong is a real, recurring error.

**Decision:** `documents.addressee_entity_id` (nullable FK → `entities.id`) makes "for whose account is this?" an explicit, audited, per-document attribute, captured once and stored, rather than re-inferred at booking time. It is set via `PATCH /documents/{id}` (validated through the same `validate_entity_id` used for `entity_id`), surfaced on the document detail page, and tracked in the audit log like any other field.

**Why nullable (and not `NOT NULL` defaulting to the own company):** `NULL` means "no addressee assigned yet → not yet processed", and these documents are surfaced in a review queue (`list_documents_pending_addressee` / `GET /dashboard/documents/pending-addressee`). A `NOT NULL` default-to-own-company is rejected: a silent default would stamp *every* document with the own company, so a document that actually belongs to a related company would flow through booking with a wrong attribution and no signal that anyone ever looked at it — the exact failure mode this field exists to catch. Forcing an explicit decision (or an explicit "leave it on the queue") keeps the wrong-attribution risk visible. This mirrors the nullable `documents.entity_id` and the unmapped-document handling: absence of an attribution is a state to surface, not to paper over.

**Trade-off:** Every new document starts unattributed and must be triaged, so there is a standing queue to work down.

**Scope note:** Matching and booking do not read the addressee: the booking (own → expense, related company → intercompany receivable) is the human's or the agent's decision. The VAT return and the listings of a company whose VAT komptine files do read it (`vat_filing`, `vat_listings`).

## UBL 2.0 e-invoice ingestion — deterministic, LLM-free

**Context:** an accountant may export one **UBL 2.0** XML per purchase pièce (its purchase journal, e.g. 600) — easily a thousand files. They are structured data, not scans, so re-parsing them through the LLM (`docparse.py`) would be pure waste: a machine-readable invoice needs no vision model. Since 1 January 2026 Belgian companies also exchange their B2B invoices as Peppol BIS Billing 3 files (UBL 2.1): the suppliers' invoices and credit notes, and the company's own sales.

**Decision:** `ubl.py` parses each file with the stdlib XML parser and produces the same `parsed` dict shape `docparse` emits, then creates the document via `documents.create_document_from_parsed(use_llm_fallback=False)` — **zero Anthropic cost** for the whole batch. `komptine import ubl-batch --dry-run` prints the full plan (zero writes, zero LLM); `--apply` creates the documents.

**Document-level VAT breakdown**

For an `Invoice` or `CreditNote`, the parser reads only `cac:TaxTotal/cac:TaxSubtotal` directly under the document root. Some e-FFF exports repeat the tax amounts under `cac:InvoiceLine` or `cac:CreditNoteLine`. The document breakdown already includes those amounts and any discounts. Purchases, sales and the credit note sign check all use the same document subtotals. If only line-level details are present, the file goes to review.

**Which stored files it reads:** every stored file without a document whose media type is `application/xml` or `text/xml`, or whose name ends in `.xml`. `komptine doc ingest` stores an e-invoice as `application/xml`, but `komptine file upload`, the API and the dashboard store the type the client gives, and `mimetypes` guesses `text/xml` on Windows. An XML file that is not a UBL invoice goes to the review list like any other unusable pièce.

**Four document types, decided by the root and the seller:** a `CreditNote` root is a credit note, an `Invoice` root an invoice; a document whose seller is the company is its own sale, any other a purchase. So the batch reads the company's identity once (`ubl._own_company`: `company_info`'s VAT and enterprise numbers and name, the own entity's name, aliases and VAT numbers) and gives it to the reader (`parse_ubl_invoice(..., own_company=)`): the seller is the company when any identifier of the supplier party (Peppol `EndpointID`, `PartyIdentification`, the legal entity's or the tax scheme's `CompanyID`) carries one of its numbers, or the supplier's name is one of its names. A sale takes its **customer** as the other party (`supplier_or_customer`, `supplier_vat`, the entity, created as a customer) and is addressed to the company's own entity. B2B e-invoicing over Peppol being mandatory in Belgium since 1 January 2026, a company's folder of e-invoices holds its own sales: read as purchases, their output VAT would be deducted (82 and 59 instead of 03 and 54, twice the VAT per invoice on the return). An own e-invoice is therefore a sale or on the review list, never a purchase, in a dry run as with `--apply`.

**A sale's grid comes from its tax category, or the sale goes to the review list:** a sale's base goes to the grid of its operation (`design/vat-filing.md`), and nothing downstream corrects a wrong one: 44 and 46 also feed the intra-Community listing. So `ubl._sale_grid` gives a grid only where the line's tax category (`cac:TaxCategory/cbc:ID`, UNCL5305 in the subset EN 16931 allows) names it on its own, read as the SPF Finances note « Special VAT regimes and Tax Category Codes in Belgium » (25 February 2026) reads each code:

| Category | The note's reading | Grid |
|---|---|---|
| `S`, or none with VAT charged | Belgian VAT at 6, 12 or 21 % | 01, 02, 03 by the rate (stated, else the one rate that gives the VAT) |
| `Z` | the statutory 0 % rate | 00 |
| `AE` | reverse charge within Belgium | 45 when the customer has a Belgian VAT number |
| `G` | export outside the EU | 47 |
| `K` | intra-Community supplies **and services** | none: 46 for goods, 44 for a service, and the file does not say which |
| `E` | exemptions without deduction, special regimes, the margin scheme, amounts passed on | none: 00, 00 with 01–03, or no grid at all |
| `O` | not subject to VAT | none: 47 for an operation located abroad, no grid for an amount outside the turnover |

Anything else has no grid either: `AE` to a customer without a Belgian VAT number (44, 46 or 47), a rate that is not a Belgian one, a 0 % line with no category or with `S`, VAT on a category that charges none, the categories of other states (`L`, `M`, `B`), and an invoice issued under a VAT number of the company in another state (its VAT is that state's, whatever the rate). One such line sends the whole document to the review list, the first reason saying that it is the company's own sale and each next one what the line leaves open; the agent then reads it and records it with `komptine doc record` (playbook 04). Unlike a purchase, a sale has no default grid and nothing folded: the note above gives no way to guess. **Not told apart:** a sale under the one-stop shop at a rate Belgium also has (it carries the company's Belgian number): such sales are B2C and rarely e-invoiced.

**Credit notes:** a Peppol `CreditNote` (type 381) states what it credits as positive amounts, and komptine stores a credit note the same way, its lines on the grid of the operation credited: the VAT return then places a credit note received in 85 and 63, one issued in 49 (48 for 44 and 46) and 64 (`design/vat-filing.md`). So it is read like its invoice, with the type `credit_note_purchase_reversal` or `credit_note_sale_reversal`, and is never the duplicate of an invoice of the same date and amount (polarity is part of the duplicate rule). Three cases stay on the review list, where the type no longer says which way the money goes: an `Invoice` root with type code 381 (an accountant's export: such 381s can be net-positive with mixed ± lines), a `CreditNote` with a negative total or a negative subtotal, and a `CreditNote` of another type (261 self-billed, 396 factored…).

**A purchase billed without VAT under reverse charge:** the company then owes the VAT itself, and the return declares the base a second time in 86, 87 or 88 with the VAT due in 55 or 56 (`design/vat.md`, « Autoliquidation »). The line's grid is the only marker: left on its nature grid, the line declares none of it. So a purchase line of category `AE` or `K` is never defaulted (`ubl._reverse_charge_grid`). `AE` from a supplier with a Belgian VAT number is what the SPF note calls the « reverse-charge system within Belgium » (construction work, art. 20 of royal decree n° 1; the cases of art. 51 §2 of the VAT code): grid 87 at 0 %, flagged, its nature (81, 82 or 83) coming from the booking's account as for any reverse-charged line. Every other case has two possible grids, and one such line sends the whole document to the review list with both named: `AE` from a supplier without a Belgian VAT number (88 for a service from another member state, 87 for anything else), `K` (86 for goods acquired from another member state, 88 for a service: the note reads `K` as supplies and services), and VAT charged on either category. The agent then reads it and records it with `komptine doc record` (`docs/playbook/reading-rules.md`). A 0 % line of any other category (`E`, `Z`, `O`, `G`, or none) states no reverse charge and keeps the default grid, as before.

**Not read:** the rate of a reverse charge. The file states 0 %, the return declares the VAT due at 21 % and warns on each such document (`reverse_charge_rate`, `design/vat-filing.md`).

**Peppol's parties:** a Peppol BIS 3 invoice puts the seller's VAT number, with its state's prefix, on its tax scheme (`cac:PartyTaxScheme/cbc:CompanyID`), often next to a GLN as the party id and with only its registered name (`cac:PartyLegalEntity/cbc:RegistrationName`). So the tax scheme's number comes first (`_tax_scheme_vat`, for the seller as for the buyer: a scheme that is VAT or says none; a Belgian number must pass mod-97, another state's is taken as written and its state learnt), then the enterprise-number rule below; the registered name stands in for a missing trading name. The batch also reads the **buyer** (`cac:AccountingCustomerParty`): a purchase whose buyer carries one of the company's numbers or names is created addressed to the company's own entity, so it never waits on the pending-addressee queue; any other buyer leaves it there for a human. And the batch refuses to run while the company has neither a name nor a number recorded: it could not tell the company's own e-invoices from its suppliers', and its sales would go in as purchases.

**Why the strict review gating (never guess):** the files are not all real invoices. An accountant may hand-key **stub** pièces around non-invoices — an expense claim ("DCL — Marie Exemple"), an unknown vendor ("Onbekende leverancier / Fournisseur inconnu") — carrying a person's name in `cbc:ID` where a real invoice carries a number, and no supplier VAT. Rather than fabricate a document for these, the parser routes them to a **review list** (fiches posture: nothing silently discarded, nothing guessed). Review triggers: a credit note whose direction the file does not settle (above), missing IssueDate/total, amount ≤ 0, person-name `cbc:ID`, placeholder/empty other party (the supplier, or the customer of a sale), no document-level TaxSubtotal, Σ(base+vat) ≠ payable, or a line without a single grid: a sale's, or a reverse-charged purchase's (above).

**Why the mod-97 supplier-VAT guard:** (for an invoice whose tax scheme gives no VAT number) an export may tag **every** supplier id `schemeAgencyName="KBO"`, including foreign placeholders (a foreign rail operator's or a UK hotel's own registration number). Trusting the attribute would seed bogus Belgian VAT numbers. So the parser emits `supplier_vat` only when the id is a **checksum-valid Belgian enterprise number** (`is_belgian_enterprise_number`, mod-97) **and** the supplier's postal country is BE or absent (a UK number that coincidentally passes mod-97 is still rejected by country). Everything else resolves by name/alias — which is also why `use_llm_fallback=False` is safe: exact VAT match is free, alias match is free, and an unmatched supplier creates a new entity by name without a billable fuzzy-match.

**Foreign VAT + grid nature (purchases):** only Belgian 6/12/21 % rates are reclaimable (see `design/vat.md`); a non-Belgian rate is zeroed and folded into the base so the total still reconciles, and the doc is flagged. A document reading must give the exact rate. When a UBL subtotal omits the percentage, komptine accepts a domestic rate only if exactly one of 6/12/21 % gives the stated tax once base × rate is rounded to the cent (half up, as EN 16931 BR-CO-17 defines a subtotal's VAT: 47.10 at 21 % is 9.891, stated 9.89). A tax that is not that rounded product (5.50 on 100.00 is not 6 %), or two rates that both round to it (6 % and 12 % on a 0.10 base), folds the tax into the base, and the flag says the rate is not stated, not that the VAT is foreign. The purchase-grid nature (81 goods / 82 services / 83 capital) is **not carried in UBL**, so it is defaulted to 82 (services, the common case) and **flagged per document** (a reverse-charged line aside, above) — a defaulted split is an explicit, visible decision, never silent. Because VAT only counts for documents matched to a bank transaction, a created-but-unmatched UBL document never distorts a VAT return until it is deliberately matched.

## A structured communication never identifies a pièce on its own

**Context:** `documents.detect_duplicates` has three strategies: the entity, the supplier, and the structured communication. A Belgian OGM reads like an invoice number, and on a supplier invoice it usually is one. But on a tax, syndic, telecom or insurance document it is the *payer's permanent reference*: an OGM built from the enterprise number, a co-owner provision reference, a policy number, a customer number, reprinted unchanged on every statement that counterparty ever sends.

A strategy that took the shared OGM alone would do invisible harm, because the matching pool skips `duplicate_of`-marked copies. E.g. the SPF reprints one payer reference, built from the enterprise number, on every VAT account statement: the distinct statements of several years would be welded into one chain with one arbitrary survivor, every VAT payment would warn "bank TX amount ≠ document amount" against it, and the statements that *do* match those payments would be out of reach.

**Decision:** every strategy requires the same date and amount, the structured-communication one too. `_find_duplicate_original` (the creation-time check) takes the same three-part key. The structured-communication strategy serves one pièce parsed under two supplier spellings; the case it does not catch (same reference, dates a day apart) is exactly what the audited manual escape hatch `mark_duplicate` exists for.

**Clearing judges the pair, and runs first.** Staleness is judged on the *pair* (is the named original still a duplicate partner of this document?), not on "does this document belong to *any* duplicate group?": a copy whose recorded original stopped being a partner, but that has a partner of its own, must not keep pointing at the wrong survivor. The mark passes only touch rows where `duplicate_of IS NULL`, so clearing runs **before** marking, and the same pass re-points the flag at the group's real original. Chained flags (an "original" that is itself a duplicate, so the pool loses both) mostly disappear with it.

**An audited manual mark survives a re-scan.** `mark_duplicate` handles the copy no strategy can catch, so the clear pass would otherwise silently revert every curated mark. It skips any document whose current `duplicate_of` appears in its own audit trail, mirroring the posture that a deliberate void survives a re-import.

**A credit note is never a duplicate of the invoice it reverses, a sale is never a duplicate of a purchase, and two differently-numbered own sales are two documents.** Date + amount pin a pièce, but they do not pin its *sign* or its *side*: a reversal carries the same counterparty, the same date and the same amount as its invoice by construction, and a sale is never a copy of a purchase. Every strategy and the clear predicate therefore carry both a polarity term (`document_type LIKE 'credit_note%'`) and a side term (`document_type IN ('sale_invoice', 'credit_note_sale_reversal')`). For the company's own sales (`sale_invoice` and `credit_note_sale_reversal`), Belgian VAT law (art. 5 §1, 1° and art. 12 of Royal Decree n° 1 of 29 December 1992) requires every issued invoice or credit note to carry a unique sequential number: all creation paths, `detect_duplicates`, `dedup_void`, and `vat_filing` share one Python normalization rule (`documents.normalize_document_number` — NFKC + collapsed whitespace + `casefold`, treating blank or exact file-hash placeholders as unknown) so Unicode accents and whitespace never diverge between Python and SQLite. Two differently-numbered own sales (e.g. an invoice reversed by a credit note and re-issued under a new number on the same day for the same customer and amount) are never auto-marked as duplicates or grouped by `dedup_void`. An already-flagged duplicate (`duplicate_of IS NOT NULL`) never becomes another document's original, a payment-linked unnumbered original is preserved when its numbered twin arrives later, ambiguous live unnumbered sales block `vat_filing.prepare_return` (`ambiguous_unnumbered_sale_duplicate`) before filing, and `detect_duplicates` never clears or marks documents in locked periods (closed years, BNB/BizTax-filed years, or filed VAT periods). For purchases, the rule stays number-blind so a second scan with a misread number is still caught; `vat_filing.prepare_return` names both numbers in its `duplicate` warning when a flagged copy and its original carry different known numbers. Polarity, side, and the company's own sequential numbers are structural properties two copies of one document never disagree on — which is what makes them safe to add to a rule whose whole failure mode is over-matching.

**The scan never marks the pièce that carries the payment.** `mark_duplicate` refuses to mark a linked copy — "the surviving pièce must be the one carrying the link" — and the scan follows the same rule: every mark pass carries `NOT EXISTS` guards on `allocations` and `entry_document_links` (the `_payment_links` doctrine, in SQL). Without them the mark passes would read nothing but rowid order: an audited curation can make the allocated copy of an invoice canonical, and if that copy was imported *last*, the next scan would re-mark it toward its earlier-rowid twin and leave a mutual `duplicate_of` cycle.

The undo is `clear_duplicate_mark` (audited, mandatory reason, no-op returns `False`), surfaced as `komptine doc clear-duplicate` beside `doc mark-duplicate`. A cleared *unlinked* later copy is re-queued for the next scan by design — clearing it without re-pointing it at its real original is an incomplete curation, and the scan finishing the job is the feature.

**Every creation path applies the same rule.** `_find_duplicate_original` is the one predicate of the CSV import, `create_document_from_parsed` (`doc record`, `doc ingest --read`, parse-and-create, the pleo pack, the UBL batch) and `POST /documents`. On `POST /documents` a duplicate is created but marked, as on the other paths, and the response names it (`duplicate_of`); an outright 409 would make it the one path that refuses a copy. `dedup_void` groups by polarity too, and lists in `skipped` a copy dated in a closed or BNB-filed year instead of voiding it. It keeps its exact-supplier grouping: it voids, so it stays the narrowest. The composite hash is stored, and the CSV import warns on it, but it marks nothing.

**Rule:** never treat a payment reference as an identity key on its own. A reference is evidence about a *correspondence*; date + amount is what pins it to a pièce, and polarity is what stops a pièce being confused with its own reversal.

## A supplier with far more documents than payments

The audit warns, per supplier and calendar year, when at least five live purchase documents (invoices, purchase credit notes, receipts) are used by nothing — no allocation, no entry link — and they are at least three times the bank transactions with that supplier that year (`audit._check_unlinked_documents_outnumber_bank_txs`, key `docs_outnumber_bank_txs`, which `doctor` places at step 04). Such a year is rarely a matching backlog: it holds copies, statements or reminders read as invoices, another company's invoices, or invoices someone else paid.

Three choices keep it quiet on books that are right:

- **Only documents nothing uses count.** Several invoices settled by one transfer are each linked to it: counting every document would name a supplier whose invoices a single transfer paid.
- **A copy marked as a duplicate is left out**: `mark_duplicate` already says what it is.
- **A year no bank transaction falls in is not compared.** A document dated before the first statement has nothing to be set against (e.g. documents from the year before the books began).

Sales stay out: a customer who pays through a payment processor (`stripe_payouts`) leaves no bank transaction under its own name. An invoice someone else paid leaves the count once it is booked with an entry linked to it (step 05).
