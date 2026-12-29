# Sole proprietors

The workspace belongs to one business. `company.legal_form_setting` maps PP, EI,
eenmanszaak and sole-proprietor to `legal_form=pp`. A natural person has no CBSO
model or code. Using the partnership exemption would still derive corporate tax
and require an annual approval. Existing books, including an unspecified legal
form, keep their previous behaviour.

The [National Bank's filing list](https://www.nbb.be/en/central-balance-sheet-office/preparation-and-filing/who-must-file/belgian-companies)
excludes sole proprietors. [Business Belgium](https://business.belgium.be/manage-a-business/move-or-change-your-business/change-the-form-of-your-company)
explains the personal income tax regime. The [275F instructions](https://finances.belgium.be/sites/default/files/Toelichtingen-biztax/121-275-f-explications-2025.pdf)
apply art. 307 §1/2 CIR92 to corporate taxpayers. The [CSA alarm-bell checks](https://www.cnc-cbn.be/fr/avis/analyse-au-regard-du-droit-des-comptes-annuels-de-la-procedure-de-sonnette-dalarme-sous-le-0)
under arts. 5:153 and 7:228 concern companies.

## Result and closing

`company.is_sole_proprietor` selects the ordinary P&L without invoking the fiscal
engine, its filed provision overrides or prior-year adjustments. The result carries
forward without a synthetic 670 expense or 450 liability. Real journal lines remain
visible. `require_corporate` guards corporate filing and tax paths. The shared
start date still identifies a first year of activity.

Doctor keeps the opening, invoices, stock, provisions, doubtful customers, audit,
handover and applicable VAT checks. Corporate advice is inapplicable. The accounting
snapshot can close and reopen without a filing marker. No IPP/PB calculation is
implied by a zero corporate tax amount.

Changing the form across this boundary can change past results. The identity
writer protects active snapshots, annual filings, imported comparatives, 275F
filings, booked VAT write-offs and VAT returns affected by linked owner
movements (checking both the ledger recognition date and the invoice date /
recorded invoice-basis filing). Doctor step `06` invalidates for exercises
whose VAT is affected by the owner-account rule, alongside step `09` handover.
Withdraw a mistaken partnership decision first. Before returning to a corporate
form, clear PP provisions and outstanding write-down decisions that lack a
corporate tax treatment, and set back to pro rata the assets that take a full
first annuity (below). A tax decision cannot be inferred from its absence.
Incorporation starts a new workspace.

## Depreciation

Art. 196 §2 CIR92 gives a company the first annuity of an asset in proportion to the
part of the year it was held. The article sits in the corporate-tax title: a sole
proprietor may charge the whole annuity in the year of acquisition, whatever the date
of the purchase, and may also keep to the pro rata share. Art. 61 CIR92 asks only that
a depreciation be necessary and match a loss of value of the period; that a natural
person may take whole annuities is the administration's practice as Belgian
practitioners report it.

So the choice is the asset's own, `fixed_assets.full_first_year`, and pro rata
unless it says otherwise: a register that changed its schedules because the legal
form is PP would decide for the taxpayer. `fixed_assets._pro_rata_fraction` is the
one place that reads it. With it, every year charges the same amount and no tail
year follows. For 1,200.00 bought on 1 September over three years, that is 400.00
in each of three years, where the pro rata schedule charges 133.70, 400.00, 400.00
and 266.30.

Whole annuities come with two limits, both from the administration's commentary on
art. 61 (Com.IR 92):

- **The year the activity starts** (n° 61/88 and 61/89). The first annuity is limited
  to the months of activity, the starting month counted whole: an activity started on
  19 August leaves 5/12 of an annuity. komptine does not compute that share. An asset
  acquired in the year of the recorded start date (`company_info.constitution_date`,
  any month but January) is refused the option and keeps the pro rata share from its
  acquisition date (`fixed_assets.starting_year_limits_first_annuity`), and
  `biztax.save_constitution_date` refuses a start date that would put an asset already
  holding the option in that year. What the months of activity would have added is
  charged in the last year of the schedule instead.
- **The year of disposal** (n° 61/100). The administration accepts no ordinary
  depreciation in the year an asset is sold. Courts have accepted a share of that year
  in proportion to the time held (Antwerp 13.12.2005, Ghent 19.10.2010). For an asset
  with whole annuities the register keeps to the administration's reading: one annuity
  for each year at whose close the asset is still there, none in the year it leaves
  (`_yearly_charges`). A whole annuity on the way in and the days held on the way out
  would charge almost two years for one year of holding; the depreciation not taken
  comes back as a lower gain or a higher loss on the sale. A pro rata asset keeps its
  days on both sides.

A company's books refuse it (`_check_full_first_year`), and the form cannot leave PP
while an asset holds it. Changing it moves the schedule of every year, so the
closed-year guard holds it like the useful life, and a review (06) or a handover (09)
marked before the change is stale (`doctor.books_fingerprint`: its own query, over the
assets that hold the option only, so a mark made before the column existed stands).

It is a choice made on the tax return. At registration it is one of the asset's
facts, like its deduction category; afterwards its one writer is
`fixed_assets.set_full_first_year`, which records the old and the new value under a
username (`komptine fa set-first-year … --username`, `PATCH /fixed-assets/{id}`).

Booking the whole annuity by hand next to a pro rata register is no substitute.
The first year looks right, but the register still charges its own later years:
on the same example the profit and loss account charges 1,466.30 for an asset of
1,200.00, and the audit reports the year after as an error.

## Owner movements

The default chart seeds `109` as equity only for PP. A debit reduces owner equity
even when it makes the balance negative. This is a bookkeeping convention. It
does not convert an existing current account or create a synthetic expense.

For PP only, the VAT policy supplies a permanent zero deduction for exactly
`109`. Private use is outside the taxable use that gives a right to deduct
(art. 45 §1 CTVA). In a bank or document-linked OD split (including class 20–27
equipment alongside `109`), a private-use share on `109` stays in the
denominator of the invoice's weighted rate, whereas an owner-funding credit on
`109` (`Dr expense/asset / Cr 109` for a purchase paid personally) is treated
as the settlement leg and leaves business VAT deductible in full. Year-end
`book_unpaid` preserves mixed result/`109` payment splits on the closing entry
(and refuses unpreservable splits before unlinking the payment). Only a
business purchase account can decide the purchase grid. A fully private payment
or OD booking cannot inherit a supplier's normal deduction. An unlinked
adjustment has no invoice share and therefore does not change VAT. See
[step 05](../docs/playbook/05-match-and-book.md#owner-movements) for examples.
