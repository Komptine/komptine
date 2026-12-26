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
any other account is refused — a fixed asset bought and unpaid is an entry by hand.

**An invoice paid since.** When the next year's payment is already matched, its allocation would
count the invoice a second time, in the wrong year. `book_unpaid` removes the allocation
(`matching.delete_allocation`, audited on both sides), books the closing entry, and turns the
payment into a settlement, in one transaction. It refuses, with the reason, when the payment sits
in a closed or locked year, also pays other documents, or feeds the fixed-asset register.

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
`settle_without_payment`, with a mandatory reason.

**Auto-book settles before any rule.** `auto_book_bank_to_account` asks
`open_items.settlement_plan` first. A movement is settled when it identifies one open invoice:
its structured communication, the invoice number in the free communication, or the only open
invoice of that counterparty with exactly that amount. A movement of a counterparty with open
invoices that identifies none is **not booked by its rule** and is listed
(`open_item_candidates`): the rule would put it in the result a second time. The human or the
agent says which invoice it pays (`year-end settle`) or books it by hand.

**The audit check `open_items`** (global, step 05) reads `open_items.inconsistencies`: a
settlement that no longer ties to its entries (error), and a movement booked on the result with
the amount and the counterparty of an invoice still open (warning: the same income or cost
counted twice).

**Limits.** Euro only. One closing entry per invoice. No reclassification `400 → 407`. The
281.50 computation reads payments, so a fee invoice booked unpaid in one year and settled in the
next is in neither year's slips: check such a payee by hand.

## The three questions (`komptine.year_end`)

The stock and the provisions are **answers** (`year_end_answers`, one row per year and question);
a doubtful customer is a **decision per invoice and year** (`receivable_write_downs`). Each
carries who recorded it, when, and its basis, and each owns the entry booked from it: recording
again replaces the entry, clearing removes it (`journal.delete_journal_entry`, so the deleted
entry keeps its snapshot). Every writer is audited and refuses a closed year.

**The answer is the state at the closing date, never a movement.** The human gives what stands
on 31 December — the inventory, the provisions still needed, what is judged lost on an invoice —
and komptine books the difference with the books. A state can be checked against a paper; a
movement cannot, and an agent asked for « the change » would compute it from books that may be
wrong. For the same reason an answer must mention everything already in the books: a stock
account or a provision with a balance and no figure in the answer is refused, never silently
left or emptied.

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
  by hand: they are lifted only for what the recorded answers explain to the cent.

Provisions for taxes (`161`) and deferred taxes (`168`) are not answers: they stay entries by
hand under the blocker.

## Doctor

Step 07 of an open year, once it is over, holds a todo for: the invoices unpaid at the closing
date and not booked; the stock, when due and unanswered; the provisions, when unanswered; the
customer invoices to decide. A closed year is asked nothing: it takes no entry.

The two tables join the handover's digest (`doctor._tax_input_queries`). A table added to the
digest after marks were given must not undo them: `books_fingerprint` writes the marker of a
table in `_COVERED_WHEN_PRESENT` only when it holds a row for the exercise, so books that never
used it keep their mark.
