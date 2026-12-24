# 10 — Quarterly VAT returns

**Goal:** every quarter, prepare the company's VAT return from the books, give the human the file
to upload to Intervat, and record the filing. komptine never files and never pays: the human does
both.

## When

- The return of a quarterly filer, and its payment, are due by the **25th of the month after the
  quarter**: 25 January, 25 April, 25 July, 25 October. The date does not move for a weekend, so
  file before it.
- The quarter's **intra-Community listing** has the same deadline, when grid 44, 46 or 48 is filled.
- The **annual client listing** is due by 31 March of the next year.
- Monthly filers are not supported.

## Is it komptine's job?

`uv run compta <slug> vat filing-mode` says whether komptine prepares the company's returns, and from
which quarter.

- komptine prepares **quarterly** returns only. A company set up with `komptine setup`, a VAT number and
  `--vat-regime quarterly` files with komptine from its first quarter (`--vat-start`, by default the
  current one). When an accountant keeps filing, set it up with `--no-vat-filing`. A monthly filer,
  a partly exempt company (pro-rata deduction), a franchise or an exempt company is set up with its
  regime, and komptine does not prepare its returns.
- For a company whose accountant filed until now, the intake ([`00-intake.md`](00-intake.md)) asks
  from which quarter komptine takes over. Then run `vat enable-filing --start <year>-Q<n> --basis
  "<what the human said>" --username agent`. It is refused:
  - for a recorded regime other than quarterly, and when the last return recorded is monthly;
  - on or before a return filed outside komptine: the start is the quarter after the last one filed
    (import the accountant's returns first, `vat import-submission`);
  - over a closed year, and to move the start past a quarter komptine filed or regularised.
- When the accountant takes the returns back, or the company turns monthly or partly exempt,
  record from which quarter the returns are filed outside komptine: `vat end-filing --from
  <year>-Q<n> --basis "<why>" --username agent`. The quarters before it stay komptine's, exactly as
  filed: file the ones still open with komptine. From that quarter on, komptine only checks the
  returns, which are imported again (`vat import-submission`); then record the new regime
  (`company set --vat-regime monthly --username agent`, for instance).
  - Before, run `vat prepare --period <that quarter>`: its late documents, corrections and
    carried credit notes are what the accountant's first return must declare. Hand them over.
  - It is refused on or before the last quarter komptine exported or recorded, while a
    regularisation sits on a quarter from it on, and over a closed year.
  - `vat enable-filing --start <the start> --basis "<why>" --username agent` withdraws the end
    while no return from it on is recorded outside komptine. komptine prepares one period of a
    company's returns: another start after an end is refused.
  - `vat disable-filing` only stops a mode under which komptine recorded nothing.
- When an accountant keeps filing, komptine only checks: `vat return` computes each quarter from the
  documents linked to booked payments and entries, and `vat reconcile` compares it with the filed
  returns (`vat import-submission`). Report any difference in the handover message, and stop
  here. An import is refused for a quarter komptine prepares: komptine records those itself.
- In that mode komptine stores the grid of every 0 % sale as 46 (see
  [`04-documents.md`](04-documents.md)), so a co-contracting sale (45) or an export (47) shows as
  46 where the filed return has 45 or 47. The real grids are in `decisions.md`, and the net VAT
  is the same: explain the difference with them rather than report it as an error.

## The routine, each quarter

1. **Complete the quarter's books.** Import every bank statement ([`03-bank.md`](03-bank.md)), read
   every invoice and credit note ([`04-documents.md`](04-documents.md)), then match and book
   ([`05-match-and-book.md`](05-match-and-book.md)).
   - Every invoice dated in the quarter counts, paid or not.
   - A purchase is deducted at the rate of the account it is booked to, when that account says
     what was bought (class 2 or 6). A deposit on 406, a settlement on 440 or 499, a purchase on
     credit booked by an OD on class 2 do not say it: the supplier's rule decides.
2. **Run `vat prepare --period <year>-Q<n>`** (`vat return` shows the same). It shows the grids,
   what blocks the return (`!`), what to know (`·`), and the deadline. Quarters are filed in
   order: a quarter waits for the one before. Past the 25th, `vat prepare` and `vat export-xml`
   say the return is overdue: tell the human in the message of step 7.
3. **Resolve every blocker:**
   - `no_rate`: a purchase whose booking does not say what was bought, and whose supplier has no
     rule that does. Add the rule (on the class 2 or 6 account), or book it there.
   - `zero_rate_sale_grid`: a 0 % sale must name its grid:
     - 44 for services to an EU business;
     - 46 for goods to the EU;
     - 47 for exports or other exempt sales;
     - 45 for co-contracting;
     - 00 for a special regime.
   - `zero_rate_grid_unconfirmed`: a 0 % sale stored on grid 46 before komptine prepared the returns,
     when every 0 % sale was stored on 46 (`decisions.md` may hold its real grid). Check the grid
     on the invoice and save the document's VAT lines again with it: on its page on the
     dashboard, or `PUT /documents/{id}/vat-lines`.
   - `pending_addressee`: confirm that the document is the company's.
   - `fx`: record the ECB rate of the document's date.
   - `implied_vat_sale`: issue the missing invoice.
   - `null_grid`, `negative_line`, `no_vat_lines`: correct the document. A negative line belongs on
     a credit note.
   - `earlier_quarter_open`: file the earlier quarter first.
   - `client_listing` (Q4): the year's client listing has a blocker (`vat client-listing --year
     <year>`). The last return of the year says whether that listing is nil: resolve it first.
4. **Read the warnings.** They change nothing by themselves:
   - `late_document`: a document dated in a filed quarter, declared now.
   - `late_sale`: a sale missing from a filed return. It is declared in this one, its base in
     its turnover grid and its VAT in 54, and late-payment interest may be due.
   - `correction`: a declared document changed since its filing. The tax difference goes to 61
     (for the State) or 62 (for the company).
   - `deduction_lapsed`: the VAT of a late purchase can no longer be deducted. A late credit note
     received is always declared: its VAT is given back (63).
   - `credit_notes_exceed_purchases`: credit notes received above the quarter's purchases on a
     grid. The grid is 0 and the rest is deducted from the next returns, credit note by credit
     note (`carried_credit_note_changed` when one of them was voided or reduced since).
   - `reverse_charge_rate`: komptine declares a reverse charge at 21 %. If the operation is taxed at
     6 % or 12 % (renovation work in co-contracting, for instance), stop and tell the human:
     komptine cannot prepare that return.
   - `client_listing_nihil` (Q4): komptine holds the year's sales from its first quarter only. Ask
     the human whether the year's client listing is nil, counting the sales before (step 5).
   - `intervat_check`: a figure Intervat will question. Look at the documents behind the grid,
     on the dashboard page or in `vat prepare --period <year>-Q<n> --json`.
   - `intra_listing_due`, `intra_listing_correction`: see step 6.

   For an error that no document explains, record a regularisation with its reason: `vat regularise
   --period <year>-Q<n> --grid 61|62 --amount … --basis "…" --username agent`, before the export. It
   changes what the human files: name it in the message of step 7, with its amount and reason, for
   their yes before they upload (`AGENTS.md`, rule 3). Once the quarter is exported, its
   regularisations are those of the file: one found later goes on the next quarter. Only if the
   human says the file is not uploaded, add `--not-uploaded` and export the quarter again.
5. **Export the return:** `vat export-xml --period <year>-Q<n> --output tva-<year>-q<n>.xml
   --username agent`, once the quarter is over (refused before). The file is checked against the
   official schema, and komptine keeps a record of what it declares: the filing is recorded from that
   file (step 8).
   - When the return ends in 72 (a credit for the company), ask the human whether to request the
     refund (`--refund yes`) or leave the credit on the provision account (`--refund no`). That
     choice is the human's, not yours.
   - In Q4, when komptine prepares the returns from after the year's first quarter (and the company
     was not constituted in komptine's first quarter, its constitution date recorded), ask the human
     whether the year's client listing is nil, counting the sales before komptine's first quarter
     (`--client-listing-nihil yes|no`). komptine answers by itself when it holds the whole year.
6. **Export the intra-Community listing** when grid 44, 46 or 48 is filled: `vat intra-listing
   --period <year>-Q<n> --output releve-<year>-q<n>.xml`.
   - Each customer needs a VAT number from another member state on the document. Its state is
     the number's own prefix, never the address: a number the documents gave without one blocks
     until you record its state, `entity set-vat-country <number> <state> --reason "<what shows
     it>" --username agent`.
   - A document added, changed, voided or re-dated in an already filed quarter needs a correction
     of that quarter's listing. The human makes that correction in Intervat. A supply already
     declared is never listed a second time, whatever its new date.
7. **Send the human one message.** Give the files, the amount to pay (grid 71) or the credit
   (grid 72), the deadline, each regularisation with its amount and reason, and the dashboard
   page `/dashboard/vat/filing`. That page shows every
   quarter's status, the grids and the downloads. Tell the human to:
   - upload the return, and the listing if there is one, in Intervat (MyMinfin), then submit;
   - pay grid 71 by the deadline, to the company's VAT current account at the SPF Finances, with
     the structured communication MyMinfin shows. Take the account number from MyMinfin, never
     from memory;
   - send you the date of the filing and its Intervat reference, and the file uploaded if it is
     not the one you exported (a download from the dashboard page).
8. **Record the filing:** `vat record-filing --period <year>-Q<n> --xml tva-<year>-q<n>.xml
   --filed-on <date> --reference <ref> --username agent`, with the file the human uploaded.
   - komptine records the filing as that file declared it, its refund choice included. A file komptine
     did not export, or one edited by hand, is refused.
   - The date is the one Intervat shows: a date before the file was exported, or after today, is
     refused.
   - The books may move between the export and the record: keep working. A document dated in the
     quarter that arrives in between is a late document of the next return, and a declared one
     corrected since is regularised there (61 / 62).
   - The quarter's regularisations and payroll VAT are not followed by the next return: when they
     changed since the export, the record is refused. Export the quarter again and give the human
     that file. If the earlier file is uploaded already, put them back as they were, record it,
     and make the change in the next quarter.
   - From then on the quarter never changes: what moves later goes to the next return.

## Once a year

Between 1 January and 31 March, run `vat client-listing --year <year> --output
listing-<year>.xml`. It lists the Belgian VAT-registered customers invoiced more than €250
excluding VAT in the year. The file is refused before the year is over. The human uploads it
to Intervat.

- When nobody is listed, there is no file: the Q4 return ticked « client listing nil ».
- The Q4 return's answer never changes. A warning says when a document since contradicts it:
  - the return said a listing follows, komptine said so itself, and nobody is listed any more:
    komptine writes the empty listing, upload it;
  - the return said « nil », and a late invoice adds a customer above €250: upload the
    listing all the same.
- When komptine prepares the returns from after the year's first quarter, the listing needs the
  year's earlier sales too. If komptine holds none of them, or if the human said a listing
  follows and komptine lists nobody, the listing is blocked (`client_listing_incomplete`):
  enter the earlier sales invoices (step 4; the returns filed for them do not change), or
  have the listing made outside komptine. A company constituted during the year records its
  constitution date (`komptine biztax set-constitution-date YYYY-MM-DD --basis "<the deed>"
  --username agent`): komptine then counts from it.

## After a filing

- A filed return is never filed again. Since 2025, an error found after the deadline is corrected
  in the next return, which komptine does by itself (late documents, 61/62).
- The deduction time limits and the lost-VAT write-offs are tracked (see `design/vat.md`).

## Not supported

What komptine flags by itself:

- Monthly filers and partly exempt companies (a pro-rata deduction): `vat enable-filing` refuses
  a recorded regime other than quarterly, and a company whose last return recorded is monthly.
  A company of komptine's that turns monthly records the end of komptine's filing first (`vat
  end-filing`).
- The monthly intra-Community listing, required once goods exceed €50,000 in a quarter: a blocker
  of the listing.
- A document added, changed, voided or re-dated in a quarter whose listing is filed: the
  warning `intra_listing_correction`.
  komptine does not prepare the corrected listing; the human corrects it in Intervat.
- Reverse charge at 6 % or 12 %: komptine cannot represent it (the lines are stored at 0 %) and
  declares 21 %. Every reverse-charged document carries the warning `reverse_charge_rate`.

What you check yourself, because komptine cannot see it:

- The rate of each reverse charge. At 6 % or 12 %, stop and tell the human.
- That the company files quarterly. For a monthly filer, stop and tell the human.
- That no deduction is limited by a pro-rata (a partly exempt company). If one is, stop and tell
  the human.
- Triangular operations (T) and imports with deferral (57): none is prepared. When the company
  has any, stop and tell the human.
