# 06 — Review: the checks an accountant would make

**Goal:** before closing the year, go through the bookings with a reviewer's eye. Each finding is
either corrected (when the facts are certain) or written down as a point for the human to confirm.
The findings feed the tax advice (step 08) and the handover message (step 09).

For PP, review [owner movements](05-match-and-book.md#owner-movements) and private shares.
Skip corporate tax, directors and dividends. Take the findings straight to the handover.

For each check: what to look for, the rule (with its legal basis), what to do. The amounts and
rates below are those in force in 2025: check each for the year you keep.
`uv run compta <slug> tax facts --year <year>` gives the ones komptine applies.

## 1. Private expenses paid by the company

- **Look for:** holidays and travel agencies, ski passes, hotels on weekends, household appliances,
  consumer electronics, wine and food shops, garden equipment; invoices in the director's personal
  name; card payments abroad during holidays. Purchases the director paid back are fine — check the
  repayment exists.
- **Rule:** an expense is deductible only if it is made to earn taxable income (art. 49 CIR92) and
  VAT is deductible only for business use (art. 45 §1 CTVA). A private expense borne by the company
  is a benefit for the director, to be reported on their 281.20 slip; an unreported benefit exposes
  the company to the special assessment of art. 219 CIR92.
- **Do:** book it to the director's current account when it is to be repaid, otherwise as a benefit
  in kind; reverse any VAT deducted on it. Record each case.

## 2. VAT at 6 % on renovation work

- **Look for:** sales invoices at 6 % to a customer with a VAT or enterprise number, a business name
  (an office, a shop, a practice), or for work that is not on a home (a business site, offices).
- **Rule:** 6 % applies only to work on a home first occupied at least 10 years before, used mainly
  as a private home, invoiced to the final consumer (AR n° 20, table A, heading XXXI). Otherwise
  21 % — or co-contracting (next check).
- **Do:** list the invoices and, where 21 % applies, the VAT difference (15 % of the base);
  asking the supplier for a corrective invoice and regularising the VAT are the human's to do.

## 3. Co-contracting (autoliquidation) in construction

- **Look for:** sales at 0 % "autoliquidation" and purchases from subcontractors.
- **Rule:** immovable work for a customer who files periodic VAT returns in Belgium is invoiced
  without VAT, and the customer self-assesses it (art. 51 §2, al. 1, 5° CTVA; art. 20 AR n° 1).
  What decides is the customer's own VAT status, never its sector: a customer whose activity is
  mostly exempt but that files periodic returns, as a mixed taxable person or through a VAT unit,
  gets co-contracting; a customer that files none (a private person, a taxable person whose operations are all exempt
  under art. 44 CTVA, a small business under the franchise of art. 56bis CTVA) is charged VAT.
- **Do:** for each co-contracting customer, find out whether it files periodic VAT returns: ask it
  and keep its written answer. A VAT number alone does not prove it, and its activity never does.
  For purchases, check the self-assessment is in the VAT computation.

## 4. Purchases from other EU countries

- **Look for:** foreign invoices without VAT.
- **Rule:** intra-EU acquisitions of goods and services are self-assessed in Belgium, in the
  period of chargeability.
- **Do:** check they are in the VAT computation of the right quarter.

## 5. Vehicles

- **Look for:** vehicle purchase, leasing, fuel cards, insurance, car washes.
- **Rule:** a passenger car's VAT is deductible at most 50 % (art. 45 §2 CTVA); its costs are
  deductible according to its CO2 emissions and order date (art. 66 CIR92), at one rate for the whole
  taxable period, set by the year the period begins in; private use is a benefit in kind (art. 36 §2
  CIR92). A car with CO2 emissions ordered from 1 January 2026 in a period that began before is
  deducted at 0 %, a reading the law leaves open: the fill sheet lists it as a blocker, for the human
  to confirm in the handover (step 09). A light commercial vehicle (N1 registration) used only for
  work avoids these limits. Its actual use decides, not its registration: record the facts that show
  it (its fittings, a logbook, the director's own private vehicle).
- **Do:** register the vehicle in komptine (`/vehicles`, `fa set-vehicle`), record its category and
  use; keep the registration certificate.

## 6. Director's remuneration and the reduced tax rate

- **Look for:** monthly remuneration, withholding tax payments, social contributions paid by the
  company, benefits in kind.
- **Rule:** the reduced rate (20 % on the first €100,000) requires, among other conditions, a
  remuneration to one director of at least the year's minimum (€45,000 up to assessment year
  2026, €51,000 for 2027, indexed after), or at least equal to the taxable income; from
  assessment year 2027 the flat-rate benefits in kind may not exceed 20 % of the directors'
  total remuneration (art. 215 al. 3, 4° and 5° CIR92). The remuneration test wants one director
  alone at the minimum, and applies from the fifth taxable period since the constitution.
  Withholding tax applies to the remuneration (art. 270 CIR92), which is reported on a 281.20
  slip.
- **Do:** book the remuneration on `6185`; compute the total for the year (net pay, withholding
  tax, social contributions, benefits); record the reduced-rate decision in step 07.

## 7. Related parties and the director's current account

- **Look for:** companies sharing founders, directors or address; invoices both ways; transfers to
  and from the director.
- **Rule:** prices between related parties must be at arm's length; when paying a contractor for
  construction work, check whether the contractor has tax or social debts that oblige you to
  withhold part of the payment (art. 30bis loi du 27 juin 1969; art. 403 CIR92). Interest on a
  director's advance can be requalified as a dividend (art. 18, al. 1, 4° CIR92).
- **Do:** list the flows with the related company; document the current account (agreement,
  balance, interest or none).

## 8. Dividends

- **Look for:** dividend payments, withholding tax payments (`précompte mobilier`), the
  appropriation of last year's result.
- **Rule:** withholding tax of 30 % (art. 269 §1 CIR92) or a reduced VVPRbis rate (art. 269 §2:
  15 %, 18 % for a dividend attributed from 1 July 2026);
  in an SRL a distribution needs the net-asset and liquidity tests (art. 5:142–5:143 CSA). A
  dividend decided but unpaid at year end is a debt (`471`).
- **Do:** check each distribution's decision, withholding tax and payment.

## 9. Cash

- **Look for:** cash withdrawals and deposits.
- **Rule:** payments in cash are limited to €3,000 (art. 67 loi du 18 septembre 2017).
- **Do:** each withdrawal needs receipts; each deposit from a customer needs its invoice.

## 10. Valid invoices

- **Look for:** purchase invoices addressed to someone other than the company or with another VAT
  number; sales invoice numbers used twice or skipped.
- **Rule:** an invoice must name the customer and its VAT number and bear a unique sequential
  number (art. 5 AR n° 1); formal errors carry fixed fines (art. 70 §4 CTVA).
- **Do:** ask the supplier for a corrective invoice; explain numbering anomalies in writing.

## 11. Cut-off

- **Look for:** last year's invoices booked this year, this year's costs paid next year (social
  contributions, withholding tax, utilities), invoices unpaid at 31 December.
- **Rule:** a cost belongs to the year in which it is incurred (art. 49 CIR92); input VAT may be
  deducted later, within the legal deadline.
- **Do:** accrue what belongs to the year (step 07); record what was booked in the wrong year.

## 12. Fixed assets, restaurant costs, gifts, fines

- **Rule:** improvements that last more than a year are capitalised and depreciated; restaurant
  costs are 69 % deductible (art. 53, 8°bis CIR92) and their VAT is not deductible (art. 45 §3
  CTVA); business gifts and reception costs are 50 % deductible (art. 53, 8° CIR92); fines are not
  deductible (art. 53, 6° CIR92).
- **Do:** check the accounts used, so that komptine's non-deductible-expense computation is right.

## Output

A findings list in `decisions.md`: for each finding, the documents involved (by komptine id, never
copied into git), the amount, the rule, and either the correction made or "to confirm by the
human". Then run `uv run compta <slug> audit` again, and mark the step done:
`uv run compta <slug> doctor done 06 --year <year> --note "<n> findings in decisions.md"
--username agent`. It is accepted once the year is over. The mark covers the books as they are
now: the bookings, the bank movements, the documents and their links. Any later change to them —
the year-end entries of step 07 too — makes doctor ask for the review again (« the books changed
since it was marked done »). The tax decisions step 07 records (BizTax decisions, vehicles,
art. 75 verdicts, write-offs) and next year's work do not. Review what changed, add the findings
to `decisions.md`, and mark it again.

Next: [`07-year-end.md`](07-year-end.md).
