# komptine doctor: the agent's compass

**Module:** `src/komptine/doctor.py`.
**Playbook:** `docs/playbook/README.md`.

## What it is for

An agent that keeps a company's books works over several sessions, and a new session knows
nothing of the last one. `komptine doctor [--year Y] [--json]` (and `GET /doctor`) answers three
questions from the database alone: what is done, what is missing, which step to work on now. The
JSON (`komptine-doctor/1`) is for machines; the text is for the agent and the human.

## Decisions

- **No rule of its own.** Every status comes from a check komptine already runs. That covers the
  audit, the bank page's document coverage, the BNB identity, the BizTax fill sheet, the VAT
  returns, the tax advice, and a few direct facts about the data (an opening entry, the months
  with movements or statements, files not yet read). Doctor and the page an accountant opens cannot
  disagree. The fill sheet is computed as everywhere else:
  the callers (CLI, API) open the linked company's database
  (`biztax_fillsheet.linked_company_connection`) and pass it to `diagnose(…, linked_conn=…)`, so
  a company recorded as linked (code 1871) gets no false « no intercompany connection » blocker.
- **todo, check, info.**
  - A `todo` is a fact the step must change: movements not booked, a booked movement without
    its document, a VAT return not filed, an audit error.
  - A `check` is something to examine: an audit warning, a month without a movement. The agent
    fixes it or explains it in `decisions.md`, so a `check` never holds `next` back. If it did,
    one explained audit warning would freeze the compass for the rest of the year.
  - An audit **error** is a misstatement (an unbalanced entry, a transfer to an account whose
    statements are missing, a booked charge counted twice): it is a `todo`, and holds `next`
    until it is fixed. The audit's `unbooked_bank_txs` and
    `docs_missing_vat` are facts whatever their severity.
- **Audit findings by key.** `run_audit` stamps each `AuditCheck` with its key, the name
  `skip_checks` uses. Doctor places each failure with `_AUDIT_STEP`: an annual check
  defaults to step 05, a global one to step 07. A global failure that names only other years is
  left out (`AuditCheck.years`). A test pins every mapped key to an existing check, so renaming a
  check cannot silently drop it.
- **Last year (step 02).** The books continue from the previous year only when komptine really
  keeps it (`_kept`): closed (a current snapshot) or BNB-filed in komptine — then step 02 is done —
  or open but kept from an opening of its own (an OUV entry in its exercise, the company's
  constitution in it, or itself continuing a year komptine keeps). The books of the constitution's
  year start with the company, however long the first booking takes. The one exception is the
  next year opening on an OUV entry of its own: the
  constitution's year was then kept elsewhere, and its entries in komptine are lines of the next
  year's first statement (below). An open kept year comes first: step 02 is a `todo` (« finish
  it first ») until its handover is marked, then a `check` (its closing balances, this year's
  opening, change until the human closes it) — never a request to load an opening entry over
  balances the ledger already carries. Any other entry dated before
  1 January — the first statement of a year often starts in December, and auto-booking books
  those lines — does not make last year kept: the opening checks apply, and those entries are a
  `todo` of their own, as they count twice once the opening is loaded.
- **Bank months (step 03).** A month counts once a movement of it is imported, or a statement
  that covers it (`bank_statements`), with movements or without: a statement lists every
  movement after its opening balance up to its closing date, so a month it covers had no
  movement it does not list. Its opening date is the previous statement's closing date (CODA)
  and belongs to that statement.
- **Two judgment steps.** The review (06) and the handover (09) are judgments no table proves.
  The agent marks them done with a note (`komptine doctor done 06|09`), in a small table of their
  own, `playbook_steps`. It is audited, needs a username, and can be withdrawn
  (`doctor undo`, a username too). No other step can be marked: their status is derived from
  the data. A mark is refused before the year's exercise is over, and for a year whose exercise
  holds no journal entry (`tax_advice.exercise_with_books`).
- **A mark covers what its step covers.** `mark_done` stores `books_fingerprint`,
  a SHA-256 read from the tables themselves (`doctor._COVERS`). The review (06) covers the
  exercise's books — entries and lines, documents and their VAT lines, the allocations of its bank
  movements and the document links of its entries, the bank movements with their offsets and
  implied VAT, and what reports derive at read time (the asset register up to its end, a sole
  proprietor's whole annuities included, the position register, payroll VAT). The handover (09) covers those and what the year's tax reads
  beside the books — its return (`compute_tax_return`) and its tax advice (`tax_facts`): the year's
  `biztax_filing_data` rows, the deductibility overrides, the vehicles and their expense
  accounts, the art. 75 verdicts and the disposal prices of the assets, the lost-VAT write-off
  of an expiry year whose 31 December is in the exercise with its pool's decisions, the
  corporate-tax write-off booked in it, and the company settings the tax reads (the
  constitution, the company-wide reduced-rate flag). It also covers what the handover says becomes of the annual accounts
  (`_handover_queries`): the company's form when it is a partnership's, and each year's « no
  deposit » decision by its ground — recording, changing or withdrawing it turns « deposit »
  into « the partners approve, attach to the return », or back. These two were added after
  marks existed, so they enter the digest only when they hold a row
  (`_COVERED_WHEN_PRESENT`): the mark of a company that deposits still stands.
  Every value goes through SQLite's `quote()`, so the digest is the same on
  every transport. One cheap query per table.
  - **Only what the year's figures depend on.** A column no figure depends on (notes, file names,
    parse metadata, bases, authors, creation times) is left out. So is what a later year writes:
    a position's remaining quantity, the disposal of an asset or a vehicle after the exercise
    (selling an old asset must not reopen every earlier
    year's handover), a vehicle acquired after it, another year's decisions and write-offs. Next
    year's work leaves this year's marks alone.
  - **Stale.** At read time a digest that does not match makes the step `manual` again (« the
    books changed since it was marked done on <date> » for the review, « the books or the
    year's tax data changed … » for the handover); so does a row without one. Reading the
    tables, not the audit log, catches every change — an audited writer, an import, a
    migration, raw SQL — so a « done » handover never stands on a tax figure komptine has
    since changed.
  - **The year-end decisions leave the review alone.** The tax decisions step 07
    records right after the review (the reduced rate, the vehicles, the art. 75 verdicts, the
    write-offs, the constitution) are in the handover's digest, not the review's: recording
    them must not send doctor back to step 06. A year-end entry
    is a booking and reopens the review. A review whose row holds the handover's digest
    stays done while that digest holds.
- **Step 07 asks what no payment shows** (`design/year-end.md`): the invoices unpaid at the
  closing date and not booked, the stock (once the books show purchases of goods or a stock),
  the provisions (every year), the customer invoices long overdue. Each is a `todo` with its
  command, of an open year only. The answers are in the handover's digest; their tables joined
  it after marks were given, so each is in `_COVERED_WHEN_PRESENT` and counts only once it
  holds a row: books that never used it keep their mark.
- **The meeting's date is not step 07's.** The general meeting approves the
  accounts after the handover, so the annual accounts' missing approval date is an `info` (the
  iXBRL serves the meeting, the deposit's XBRL waits for the date), never a `todo`: holding
  step 07 on it would invite recording a date still to come, which `bnb_identity` refuses.
- **A year that owes no deposit is not asked for one.** With a partnership's recorded « no
  deposit » decision (art. 3:9 CSA, `bnb.load_no_deposit`), step 07 does not call
  `bnb_identification_status` and step 02 does not ask for comparatives: what is left is the
  partners' approval, an `info` like the meeting's date. Without the decision a partnership
  is told both ways, to record it or to complete the deposit's items
  (`design/partnerships.md`).
- **The year-end steps wait.** Steps 06–09 are `not_yet` until the year is over (06 and 09 until
  its exercise is over; a stub year's tax advice is that of its exercise's end year, 08 is not
  applicable). Before then the year's global audit findings still show under 07, without a
  status — unless one is an error: 07 is then a `todo` at once.
- **VAT (step 10).** A company whose returns komptine prepares from a given quarter has the
  quarters before it filed by its accountant: those of the year are examined as such — not
  imported yet, or imported and compared with the books (`vat.reconciliation_summary`, what
  `komptine vat reconcile` shows).
- **next.** It is the first `todo` or `manual` step, in the playbook's order. The one exception
  is a VAT return that is overdue or due within 14 days: it comes first, because a deadline beats
  the order — once there are books to prepare it from: steps 01 and 03 no longer to do, or a bank
  statement of that quarter imported (a movement dated in it, or a statement without movements
  whose dates reach into it). Without books, an overdue quarter of a new workspace is empty,
  and the company and its bank come first.
- **The default year** is first the earliest year whose year end is pending
  (`_earliest_pending`): komptine keeps its books (as for step 02), it ends a fiscal exercise that
  is over, it is not closed, and its handover is not marked (or the books changed since). Its
  year end comes before the next year's work: picking the year with the most movements alone
  would move the compass on to the new year while the earlier one waits. A
  diagnosis of a later year names the pending one too (`earlier_pending`; the text starts its
  summary with it). Otherwise the default is the open year (no current snapshot) with the most
  bank movements. The first statement of the next year is imported too, so the latest year with
  data is not the one being kept. Without any movement, the open year with the most documents.
  With neither, the current year for a company constituted in it, else the previous one. In
  local mode the dashboard opens on that busiest open year (`busiest_open_year`, `dashboard._kept_year`) when
  neither the URL nor its year cookie names one, and so do its pages that need one year when
  « all years » is selected — never on the pending year: a company whose books komptine keeps
  without the playbook never marks a handover, and would open on an old year never closed
  in komptine (it also costs two queries a page, not one walk over the years). The latest year
  with data would make a fresh workspace look empty. A Turso company does open on the latest
  year with data: it closes its years outside komptine, so its busiest open year can lie
  years back.

## The skills: entry points into the playbook

- **Shared discovery.** `AGENTS.md` indexes the workflows under `.claude/skills/` for every
  agent, including Codex, to read directly: one set of source paths and companion scripts
  rather than provider-specific skill trees that could drift. Reading a workflow does not
  authorize its publishing or merge steps.
- **The playbook stays the one source.** It serves every agent (`AGENTS.md`) and the humans who
  read it. Claude Code's `komptine-*` skills copy none of its content: each one gives its
  trigger, the rules that never bend, and links into the playbook.
- **Split by what the human asks, not by step.** `komptine-books` walks the whole year with `doctor`.
  Five others cover what a human asks for alone, or what comes back every quarter:
  `komptine-onboard` (00–02), `komptine-documents` (04), `komptine-year-end` (07, 09),
  `komptine-tax-advice` (08), `komptine-vat-quarter` (10). A skill per step would have overlapping
  triggers and eleven copies to keep in step.
- **Citations are pinned.** `tests/test_agent_skills.py` resolves every file, command and route
  that a skill or a playbook page names: the CLI tree, the API and dashboard routes (path
  templates included). A renamed command fails the test.

## Known limits

- The banks' own balances are not stored. Doctor prints each bank account's balance in komptine at
  31 December for the agent to compare with the statement; it cannot compare them itself.
- Sales-invoice numbering gaps and the review's judgments are not checked.
- `doctor` runs the whole audit: on the remote Turso transport it takes as long as `komptine audit`.
  A marked step adds one read for its digest: 13 queries for the review (the books), 25 for the
  handover (the books and the year's tax data).
- The digest covers the year's own tax inputs. A change to an earlier year that moves this
  year's tax (its losses carried forward, its investment-deduction lots) shows as that earlier
  year's mark going stale, and doctor then works on that year first.
- A year komptine keeps but that was filed outside it (by the previous accountant) stays pending
  until the human closes it in komptine or the agent marks its handover with a note saying so.
