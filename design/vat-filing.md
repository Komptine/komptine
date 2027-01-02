# VAT filing by komptine: the invoice-basis return

**Modules:** `src/komptine/vat_filing.py`, `src/komptine/intervat.py`,
`src/komptine/vat_listings.py`. **Playbook:** step 10.

## A per-company mode, and the others untouched

**Context:** the payment-linked engine of `vat.compute_vat_return` *checks* returns that an
accountant files for a company: an invoice counts once it is linked to a booked payment or an entry,
credit notes are subtracted inside the grids, and a credit shows as a negative 71. Those figures are
frozen in the closed years' snapshots and reconciled against the filed returns. A company whose
returns komptine prepares needs a return that can be filed as it stands.

**Decision:** a company opts in once with the first quarter komptine prepares
(`company_info.vat_filing = 'quarter'`, `vat_filing_start = 'YYYY-Qn'`), through the audited
writer `vat_filing.enable_vat_filing`. `komptine setup` enables it for a quarterly filer with a VAT
number (`--vat-regime quarterly`, required with `--vat-number`, stored as the company setting
`vat_regime`), from the current quarter (`--vat-start`), unless `--no-vat-filing`. Every `setup`
run applies the mode its VAT options ask for and prints the mode the database holds; every
argument is checked before anything is created. `enable_vat_filing` is refused:

- for a recorded `vat_regime` other than quarterly, and when the last return recorded is
  monthly — komptine prepares quarterly returns only;
- on or before a quarter filed outside komptine (a filed `vat_submissions` row that is not one of
  komptine's filings): that quarter would be computed again on the invoice basis, and every later
  return would wait for it forever;
- when a year whose quarters would change engine is closed — from the earlier of the current
  and the new start: no frozen quarter can change;
- moving the start later past a quarter komptine filed or regularised (the next return would
  reverse what was declared, and the filed quarter would fall back to the other engine), and
  moving it earlier once a return from the current start is recorded.

The same start again changes nothing. A mode under which nothing was recorded stops through
the audited `vat_filing.disable_vat_filing` (`vat disable-filing`, `DELETE /vat/filing-mode`, a
`setup` re-run with `--no-vat-filing`, and `company.set_company` removing the VAT number or
recording another regime). A filing, an export, a regularisation or a closed year in the
interval prevents its removal. A dated change to an exempt regime ends filing from the first quarter that starts on or
after the transition (`company._first_quarter_from`): a quarter that holds the date in its
middle still has days under the former regime, and komptine files it (exempt from
1 September, the third quarter's return keeps July and August). Earlier quarters stay on
the invoice basis even when no return has been exported yet. An earlier recorded end stays in place.

**The end:** once komptine filed a return, the way out is dated. The audited
`vat_filing.end_vat_filing` (`vat end-filing --from <year>-Q<n> --basis … --username …`,
`POST /vat/filing-mode/end`) records `company_info.vat_filing_end`, the first quarter filed
outside komptine again. `FilingMode.covers` is then `start <= quarter < end`: from the end on, the
returns are computed by the payment-linked engine, as for a company without the mode, and the
submission writers accept them again; the quarters komptine prepared stay komptine's, exactly as
filed. The refusals of `disable_vat_filing` and of `company set --vat-regime monthly` point to
it; once the end is recorded, `disable_vat_filing` has nothing more to stop and the regime is
recorded. `end_vat_filing` is refused:

- on or before the start (komptine would prepare no quarter: `disable_vat_filing` is the way);
- on or before the last quarter komptine exported or recorded: a file handed out may be in
  Intervat, so it is komptine's return to record;
- while a regularisation sits on a quarter from the end on: no return filed outside komptine
  reads it;
- when a year whose quarters change engine is closed;
- moving the end later over a return recorded outside komptine.

**A stored quarter that no longer reads.** The writers accepted a well-formed quarter outside
the VAT years (1900-Q4, 9999-Q2) until they checked its year, and `PUT /company-info` stored
these keys as given until it refused them. Such a value leaves `filing_mode` unreadable, and
every writer above reads the current mode first, so none of them could correct it: the error now
names the way out, the audited `vat_filing.repair_vat_filing` (`vat repair-filing --start
<year>-Q<n> [--end <year>-Q<n>] --basis … --username …`, no API route). It is refused while the
mode reads, and checks the replacement on its own: each quarter a VAT year, the end after the
start, the company quarterly; every quarter komptine exported, filed or regularised still its
own; no return filed outside komptine among the quarters it will prepare. What the stored value
meant cannot be read, and it may have replaced the one a closed year was computed with (2024 filed
from 2024-Q1, its start overwritten since; repaired to 2025-Q1, its unpaid May sale left 2024-Q2).
So once the repair is written, every closed or deposited exercise is read against its snapshot,
waived differences apart (`locked_years.refuse_unless_as_frozen`: `locked_years.hold` leaves out a
year it cannot compute before a write, as this one), and a repair that moves one is undone. A locked
year with no snapshot of its own (the earlier year of a long exercise deposited with its last)
shows nothing it was filed with: while it holds any books the repair is refused, and the way out is
the deposit withdrawn, the repair made, the year closed and the exercise filed again. A year whose
figures can be read before the repair (the stored quarter read as written, 1900-Q4 covering every
quarter from 1900 on) may keep a difference it already had: only what the repair moves refuses it.
An end before its start reads no more (both quarters stored as given), and points to the repair.
`--disable` removes a mode under which nothing was recorded (a monthly or exempt company whose
setting was stored as given), under the same judgment. A quarter that holds days of a locked
exercise but ends in one no snapshot holds (April and May of a company closing on 31 May, whose
quarter belongs to the next, open exercise) keeps its engine, as the other writers keep it: the
repair or removal that would change it is refused, and so is any while the stored value does not
read and that quarter holds documents or entries of the locked days (an unpaid May sale left
2024-Q2, 54 from 21.00 to 0, with 2024's snapshot clean). The setting, that check and the audit row,
which keeps the values replaced, are one write: any failure undoes all of it.

**Which year a quarter belongs to.** A snapshot names an exercise, a quarter a calendar year.
A year of a long first exercise counts as closed once the exercise is deposited, though only its
last year has a snapshot.
The closed-year refusals of the start, the end and their removal (`vat_filing._closed_year_among`)
read each quarter by the exercises its days fall in: for a company closing on 30 June, 2025-Q4
belongs to exercise 2026, so an end moved from 2026-Q1 to 2025-Q4 is refused once exercise 2026
is closed, and a start in 2025-Q3 is accepted once exercise 2025 (to 30 June 2025) is closed. A
quarter that straddles two exercises (a closing month that is not a quarter's last) is read by
both.

**Decision — one period per company.** The end can move, and `vat enable-filing --start <the
start>` withdraws it, as long as no return of a quarter it gives back to komptine is recorded
outside komptine. Another start once an end is recorded — komptine taking the returns again after
the accountant filed some — is refused: a second period would need its own chain of filings,
late documents, corrections and carried credit notes, kept apart from the first one's, which
komptine does not model. Before recording the end, `vat prepare --period <the end>` lists what
the filed quarters leave to the accountant's next return: late documents, corrections and
credit notes carried.

`compute_vat_return` and `vat_grid_detail` branch once at the top: a covered quarter goes to the
filing engine, everything else to the payment-linked one. A covered quarter's grids are the full
Intervat set, a superset of `ALL_GRIDS`.

**Rule:** no change to the payment-linked engine is ever needed for the filing mode, and a change
to one engine never reaches the other by accident.

## The invoice basis

Every invoice and credit note of the company dated in the quarter counts, paid or not, booked
or not, **once**, at its own date. The selection starts from `documents`, never from the
links, so a document allocated twice and linked to an entry still contributes each VAT line
once. That avoids the payment-linked engine's de-duplication key, which has no line id.

- Not counted: void documents, documents flagged not an invoice, detected duplicates
  (`duplicate_of`, a warning), documents addressed to another entity (a warning), and the
  payroll entity's documents. Payroll VAT comes from `wage_redistribution_vat` at the date of
  its entry, as in the other engine.
- Blockers: an addressee still unknown, a VAT line without a grid, a negative line on an
  invoice (it is a credit note), a negative line on a credit note without a strictly positive
  net credit (e.g. a fully negative credit note), a VAT line whose base and VAT have opposite
  signs (`mixed_sign_line`), a mixed credit note booked to an ambiguous same-side split entry
  (`ambiguous_split_booking`), and a missing or stale exchange rate. On a **genuinely mixed
  credit note** (positive net credit netting a charge against what it credits — e.g. returned
  refundable packaging deposits on `OTHER` under art. 28, 4° CTVA against goods still charged
  on the same credit note), the negative subtotal is placed with positive amounts in the
  non-credit direction — purchase grids 81–83 and 59 (or sale grids 01–03 and 54 on an issued
  credit note) — while the single document and its single bank payment stay intact. Its
  purchase component is governed independently by the art. 4 AR n° 3 deduction deadline
  (`deduction_lapsed`), while credit-side lines (`85`/`63`) remain declarable; on a gross
  split booking (charged leg on the opposite side from the credited leg), VAT expansion and
  deductibility attribute the charge VAT exclusively to the charge-side line(s).
  When reproducing a year closed before this treatment was introduced, the invoice
  calculation still excludes a blocked mixed credit note and the payment calculation
  retains the original blended deduction. New returns use the split treatment.
- For sales of the same kind to the same customer on the same day for the same
  amount and currency, two live copies with the same normalized number or a missing number block export.
  Correct the number and run `komptine doc detect-dupes` or mark the verified copy.
  If a correction leaves an automatic duplicate pointing to a different known number,
  it also blocks export until reviewed, and so does a numbered copy of an original with no
  number and no payment link (two unnumbered sales, one of them numbered since). A
  payment-linked unnumbered original keeps its numbered twin without a blocker: the scan
  preserves it on purpose (`design/documents-and-files.md`). One twin: the payment proves one
  sale, so copies of it that carry two numbers or more all block until someone decides. An audited manual mark still stands. A write after the scan can leave an automatic mark the duplicate rule no longer holds: the original redated, its amount, party or kind corrected, voided or marked itself (`documents.stale_duplicate_marks`, the scan's own pair rule). A paid unnumbered August sale moved to October left its numbered August copy out of Q3 (54 at 0.00, 210.00 once scanned again). An automatic mark whose original was marked as not an invoice since is undecided too: a quote and its invoice, unnumbered, one day, one customer, one amount, left the invoice out of Q3 once the quote was excluded (54 at 0.00, even after a new scan). The copy may be a second scan of the quote or the invoice it announced, so the scan keeps the mark and no longer makes an excluded document an original; the copy is decided by hand: excluded too, or its mark cleared (`komptine doc clear-duplicate`). Either kind of copy blocks the return (`stale_duplicate`) wherever leaving it out lowers the VAT due: a sale of the company, a purchase credit note (63, or 61/62 on a reverse charge), a reverse-charged purchase (55-57, which 59 may not deduct in full). A purchase invoice warns (a deduction not taken can still be taken). An audited mark stands, on an excluded original too.
  The preview keeps all live sales so earlier snapshots can be compared on the same
  basis. A new year close refuses unresolved sale duplicates even with `force_warnings`.
  Already filed returns continue to supply their recorded grids.
- A purchase whose deductible share is unknown is also a blocker. The share is that of its
  booking or, when the booking does not say what was bought, that of the account of its
  counterparty's rule. With neither, it blocks — never a full deduction by default.
  - The booking is read through the apportionment every report uses
    (`journal.expansion_document_shares`), each line at its own account's rate
    (`vat.resolve_vat_deductibility`, the per-line rule of `document_deductibility_rates`), weighted by the link's allocated amount.
  - Only the lines on a class 2 or 6 account count: the classes the nature grid 81 / 82 / 83 is
    read from. A deposit on 406, a settlement on 440 or 499 says how the invoice was paid, not
    at which rate its VAT is deductible; counted at rate 1, a 30 % deposit on a car invoice
    would deduct 54.5 % instead of 35 %. An OD 2410/440 has no expandable line at all (only an
    OD's class 6/7 lines are), so a purchase on credit takes its rule. The rule's account must
    say what was bought too.
- A 0 % sale line on grid 46 written before the mode was switched on blocks
  (`zero_rate_grid_unconfirmed`): outside the mode every write path stores every 0 % sale on 46, an
  export or an EU service included. "Before" is read from what the schema records: the switch's
  audit row (`enable` on `company_info/vat_filing`, the last one from off) carries the last
  `document_vat_lines.id` written before it, and a line is before when its id is not above that and
  its `created_at` is not after the switch (ids are reused, timestamps go only forward). The human
  confirms by saving the document's VAT lines again with the grid the invoice shows (its dashboard
  page, `PUT /documents/{id}/vat-lines`): the line written anew is after the switch. Nothing stored
  is rewritten. A company created by `komptine setup` has no such line.
- A reverse charge is declared at 21 % (its lines are stored at 0 %): every reverse-charged
  document carries a `reverse_charge_rate` warning naming that assumption.
- Implied VAT never counts: it is not an invoice. On a sale it blocks (output VAT would go
  undeclared); on a purchase it warns (no deduction without the invoice).
- An entry–document link's `vat_date` is ignored; a warning says so when it falls in another
  quarter. The books read the link at its `vat_date`, the 411 and a dated deduction rule
  (`accounts.set_vat_deductibility`) with it, so for a quarter komptine prepares the link route
  refuses (400) a `vat_date` other than the document's own date: a June invoice linked in July,
  with 6120 at 50 % from 1 July, put 10.50 on 411 while the return deducted 21.00 (#81). Links
  written before that rule keep their date, and the warning names them. A link can still come to differ from its invoice's date afterwards (the invoice redated or read again, a link written before komptine prepared the return): where the two dates give another deduction rate on an account the entry books, the return blocks (`link_vat_rate`) until the link is made again with the invoice's date. The check reads every purchase the return declares something of: its own quarter's, a late invoice of a filed quarter (linked 5 July at 50 %, redated 20 June at 100 %), a grid 61/62 correction of one declared before, read by its id wherever it is dated now (filed in the first quarter komptine prepares, then redated before it: the next return reverses its deduction while the books keep it on 411). A VAT-neutral document (only lines outside the return at 0 VAT, `vat.document_is_vat_neutral`) is left out, since no rate moves it; a reverse charge is not neutral and is checked. A filed quarter keeps its recorded figures.
- Foreign currency: the whole document at the ECB rate of its date (`exchange_rates`, art.
  26bis CTVA), never the paid fraction. A rate more than 7 days older than the document
  blocks.

## The grids, as the SPF explanatory notice places them

The notice for the periodic return (SPF Finances, detailed version of January 2014, still the
reference for the grids; paragraph numbers below):

| Document | Placement |
|---|---|
| Sale invoice | base in its grid (00, 01–03, 44–47), VAT in 54 |
| Credit note issued (n° 98, 108, 131, 141) | never deducted from those grids: base in 48 (on 44/46) or 49, VAT in 64 |
| Purchase (n° 149, 161, 162) | in 81 / 82 / 83 by nature (the line's grid, else the account: class 2 → 83, 60 → 81, else 82), **with the VAT that is not deductible added**; the deductible VAT in 59 |
| Reverse charge | also the base in 86 / 87 / 88 (without the non-deductible VAT), VAT due at 21 % in 55 (86/88) or 56 (87), its deductible share in 59 |
| Credit note received (n° 163, 171, 175, 233) | deducted from the purchase grids, never below zero, **and** its whole base declared in 85 (84 on 86/88); its VAT, as far as it was deducted, in 63. Grid 85 is the amount « T.V.A. non comprise » (AR n° 1, annex II; n° 175 a), so the base alone, while the purchase grids give back what the invoice had put there, non-deductible VAT included. The notice has no sentence on the non-deductible VAT of a credit note; the other reading, 85 mirroring the deduction from 81–83, is not followed |
| Credit note received on a reverse charge (n° 230) | it shows no VAT: the deduction is given back in 61 and the VAT paid recovered in 62 |
| Regularisation (n° 61, 62) | `vat_regularisations`, with its basis |

71 = 54 + 55 + 56 + 57 + 61 + 63 − (59 + 62 + 64); a negative balance is 72. A grid is never
negative.

- When the quarter's credit notes received exceed its purchases on a grid, the grid is 0 and
  the rest is reported (`unabsorbed`). The notice deducts it from the next returns: the
  filing records it and the next return deducts it. The rest is a `carried_out` contribution
  per credit note — the oldest absorbed first, those carried in before the quarter's own — so
  the grid's detail and the filed manifest add up to the grid by construction, and the next
  return deducts each carry as `carried` from its own credit note.
- 0 % sales name their grid (00 special regime, 44 services to EU businesses, 45 co-contractor, 46
  goods to the EU, 47 export or other exempt). The write paths keep that grid **for these companies
  only** (`keep_zero_rate_sale_grid`); for the others, 0 % sales are forced to 46.
- A credit note on a reverse charge goes to 61/62, not 63/64: the notice says so (n° 230).

## What was declared never moves

**Context:** since 2025 a return can no longer be corrected after its deadline; an error is
corrected « in the next return » (SPF, *La nouvelle chaîne TVA*, 30/01/2025). The books keep
moving after a filing: an invoice arrives late, a document is corrected or voided.

**Decision:** every return file komptine hands out — `vat export-xml`, `GET /vat/export.xml`, the
dashboard's downloads (which are that route) — is stored by `vat_filing.export_return` with what it
declares (`vat_exports`): the SHA-256 of its exact bytes, the grids, the manifest, the carry, the
refund and « nil » answers, who and when. The XML carries totals, not documents: a sale invoice
voided and entered again with the same figures gives the same bytes, which then stand for the other
document. So each export keeps its own manifest (no uniqueness on (quarter, hash)): the same bytes
and manifest as the file's last export add nothing, the same bytes for other documents are a new
export. `vat_filing.record_filing(conn, year, quarter, *, xml_sha256, filed_on, reference,
username)` finds the latest export of the file uploaded and records the filing from it
(`vat_filings` + `vat_filing_lines`), never from a re-render: a file komptine did not export is
refused ("a file edited by hand cannot be recorded"), and so is a quarter already filed or one whose
predecessor is not. Whatever moved in the documents between the export and the record is simply the
next return's: no document has to be held back, voided or restored, and the refund choice is the one
the file carries. `prepare_return(conn, year, quarter)` returns the filed grids for a filed quarter
and never recomputes them. For the quarter to file it adds to the quarter's own documents what the
filings before it left over:

| Situation | In the return to file |
|---|---|
| A purchase or credit note dated in a filed quarter, never declared | declared normally, with a `late_document` warning: a deduction is exercised once the invoice is held |
| A purchase invoice of that kind after the deduction time limit (art. 4 AR n° 3, `vat.deduction_deadline`) | left out, `deduction_lapsed` warning. Not a blocker: nothing could ever resolve it. A credit note received is never left out: its 63 is VAT given back, which no deduction deadline cancels |
| A sale dated in a filed quarter, never declared | declared whole: its base in its turnover grid and its VAT in 54 (notice n° 100, 136, 144, 210: a positive correction of the base goes where the operation would have gone; AR n° 1 art. 17 §4), with a `late_sale` warning (late-payment interest, art. 91 CTVA). Grid 61 is for a correction of the tax alone (n° 226–227): with the VAT there and the base nowhere, the turnover of the returns fell short of the sales |
| A document that places nothing (only TAX/OTHER/WRITEOFF lines, or zero amounts) | nothing: it is late only once it places something |
| A declared document whose figures changed, or that was voided | the difference of tax in 61 (for the State) or 62 (for the company), `PreparedReturn.corrections`; a base already declared is never declared again |
| Credit notes received that the previous filing's grids could not absorb | deducted from the same grids (`carried_in`), credit note by credit note, and so on until absorbed. One voided or reduced since its declaration takes its carry down with it (`carried_credit_note_changed`); one that grew adds nothing (its base delta is not declared again) |
| An earlier covered quarter not filed yet | blocker `earlier_quarter_open`; its documents stay in that quarter |

- The manifest has two kinds of line. `placed` is what each source put in each grid: the
  filed return is their sum, `carried_out` included. `natural` is what each document declared
  in its own right (a late sale's base and VAT, the delta of a correction). The next return
  compares a document with the sum of its `natural` lines, so a document corrected twice is
  corrected by the second difference only.
- Each contribution keeps the figures of the document line behind it (rate, base, VAT, grid): a
  filed quarter's grid detail shows what was declared, never the live line — `document_vat_lines.id`
  has no AUTOINCREMENT, and a line replaced through `PATCH /documents/{id}` reuses the id. Nothing
  in the engine keys a declared contribution on a line id: declared documents are compared per
  document and grid.
- A blocked document that was declared before is not corrected blindly: its blocker says why.
- `vat_submissions` gets the filed grids (non-zero grids and the balance grid, notes « filed
  from komptine »), so reconciliation and the snapshots read them like any filed return. For a
  period the mode covers, `record_filing` is its only writer: `import_submission`,
  `import_submissions_csv` and `update_submission` refuse it, filed or not
  (`refuse_submission_write`) — a covered quarter « filed » by an import could never be
  recorded by komptine, nor the returns after it prepared. The routes writing `vat_submissions`
  (`POST /vat/submission`, `POST /vat/submissions/import-csv`, `PATCH /vat/submission/…`) are
  superuser-only in-route.
- A regularisation (61 / 62) is refused on a quarter the mode does not cover: no return would
  read it.
- A quarter's regularisations and payroll VAT (`wage_redistribution_vat`) are read by its own
  return only: unlike a document, no later return compares them with what was declared. Once a
  quarter is exported, `add_regularisation` and `delete_regularisation` refuse it — one added
  would be declared by no return, one removed would stay declared, gone from the books — and
  say to put it on the next quarter. When the human says the file is not uploaded
  (`--not-uploaded`, `"not_uploaded": true`, audited), the change goes through and the quarter
  is exported again. `record_filing` refuses a file whose export's regularisations or payroll
  VAT are no longer the quarter's (`_refuse_sources_changed`): export the
  quarter again. Payroll VAT has no such writer guard (it is written by the wage
  redistribution): the record refuses it.
- The deadline (`due_date`) is the 25th of the month after the quarter for a quarterly filer,
  without a weekend shift.
- The filing date is checked: `record_filing` refuses a date after today (the CLI's date; the
  computer's when a caller leaves it out, as `POST /vat/filings` does) or before the file uploaded
  was first exported. Exporting the same bytes again after the upload does not move that first
  export.
- A quarter past its deadline and not filed is said where its return is worked on: `vat prepare`
  (on stderr with `--json`), `vat return` of a covered quarter and `vat export-xml` warn once its
  25th has passed, as the dashboard flags it `overdue`.
- Before the upload, the return warns about what Intervat questions (`intervat_check`): a VAT
  grid above 21 % of the bases it comes from (55 / 86 + 88, 56 / 87, 59 / 81 + 82 + 83,
  63 / 85, 64 / 49). When 44, 46 or 48 is filled, `intra_listing_due` reminds that the
  quarter's intra-Community listing has the same deadline.

**A closed year's quarters.** A quarter not filed is computed at every reading, and the snapshot
of a closed year holds its grids. So whatever the return reads beside the entries is written
inside `locked_years.hold` (`design/core-principles.md`): a document's date, type, duplicate mark
and counterparty, the counterparty's rule, a regularisation. The write is refused when a grid of a
closed or BNB-filed year would move, and the way out is the one of any closed year: a superuser
reopens it.

## The Intervat XML

**Decision:** `intervat.render_vat_return` writes the `VATConsignment` file of the official
schema `NewTVA-in_v0_9.xsd` and validates it before handing it out. The schemas are vendored
in `src/komptine/schemas/intervat/` with their source URLs and SHA-256 (`SOURCES.md`, pinned by a
test). `xmlschema` loads them in sandbox mode and the file is validated with `allow="none"`:
nothing is fetched, no schema location or entity in the file is followed.

- Rendering is deterministic (no timestamp, fixed prefixes: the default namespace is
  `InputCommon`, `vat` is `VATConsignment`; ElementTree reserves `ns0`, `ns1`…): the same
  books give the same bytes, so exporting again without a change adds no export.
- The data block holds the non-zero grids, then the balance grid, always (71, or 72 when in
  favour of the company, possibly `0.00`). Grid numbers are integers (`00` is `0`).
- A balance in 72 needs the human's choice: ask for the refund (`Restitution="YES"`) or leave
  it on the provision account. komptine never chooses; the choice is stored with the export.
- The last return of the year says whether the annual client listing is nil
  (`ClientListingNihil`), never by a guess. YES only when `vat_listings.client_listing` has
  nobody to list (no Belgian VAT-registered customer above €250) **and** no blocker: a number
  failing its check, several numbers, a co-contractor sale without one could hide a customer,
  so a listing blocker blocks the Q4 return (`client_listing`). When komptine's returns cover the
  year from a later quarter only (`vat_listings.sales_before_komptine`: from 1 January, or the
  constitution date when it is recorded and later, to the day before komptine's first quarter),
  komptine holds only part of the year's sales and cannot know: the human answers at export
  (`--client-listing-nihil yes|no`, a `client_listing_nihil` warning asks for it), and the
  answer is stored with the export, with who gave it (`client_listing_nihil_by` in its
  manifest: `komptine` or `human`, `vat_filing.nihil_answered_by`). An answer that contradicts
  komptine's listing is refused. The listing's own incompleteness never blocks the return
  (`ClientListing.content_blockers`). The first three returns say NO.
- The declarant comes from the company settings: its Belgian VAT number is required (mod-97
  check); name, address, e-mail and phone are added when valid for the schema.
- The file is for the accounting users (superuser and user): each download is recorded as an export
  (`vat_exports`), a filing step. The return as filed is in Intervat.

## The listings

**Decision:** `vat_listings` builds both listings from the same documents and placement as
the return (`vat_filing._documents`), so a listing and the returns cannot disagree. The
intra-Community listing of a quarter adds up to 44 + 46 − 48 of the documents its return
places: those dated in the quarter, less those another return declared already. `intervat.render_client_listing` and `render_intra_listing` write the
`ClientListingConsignment` (`NewLK-in_v0_9.xsd`) and `IntraConsignment`
(`NewICO-in_v0_9.xsd`) files, validated like the return. komptine does not record the filing
of a listing.

- **A file waits for the end of its period** (`vat_listings.period_over`): the
  intra-Community listing from the day after its quarter, the client listing from
  1 January. The renderers refuse earlier, so the CLI and the API do; the dashboard page
  hides the link. A file written earlier would miss the period's last documents.
- **The member state of a VAT number** is its own prefix, else the country recorded with
  the same number on a customer (`entity_vat_numbers.country_code`, filled from the prefix
  the number was entered with; every document import records the prefix it was given,
  `entities.learn_vat_number_country`, and never overwrites a recorded state; when no
  document gave one, `komptine entity set-vat-country <number> <state> --reason --username`
  records it, audited). Never the document's `supplier_country_code`: it is the
  customer's address, and every import path stores `supplier_vat` without its prefix
  (`VatNumber.canonical`), so the address would relabel a Belgian number as another
  state's in a valid file. A number of no recorded state counts as Belgian in the client
  listing when it passes the mod-97 check; it blocks the intra-Community listing.
- **Client listing** (`client_listing(conn, year)`, due by 31 March of the next year): every
  customer with a Belgian VAT number (mod-97 check) whose year adds up to more than €250
  excluding VAT. Its sales count in 00, 01–03 and 45, and its VAT is 54 − 64. A credit
  note in 49 is netted only when its line is on one of those grids: a credit note on an
  export or another exempt operation (47) is in 49 too, but its sale is not listed. The
  number is the one on the document (`supplier_vat`, the other party), else the entity's
  only Belgian number.
  - Blockers: a number that fails its check (of no recorded state: that fails the Belgian
    check), an entity with several Belgian numbers, a co-contractor sale (45) without one,
    and any blocked or unconfirmed sale document of the year.
  - A private customer is not listed. With nobody to list, no file is made: the Q4 return
    ticks « client listing nil ».
  - The filed Q4 return's answer (`vat_filings.client_listing_nihil`) never changes. Filed
    NO by komptine's own listing, and a later document leaves nobody to list: the file is the
    empty listing (`ClientsNbr="0"`, which the schema's `unsignedInt` admits), with a
    warning (`client_listing_nil_no`). Filed YES, and a late invoice adds a customer: the
    listing is made all the same, with a warning that the filed answer stands
    (`client_listing_nil_yes`).
  - komptine never hands out a listing it knows incomplete. When its
    returns cover the year from a later quarter only, the listing counts the year's sales
    that are in komptine, and blocks (`client_listing_incomplete`, which stops the file only):
    - when a listing is to be filed and komptine holds no sale of the days before its first
      quarter — the message names them, says to enter those sales (their returns stay as
      filed) or to make the listing outside komptine, and, when the company may have been
      constituted during them, to record its constitution date;
    - when the Q4 return said a listing follows and komptine lists nobody, unless komptine gave
      that NO itself. A NO the human gave over komptine's empty listing came from sales komptine
      does not hold, and the message says so; one whose export does not record who
      answered is treated the same way.
    Otherwise a warning (`listing_before_start`) says the listing counts the earlier sales
    that are in komptine. komptine takes one sale of those days as the sign that they were
    entered: it cannot tell whether all of them were.
- **Intra-Community listing** (`intra_listing(conn, year, quarter)`, due with the return):
  one line per customer and code. L is goods (46), S is services (44). A credit note
  (48) is netted under the code of its own line.
  - The customer's number must be another member state's, in its VIES format (Greece is
    EL; XI is Northern Ireland, for goods only). It comes from the document, else the
    entity's only EU number. No check digit is verified.
  - Blockers: a missing or malformed number, a number of no recorded member state, a
    Belgian customer, a service to XI, and credit notes above a customer's supplies of the
    quarter (they correct an earlier listing).
  - A customer whose supplies and credit notes of the quarter cancel out is listed at
    0.00, with a warning (`intra_zero_line`): the schema's amount is signed
    (`SignedAmount_Type`), and a return that fills 46 and 48 announces a listing.
  - Goods above €50,000 in the quarter or one of the four before also block: the
    listing is then monthly, which komptine does not prepare. A blocked sale of those
    quarters blocks too (`intra_monthly_test`) when its goods could take its quarter over
    or under the threshold: lines on 46, or what cannot be told (a line it cannot place,
    a currency without a rate). The quarters before the mode's start warn
    (`listing_before_start`): the test counts only what is in komptine.
  - `intra_listing_correction` says that the listing of a document's own quarter needs a
    correction in Intervat. The next return warns for a late document with 44, 46 or 48,
    and for a declared one whose 44/46/48 changed or that was voided: no VAT moves, so no
    61/62 shows it. A filed quarter's own listing, recomputed from the documents, is
    compared with what its filing placed in 44/46/48 (`vat_filing_lines`, `placed`) and
    warns for each document that differs.
  - A declared supply is followed by its id, whatever its date: it belongs to the listing of the
    return that placed its base (`vat_filing._intra_homes`). Re-dated into another quarter, it is
    not listed again there; the return to file warns when it is re-dated into its own quarter, and
    the filed listing that holds it warns for as long as it is recomputed. A supply re-dated into a
    quarter already filed is named by that filed listing only, not by the next returns.

## The dashboard page

`/dashboard/vat/filing` (« Déclarations TVA », template `vat_filing.html`) is the human's view.
`vat_filing.quarters_overview(conn, today)` lists every quarter from the start to today's, or
to the last one before the end of komptine's filing:

- **filed**, with its date and reference;
- **current**, while the quarter is not over;
- **to_file**, or **blocked** with its count of blockers. Only the first quarter not filed is
  prepared;
- **waiting**, for the quarters after it, whose returns would block anyway;
- **overdue**, a flag on a quarter whose 25th has passed while it is not filed.

Below the list, one quarter in full: the grids with their official names (`GRID_NAMES`), each
linked to its detail, then the blockers, the warnings and the carried credit notes. The page
offers the downloads once the quarter is over and nothing blocks (two files when 72 asks for
the refund choice), plus the intra-Community listing and, in Q4, the client listing. The
downloads are the API routes, behind the same session. The reconciliation page `/dashboard/vat`
links to it for these companies.

The page is superuser only (it is absent from `_NORMAL_USER_PREFIXES`): it names the customers. Its
downloads store the export like any other; it records no filing: the agent records it (`vat
record-filing --xml <the file uploaded>`) once the human gives the date and the reference.

## Known limits

- The listings' corrections (`CorrectingPeriod`, a replaced listing), triangular
  operations (T) and the monthly intra-Community listing are not prepared.
- A payroll VAT line (`wage_redistribution_vat`) added for a filed quarter is not carried
  into the next return: record a regularisation. Added between the export and the record, it
  stops the record until the quarter is exported again.
- Reverse charge is computed at 21 %: the lines are stored at 0 %, so a 6 % or 12 %
  reverse-charge purchase cannot be represented; each reverse-charged document warns.
- Imports with deferral (57) and the pro-rata deduction (the XML's `Deduction` block) are not
  modelled. Neither are monthly filers: `enable_vat_filing` refuses a recorded regime other
  than quarterly and a last return that is monthly, which is all komptine can see.
- A carried credit note whose grid changes (its nature reassigned) is followed on its old grid
  only: the carry is cancelled there, not moved.
- One period of komptine's returns per company (`start` to `end`). After the end, what moves in a
  quarter komptine filed is the accountant's next return's: komptine's check of that return (the
  payment-linked computation) does not follow it. The 0 % sale lines keep the grid they name
  after the end too (`filing_mode` is not None).
- The client listing follows documents by their date: a sale declared in December and
  re-dated to January leaves the year's listing.
- Each contribution is rounded per document line, so the grid detail and the return agree by
  construction. A total can differ by a cent from rounding the document as a whole.
