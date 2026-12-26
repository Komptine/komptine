# Year end: what the payments do not show

komptine's books follow the payments: an invoice enters the result when it is linked to a booked
bank movement. Four things of a closing date are in no payment: the invoices not yet paid, the
stock, the provisions, the customers who may not pay. Until now the playbook asked the agent to
book each by hand. This note says how komptine books the first itself, and asks for the three
others.

## Invoices unpaid at the closing date (`komptine.open_items`)

**The entry.** `book_unpaid(conn, year, …)` books, on the closing date, one entry per invoice of
the exercise not paid by then: the trade account (`400` for a sale, `440` for a purchase) against
the result account, for the unpaid part, gross, linked to the invoice through
`entry_document_links` with `vat_date` = the invoice's date. Stored 2-line gross like every
entry; the VAT is expanded at read time from the document (`journal.vat_expansion_atoms`), so
nothing new computes VAT.

**The account** is, in order: the one given (`--account DOCUMENT_ID=ACCOUNT`), the one the
invoice's later payment was booked on, the counterparty's rule. No account, no entry: the invoice
is listed with the reason. The link-based VAT expansion reads lines of classes 6 and 7 only, so
any other account is refused — a fixed asset bought and unpaid is an entry by hand. So is an
appropriation account (classes 69 and 79, `accounts.is_appropriation_account`): it is in class
6 or 7 by its number, and no invoice is a distribution of the result.

**An invoice paid since.** When the next year's payment is already matched, its allocation would
count the invoice a second time, in the wrong year. `book_unpaid` removes the allocation
(`matching.delete_allocation`, audited on both sides), books the closing entry, and turns the
payment into a settlement, in one transaction. It refuses, with the reason, when the payment sits
in a closed or locked year, also pays other documents, or feeds the fixed-asset register.

A payment that pays two invoices unpaid at the closing date is converted for both or for
neither: a settled movement carries no match, so it cannot stay matched to the one and settle
the other. When only one of them is booked in the run (the other not named, or blocked), both
are left with that reason, in a dry run as in a real one (`_with_their_payments_whole`). So are
the invoices of a payment that nets a receivable against a payable: its entry has one line off
the bank and cannot sit on `400` and `440`.

**A possible payment inside the year.** A movement of the same counterparty and amount, dated
between the invoice and the closing date and matched to nothing, may be that invoice's payment
booked by a rule. Booking the invoice as unpaid would then count it twice. Such an invoice is
listed with the movement and booked only when named (`--document`), which states it is unpaid.

**A settlement** (`open_item_settlements`) says « this movement pays that invoice booked unpaid ».
`settle` books the movement on the invoice's trade account, or moves its entry there, and never
writes an `allocations` row: the allocation is what makes VAT and result follow a payment, and
both were taken at the closing date. `matching._remaining_bank_amount` and the match context
subtract settlements, so a settled movement is offered to no other document. A row without a
movement closes an invoice paid otherwise (a set-off, a loss booked by hand):
`settle_without_payment`, with a mandatory reason and a date that is a real day, not before
the invoice was booked unpaid, and not in a closed year — the date decides at which closing
dates the invoice reads as open.

**One movement, one trade account.** A movement's entry has one line off the bank. `settle`
moves that entry to the invoice's trade account when it sits elsewhere, but never once the
movement already settles another invoice there: a receipt that settles a customer invoice on
`400` cannot also settle a supplier's credit note on `440`. The second part is booked by hand.

**Auto-book settles before any rule.** `auto_book_bank_to_account` asks
`open_items.settlement_plan` first. A movement is settled when it identifies one open invoice:
its structured communication, the invoice number in the free communication, or the only open
invoice of that counterparty with exactly that amount. A movement of a counterparty with open
invoices that identifies none is **not booked by its rule** and is listed
(`open_item_candidates`): the rule would put it in the result a second time. The human or the
agent says which invoice it pays (`year-end settle`) or books it by hand. A movement in another
currency is listed the same way, since `settle` takes euros only: the preview never announces a
settlement the run would refuse. And whatever `settle` refuses during the run, a closed year
included, leaves that movement listed with the reason; the run goes on.

**An open item keeps its invoice.** The closing entry, the settlements and a write-down all
hang on the document. `documents.void_document`, `set_not_invoice_or_assimilated` and
`dedup_void` therefore refuse (the last one skips, with the reason) a document booked unpaid,
and say what to undo first, in order: the write-down decision, the settlements, the closing
entry (`open_items.booked_unpaid_hold`). An open item is derived, so this holds as well for an
invoice someone booked on `400` / `440` by hand and linked: before, a void dropped the link and
left the entry in the books, a receivable and its income without their invoice. The open items
are read from live documents only, so books where a document was voided another way show it as
no open item, and the audit reports what was left behind.

**The audit check `open_items`** (global, step 05) reads `open_items.inconsistencies`: a
settlement that no longer ties to its entries, a settlement or a standing write-down whose
invoice is no open item any more (errors), and a movement booked on the result with the amount
and the counterparty of an invoice still open (warning: the same income or cost counted twice).

**Limits.** Euro only. One closing entry per invoice. No reclassification `400 → 407`. The
281.50 computation reads payments, so a fee invoice booked unpaid in one year and settled in the
next is in neither year's slips: check such a payee by hand.

## The three questions (`komptine.year_end`)

The stock and the provisions are **answers** (`year_end_answers`, one row per year and question);
a doubtful customer is a **decision per invoice and year** (`receivable_write_downs`). Each
carries who recorded it, when, and its basis, and each owns the entry booked from it: recording
again replaces the entry, clearing removes it (`journal.delete_journal_entry`, so the deleted
entry keeps its snapshot). Every writer is audited and refuses a closed year. A refused answer
writes nothing, the accounts it would have added to the chart included.

**The answer is the state at the closing date, never a movement.** The human gives what stands
on 31 December — the inventory, the provisions still needed, what is judged lost on an invoice —
and komptine books the difference with the books. A state can be checked against a paper; a
movement cannot, and an agent asked for « the change » would compute it from books that may be
wrong. For the same reason an answer must mention everything already in the books: a stock
account or a provision with a balance and no figure in the answer is refused, never silently
left or emptied.

**An answer a later year rests on does not move.** Because each entry is a difference with the
books, the answer of 2026 was computed from the balances 2025 left. Changing or clearing the
stock, the provisions or a write-down of 2025 afterwards would leave the accounts of 2026 away
from what its answer states, with no error anywhere. So `set_stock`, `set_provisions`,
`set_write_down`, `clear_answer` and `clear_write_down` refuse while a later year holds an
answer to the same question (for a write-down: a decision on the same invoice), and say to
withdraw that one first, then record it again. They refuse as well while any later year is
closed: its opening balances are the ones this entry would change.

**Provisions the books open with.** A provision booked before the first answer — in the opening
balance, or by hand in an earlier year — was taxed or exempt when it was booked, and nothing in
the books says which. Reading it as new would add a taxed one to the base a second time, and
its later reversal would never give that tax back. The first provisions answer of such books
(`provisions_opening`: a balance on 160 / 162 / 163 / 164–165 the day before the exercise, the
opening entry counted whatever its date, and no answer for an earlier year) must therefore state
how much of that balance stood among the taxed reserves that day, with its basis
(`opening_taxed`, `opening_basis`; `--opening-taxed`, `--opening-basis`): the code 1009 of the
last return filed, or 0 with the form 204.3 when it was exempt. It is stored in the answer
(`opening`: balance, taxed, basis) and is where the taxed reserve starts (`provisions_at`). The
statement is refused where it is not due: an earlier answer is the start, and books that open
with no provision have nothing to state. Before the first answer every day reads those opening
figures, so recording it moves no earlier year's base.

- **Stock** (`set_stock`): one value per kind, `300` raw materials, `310` supplies, `320` work in
  progress, `330` finished goods, `340` goods; the change against `609` (bought) or `712` / `713`
  (produced). Asked only when the books show purchases of class 60 or a class 3 balance
  (`stock_question_due`): a service company is not asked. Orders in progress (`37`) and stock
  write-downs are entries by hand.
- **Provisions** (`set_provisions`): the list standing at the closing date, each with its kind
  (`160` pensions, `162` major repairs, `163` environmental obligations, `164` other), amount, tax
  treatment and its basis. Asked every year: nothing in the books tells whether a dispute exists.
  « None » is an answer, with its basis.
- **Doubtful customers** (`set_write_down`): the write-down standing on one customer invoice
  booked unpaid, `6340 ↔ 409`, a reversal through `6341`, capped at what is open. The doctor puts
  to the human every such invoice still open more than `OVERDUE_DAYS` (90) after it fell due,
  and every one written down before. The 90 days are komptine's threshold for asking, not a rule
  of law: art. 3:46 of the royal decree of 29 April 2019 asks whether payment is uncertain, and
  only the human knows.

**Tax.** A provision and a write-down on a receivable are exempt only under art. 48 CIR92 and
art. 22 to 27 AR/CIR92. komptine never judges that: the human states `exempt` or `taxed` with a
basis.
- `taxed`: a taxed reserve. `write_downs.exercise_taxed_reserve_parts` adds the recorded amounts
  standing at the start and the end of the exercise to the bonds' (`design/biztax.md`), and
  their change enters the base through the one resolver, `exercise_taxed_write_downs`. The fill
  sheet shows provisions on code **1009** and write-downs on **1020**.
- `exempt`: nothing enters the base. The fill sheet notes the amounts to type among the exempt
  reserves and the form 204.3 to attach.
- The fill sheet's blockers on class 16 and on the receivable contras stay for everything booked
  by hand: they are lifted only for what the recorded answers explain to the cent — at the
  start of the first answered exercise, by its opening statement.

Provisions for taxes (`161`) and deferred taxes (`168`) are not answers: they stay entries by
hand under the blocker.

## Doctor

Step 07 of an open year, once it is over, holds a todo for: the invoices unpaid at the closing
date and not booked; the stock, when due and unanswered; the provisions, when unanswered (with
the opening question when the books carry one before the exercise); the customer invoices to
decide. A closed year is asked nothing: it takes no entry.

The two tables join the handover's digest (`doctor._tax_input_queries`). A table added to the
digest after marks were given must not undo them: `books_fingerprint` writes the marker of a
table in `_COVERED_WHEN_PRESENT` only when it holds a row for the exercise, so books that never
used it keep their mark.
