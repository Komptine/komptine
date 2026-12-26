# Partnerships that owe no deposit (SNC/VOF, SComm/CommV)

**Status: indicative.** The path below is built and tested on synthetic books (the demo
company's year, kept as an SComm). No real partnership's year has been run through it: the
first one that is must be read with the human's accountant.

## What the law says

Read in the texts, article by article; nothing else is relied on.

- **A partnership is a company with legal personality** (art. 1:5 §2 CSA), so it is subject to
  corporate income tax (art. 2 and 179 CIR92): its tax is the ISoc komptine computes.
- **It draws up annual accounts every year** — balance sheet, income statement, annex — and
  submits them for approval to *the partners in meeting, or the general meeting*, within six
  months of the closing date (art. 3:1 §1 CSA).
- **The deposit with the National Bank does not apply** (art. 3:9 CSA) to:
  1. a *small* company that is an SNC or an SComm (the size test of art. 1:24 CSA);
  2. an SNC or an SComm whose partners with unlimited liability are all natural persons.

  So a deposit is due only by a partnership that is not small **and** counts a legal person
  among its partners with unlimited liability. (The article's own exceptions — insurers, credit
  institutions, investment firms, certain public-interest entities — are outside what
  komptine keeps.)
- **The equity heading** « Apport » reads « Avoir social » for an SNC or an SComm (art. 3:89
  §2 of the royal decree of 29 April 2019).
- **The annual accounts go with the corporate tax return** (art. 307 CIR92).

Two options the law gives a small partnership are *not* used: not drawing up annual accounts
by the King's rules below a turnover the King sets (art. 3:2 al. 2 CSA), and the simplified
bookkeeping in three journals (art. III.85 CDE). komptine keeps double-entry books and the
same accounts for every company.

## The decisions

**The form is recorded by its name, beside the model.** `company_info.legal_form` stays the
CBSO model (`kap` / `app`) that some thirty readers switch on; a partnership is an `app`
company. `--legal-form` (`komptine setup`, `komptine company set`) also takes the form's own
name — SRL, BV, SA, SNC, VOF, SComm, CommV… — and then records `legal_form_code` too, a member
of `bnb.LEGAL_FORMS`, through the same audited `company.set_company`. The code follows the
legal form: kept when the same model is given again, dropped when the model changes, never
set on its own, and never changed away from a partnership while a year still records the
« no deposit » decision below. `company.is_partnership(conn)` is the one predicate; it is false while only
the model is known, so nothing changes for a company set up as `app`.
*Alternative refused:* a third model value. Every reader of `legal_form` would have had to
learn it, and the annual accounts of a partnership *are* the model without capital.

**That no deposit is due is a recorded yearly decision.** Neither limb of art. 3:9 can be
read from the books: the partners are not in them, and the size test is itself a recorded
decision (`small_company`). Section `no_deposit` of `bnb_filing_data` holds `{ground, basis,
recorded_by, recorded_at}` — `ground` is `small` (1°) or `natural_persons` (2°) — with one
audited writer, `bnb.save_no_deposit` (`komptine bnb set-no-deposit`), on the `debt_maturity`
pattern: mandatory basis and username, the generic writers refuse the section,
`clear_no_deposit` needs a reason. It is refused for a company that is not a partnership, on
a stub year of a longer exercise, when the year's own identification names another form,
when the year's `small_company` decision says the company is not small and the ground is
`small`, and once stage 1 of the year is recorded. No table, no migration.

**The ground is read again at both stages.** What the decision rests on stays open after it:
the size decision even after stage 1 (it is BizTax data, locked at stage 2 only), and the
year's identification, which carries the year's own legal form and takes any form of the
same model — an SRL and an SComm are both `app`. `bnb.no_deposit_contradiction` is the one
check: the company is a partnership, the year's identification names none other, and the
size decision does not deny limb 1°. The decision's writer, `mark_bnb_filed`,
`mark_biztax_filed` and the doctor all call it, and the identity writer refuses another
form on a year that holds the decision. A year whose ground fell after the approval was
recorded is therefore not finished: the ISoc stage refuses until the record is corrected, or
the approval and the decision are withdrawn and the accounts deposited.
*Why:* a decision checked once, when written, vouches for nothing by the time it is used.

**Stage 1 records the partners' approval through the same row.** `annual_filings.bnb_*` is
what some thirty guards read (`is_bnb_filed`, `check_bnb_not_filed`, the filed calendar
years). With the decision, `year_close.mark_bnb_filed` writes the same row but requires the
partners' approval date (the year's own `identification.approval_date`, the writer every
company uses) instead of a deposit, and answers `approved`. « Approved, not deposited » is
*derived*: stage 1 recorded and a decision present (`year_close.no_deposit_approval`,
`get_filing_info()["bnb"]["no_deposit"]`). It cannot flip behind the row, since the decision
and the approval date are locked while stage 1 stands. Both withdrawals work as for any
company; the ISoc stage reads the ground again (above).
*Alternative refused:* a second marker (« approved ») beside the stage. Each guard would have
had to learn it, and one forgotten guard is a year that reopens after its accounts were
approved.

**Nothing asks for the deposit.** With the decision, `doctor` step 07 no longer calls the
deposit's readiness (`bnb_identification_status`: identification, directors, N-1 column),
step 02 no longer asks for last year's comparatives, and the Year End page words stage 1 as
the approval. Without it, a partnership is told both ways: record the decision, or complete
the deposit's items and deposit anyway (the micro and abridged models carry both forms).
The debt-maturity question is not the deposit's alone — it is a standing audit check — and
stays.

**The accounts go with the tax return.** Stage 1 of such a year is the partners' approval,
never a deposit, so a reader of `annual_filings.bnb_filed_at` that concludes « deposited »
is wrong for it. The BizTax fill sheet's attachments line is one: with the decision it says
that no deposit is due and that the annual accounts are to be attached (art. 307 CIR92),
before stage 1 and after it. `komptine tax facts` names the form (`company.legal_form_name`,
`company.partnership`), so the advice does not apply an SRL's distribution tests to it.

**Rules written for another form are not applied.** The alarm-bell procedures sit in the
books of the SRL (art. 5:153 CSA) and of the SA (art. 7:228–7:229); Book 4, which governs a
partnership, has none: the audit check passes with that sentence. The SRL's gate on a
contribution still booked on a capital account (`bnb.legacy_apport_missing`, worded for the
SRL's conversion) is not raised either; the figures are unchanged, a 10x balance is read as
rubric 110 in the model without capital.

## What is not covered

- **A partnership that must deposit** needs the full model, which komptine does not produce:
  the intake (playbook 00) still stops there.
- **No annual-accounts document in the legal layout for the partners.** komptine gives the
  balance sheet, the income statement and the trial balance (dashboard, `export workbook`),
  and no annex. The iXBRL is the deposit's document: it asks for the deposit's items and
  prints the model's heading (« Apport » / « Inbreng »), not « Avoir social ».
- **The option of art. 3:2 al. 2 CSA and the simplified bookkeeping of art. III.85 CDE.**
- **The partners' side**: what they may take out, how each is taxed.
- **The decision is recorded from the command line only**; the API shows it
  (`GET /bnb/status`, `GET /fiscal-periods/filing-status`) and records stage 1.
- **Guard messages elsewhere** still say « BNB-filed » of a year approved without deposit:
  the guard is right, the word is the deposit's.
- The yearly identification's legal form is not compared with the company's form, and an SC
  is still given the SRL's alarm-bell rule.
