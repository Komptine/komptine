---
name: komptine-vat-quarter
description: "Prepare a Belgian company's quarterly VAT return with komptine: complete the quarter's books, compute the return from the invoices, clear what blocks it, export the Intervat XML and the intra-Community listing for the human to upload by the 25th, then record the filing; for a company whose accountant files, check the accountant's returns instead; once a year, the client listing. Use at the end of a quarter, or when someone asks for the VAT return or a VAT listing (déclaration TVA, btw-aangifte, listing clients, relevé intracommunautaire, Intervat)."
---

# komptine-vat-quarter — the quarter's VAT, ready for the human to upload

The method lives in `docs/playbook/10-vat-quarterly.md`; this skill only tells you when to run it
and what never changes.

Every file you write — the return, the listings — goes in the company's workspace, `<workspace>`
below: `~/komptine/<slug>/`, the folder `komptine setup` created. Never in the komptine checkout: `uv run`
runs there, and git would see the customers' VAT numbers and amounts.

## When, and whose job

- By the **25th of the month after the quarter** (25 January, April, July, October), weekends
  included. The intra-Community listing has the same date; the annual client listing is due by
  31 March.
- `uv run compta <slug> vat filing-mode` says whether komptine prepares the returns. When an
  accountant files, komptine only checks: `uv run compta <slug> vat return --period <year>-Q<n>`
  and `uv run compta <slug> vat reconcile --period <year>-Q<n>` against the returns imported with
  `uv run compta <slug> vat import-submission`. Report any difference, and stop there.
- When an accountant takes the returns back, or the company turns monthly, the human decides it:
  `uv run compta <slug> vat end-filing --from <year>-Q<n> --basis … --username agent` ends
  komptine's filing from that quarter (never `vat disable-filing` once komptine has filed one).

## The routine

1. Complete the quarter's books with `komptine-books`: bank, documents, matching.
2. `uv run compta <slug> vat prepare --period <year>-Q<n>` shows the grids, what blocks the return
   (`!`), the warnings and the deadline. Clear every blocker as the playbook says. An error that no
   document explains is a regularisation with its reason: `uv run compta <slug> vat regularise …`,
   before the export: once the quarter is exported, a regularisation goes to the next quarter. It
   changes what the human files: give it with its amount and reason in the message of step 6,
   for their yes before they upload.
3. **Before the export, stop and tell the human when komptine cannot prepare the return** (the
   playbook's « Not supported »). No blocker shows these, so check each one yourself:
   - a reverse charge taxed at 6 % or 12 % (renovation work in co-contracting, say): komptine
     declares it at 21 % and only warns (`reverse_charge_rate`);
   - the company files monthly;
   - a deduction limited by a pro-rata (a partly exempt company);
   - triangular operations, or imports with deferral (grid 57).

   Then export nothing: the human, or their accountant, prepares that return.
4. Once the quarter is over: `uv run compta <slug> vat export-xml --period <year>-Q<n> --output
   <workspace>/tva-<year>-q<n>.xml --username agent`, checked against the official schema and
   kept by komptine with what it declares. A credit (grid 72): ask the human for `--refund yes` or
   `--refund no`. In Q4, when komptine prepares the year from after its first quarter, ask whether
   the year's client listing is nil (`--client-listing-nihil yes|no`). Both choices are theirs.
5. When grid 44, 46 or 48 is filled: `uv run compta <slug> vat intra-listing --period <year>-Q<n>
   --output <workspace>/releve-<year>-q<n>.xml`. A customer's member state is its number's
   prefix, never its address: record a missing one with
   `uv run compta <slug> entity set-vat-country …`.
6. One message to the human: the files, the amount to pay or the credit, the deadline, each
   regularisation with its amount and reason, and the page `/dashboard/vat/filing`. They upload in
   Intervat, pay to the account MyMinfin shows, and send you the filing date and its reference.
7. `uv run compta <slug> vat record-filing --period <year>-Q<n> --xml
   <workspace>/tva-<year>-q<n>.xml --filed-on … --reference … --username agent`, with the very
   file the human uploaded: the filing is recorded from its export, so a document that arrived
   since simply goes to the next return.
8. Once a year, by 31 March: `uv run compta <slug> vat client-listing --year <year> --output
   <workspace>/listing-<year>.xml`. When komptine prepares the returns from after the year's first
   quarter, the earlier sales must be entered first: komptine never hands out a listing it knows to
   be incomplete.

## Rules that never bend

- komptine never files and never pays: the human does both.
- A filed quarter never changes. Late documents and corrections go to the next return (grids
  61/62). Never void a document to make a file match: a file edited by hand cannot be recorded.
- Take the payment account from MyMinfin, never from memory.
