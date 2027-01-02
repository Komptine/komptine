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
in a closed or locked year, also pays other documents, feeds the fixed-asset register, or is
matched for part of its amount only (a settlement puts the whole movement on the trade account).

It refuses as well a payment that is the **source of another movement's implied VAT**
(`bank_transaction_implied_vat`). Unmatched, that payment carries no document, and the movement
that reads its VAT from it would lose that VAT in its own year: a movement of 2024 that took 21
of VAT from a payment of January 2026 would see the return of 2024, closed, go from 21 to 0.
`matching.delete_allocation` refuses that unlink itself while the reading movement's year is
closed or BNB-filed (`implied_vat.check_source_free`, `design/vat.md`). The conversion refuses it
in an open year too, and before anything is unmatched: a settlement never carries a document, so
the link would be left reading nothing. The match stays, and the cost or income is moved to the
year with an accrual.

**A payment whose accrual brings it into the exercise is not converted.** The accrual's entry on
the closing date already holds the exercise's share of what that payment pays
(`design/core-principles.md`), and a closing entry on top would count it twice. So
`unpaid_at_closing` takes what the payment pays as covered, whatever the percentage:
`book_unpaid` books the rest of the invoice, if any, and the doctor asks nothing more. The balance
sheet then shows what the accrual moved, on 492 (491 for a sale), and nothing on the trade account.

An accrual moves the lines of **its P&L account** only, so it covers each invoice of the payment
for the share of it those lines carry, as the VAT expansion apportions it
(`open_items.AccrualCover`, from `journal.expansion_document_shares`). A payment booked on one
account is covered in full. One January payment of two December invoices, A on 6120 (1,000 +
210) and B on 6110 (500 + 105), accrued on 6120 alone, covers A and none of B: B stays on the
list, with the reason, and is never booked unpaid or converted (the accrual holds the movement).
The way out is a second accrual on the same movement for 6110 (one accrual per movement,
direction **and P&L account**): each moves its own lines and the VAT that comes off them, so
nothing moves twice, and the first exercise holds 1,500 and the next 0. The fee of a payout,
accrued alone, likewise covers nothing of the sale. Where the amounts bind no invoice to a line
(the apportionment then spreads each invoice over the lines pro rata), an accrual of one line
covers a part of each: each stays on the list until every line is accrued, or the accrual is
deleted. The same gap fails the « Accrual drift » audit on that accrual
(`year_close.accrual_drift_audit`), which a payment covered in full never does.

Converting only B's share into a settlement is not done: a movement either pays documents on the
result or settles open items (`settle`), and a trade-account line on an entry that carries
matches would take its share of their VAT. A movement that settles an invoice booked unpaid takes
no accrual either: it sits on the trade account, and its invoice is in the year already.

An accrual that leads to another exercise covers nothing here, and it takes its amount off the
payment's entry on the result. Until it is deleted, `book_unpaid` leaves the invoice with that
reason, and `settle` refuses the movement.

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
read a movement that settles as spent, whole, so it is offered to no document. A row without a
movement closes an invoice paid otherwise (a set-off, a loss booked by hand):
`settle_without_payment`, with a mandatory reason and a date that is a real day, not before
the invoice was booked unpaid, and not in a closed year — the date decides at which closing
dates the invoice reads as open.

**Only a later movement settles.** The closing entry states the invoice was unpaid at the end
of that day, so `settle` refuses a movement dated on or before it, and the automatic plan never
proposes one: a receipt of June 2024 does not pay an invoice of December 2025. If such a
movement did pay the invoice, the invoice was not unpaid: its closing entry is deleted and the
movement matched to it. `settle` also refuses a movement that takes its VAT from another one
(implied VAT): on a trade account it would carry none.

**What a movement puts on the trade account is what it settles.** `settle` books the whole
movement there. A payment of 242 for an invoice of 121 booked unpaid and another of the new
year would leave 121 on `400` with no invoice: income never booked. So `settle` refuses a
movement whose rest exceeds what the other invoices booked unpaid on that account can still
take, and `matching._create_allocation` refuses a document on a movement that settles (a
movement either settles open items or pays documents on the result, not both; the matching
engine reads such a movement as spent, whole, and proposes no document for it). Two ways out,
both named in the refusal: book the other invoice on the trade account too (an entry linked to
it), then settle both; or split the movement's entry by hand. An entry that already has a line
on the invoice's trade account is kept, and the movement settles with that line — which is
also how one receipt settles a customer invoice on `400` and a supplier's credit note on `440`.
An entry that sits wholly elsewhere is moved, but never once the movement already settles an
invoice on another account.

**Auto-book settles before any rule.** `auto_book_bank_to_account` asks
`open_items.settlement_plan` first. A movement is settled when it identifies one open invoice:
its structured communication, the invoice number in the free communication, or the only open
invoice of that counterparty with exactly that amount. The amount never overrides a reference:
a movement whose structured communication is not the invoice's own, or that quotes another
invoice number (`matching._tx_reference_contradicts_doc`, the matching engine's rule), is not
identified by its amount. A movement from before the invoice was booked unpaid settles nothing;
one that names or fits such an invoice, dated from the invoice on, is listed all the same,
since it may have paid it. A movement of a counterparty with open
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
settlement that no longer ties to its entries, a movement that puts on a trade account another
amount than it settles, a settlement or a standing write-down whose invoice is no open item any
more, a write-down above what its invoice had open at the closing date it was decided for
(errors); a write-down above what its invoice has open now, paid since and to decide again, and
a movement booked on the result with the amount and the counterparty of an invoice still open
(warnings: the second is the same income or cost counted twice).

**An entry a record rests on is not deleted or rewritten by hand.** `journal.delete_entry_by_hand`
(`komptine journal delete`, `DELETE /journal/entries/{id}`) and `journal.update_journal_entry`
(`PUT /journal/entries/{id}`) refuse the entry booked from a recorded answer or write-down
decision (`year_end.recorded_entry_hold`): deleted alone, a taxed provision or write-down would
stay in the tax base with nothing in the books. The answer is recorded again or withdrawn, and
its entry follows. They refuse as well a closing entry while a settlement or a write-down rests
on it, and the entry of a payment that settles such an invoice (`open_items.closing_entry_hold`):
the settlement is removed first. The bank page's rebook and unbook are not held: the audit
reports the movement whose entry no longer carries what it settles.

**A closing entry keeps its invoice.** The link-document `DELETE` refuses (409) to unlink an
invoice from the closing entry `book_unpaid` wrote for it (its `book_unpaid` audit row, whatever
accounts the entry carries since: reclassified from 400 to 290 it still holds the revenue), settled
or not, and from any entry that books it on its trade account while a settlement or a write-down
rests on it (`open_items.closing_link_hold`): the entry would keep its revenue or charge on the
trade account with no invoice, the invoice would read as not booked, and `book_unpaid` would book
it a second time (121 of revenue becoming 242). The closing entry is deleted instead, after its
write-down decision and its settlements; the refusal lists the steps in that order. An invoice
booked on `400` / `440` by hand, with nothing resting on it, is unlinked as before: the link is
its writer's.

**Fee slips 281.50.** The slips are on what is paid, read from the payments' own entries. The
payment of a fee invoice booked unpaid sits on `440` and has no fee line, so
`fiches._settled_fees` adds it: in the year of the movement that settles it, for the fee account
of the closing entry, excluding the invoice's VAT, and as a payment linked to its invoice (art.
57 al. 3 CIR92). A fee invoice closed without a bank movement — a set-off and a payment in cash
are payments too, a loss is not — is named in the computation's warnings, to add by hand.

**Limits.** Euro only. One closing entry per invoice. No reclassification `400 → 407`.

## The three questions (`komptine.year_end`)

The stock and the provisions are **answers** (`year_end_answers`, one row per year and question);
a doubtful customer is a **decision per invoice and year** (`receivable_write_downs`). Each
carries who recorded it, when, and its basis, and each owns the entry booked from it: recording
again replaces the entry, clearing removes it (`journal.delete_journal_entry`, so the deleted
entry keeps its snapshot). Every writer is audited and refuses a closed year. A refused answer
writes nothing, the accounts it would have added to the chart included.

**The answer is the state at the closing date, never a movement.** The human gives what stands
on the closing date (31 December, or the company's own: `design/financial-year.md`) — the inventory, the provisions still needed, what is judged lost on an invoice —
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
with no provision have nothing to state. It is read on one day and in one sense: the eve of the
first answered exercise, as the position that exercise starts from (`provisions_at(…,
opening=True)`). The same day read as the end of the exercise before, and every earlier day,
has no record. An earlier year therefore shows no provision that nothing recorded for it, keeps
its blocker on class 16, and its base does not move when the first answer is recorded.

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
  only the human knows. A write-down on an invoice paid since stands until the next decision:
  the audit reports it, and the next closing date asks again.

**Tax.** A provision and a write-down on a receivable are exempt only under art. 48 CIR92 and
art. 22 to 27 AR/CIR92. A company's provision must also come from an obligation the company
contracted, or from a legal or regulatory obligation other than accounting law (art. 194
CIR92): a repair that is only planned, on a quotation, is not exempt. komptine never judges
that: the human states `exempt` or `taxed` with a basis, and every message that asks for it
states the condition (`year_end.EXEMPT_PROVISION`). A `null` or a number where a text is due
(label, treatment, basis) is refused, never read as text.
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
