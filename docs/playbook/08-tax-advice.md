# 08 — Tax advice

For a sole proprietor (PP), skip this step and go to [handover](09-handover.md).

**Goal:** a short, concrete tax advice for the company, built from its own figures, shown in the
dashboard next to the books: what is at risk, what can be optimised, what to decide and when. It is
a starting point for the human and their accountant, never a guarantee.

## Gather the figures

```bash
uv run compta <slug> tax facts --year <year> --json
```

returns, in one call, the figures komptine computes for the return and the accounts (amounts as
strings, `null` = not recorded). Each one is the figure the company files or publishes: quote them,
never recompute them. A year whose exercise holds no journal entry is refused.

**Read `final` first.** While it is `false`, the BizTax fill sheet has a blocker (`blockers`): a
figure komptine cannot place on the return — a Cadre to report by hand, a reserve it cannot map, a
missing decision. The tax computed is then not the tax due: resolve the blockers (step 07), or
say in the advice that its figures are provisional and why.

| Section | What it gives you |
|---|---|
| `accounts` | turnover, result before tax, tax, net result, balance sheet total, equity by heading |
| `corporate_tax` | taxable base, whether the reduced rate was applied and the recorded decisions behind it, the tax, the art. 218 surcharge, losses carried forward |
| `director_remuneration` | what account `6185` carries over the exercise against the year's minimum (`minimum`; `minimum_confirmed` false when the year's indexed amount is not known yet) or the taxable base, if lower, and the shortfall; `applies` false in the first four taxable periods since the constitution (`period_index`) |
| `advance_payments` | what was paid per quarter, the surcharge rate on file, and the payment per quarter that would have neutralised the surcharge |
| `non_deductible_expenses` | the add-backs account by account (`of_which_tax` is the corporate tax itself) |
| `investment_deduction` | qualifying assets, excluded ones and why, assets still to verify; what carries in, is used, `expired` this year and carries out — lot by lot under `lots`, each with its `last_year` (`null` = no limit) and the `rule` that limits it |
| `vehicles` | car costs with their deductible share, recorded benefits in kind |
| `vat_returns` | each quarter's VAT as filed against what the books compute |
| `warnings` | what the tax computation itself flags, and each investment deduction that expired this year or can be deducted only until a given year |

Add the review findings (step 06) and `decisions.md`. Two limits of
`director_remuneration`: account `6185` adds every director, while the law wants one director
alone at the minimum, so with several directors check each one's pay; and the test applies only
from the fifth taxable period since the constitution (`applies`, from
`exercise.constitution_date`: when the date is not recorded, or the books start after it, count
the periods yourself).

## What to examine

For each topic: the figures, the test, and — when it applies — the lead, with its legal basis.

1. **Director remuneration and the tax rate.** Does a director receive at least the year's
   minimum (`director_remuneration.minimum`), or at least the taxable income? From assessment
   year 2027, do the flat-rate benefits in kind stay within 20 % of the directors' total
   remuneration? If not, the reduced 20 % rate is lost (art. 215 al. 3, 4° and 5° CIR92); nothing
   else is due on the shortfall. Show the amounts and what adjusting the remuneration would
   change, including social contributions and personal income tax.
2. **Profit distribution, and the order in which money leaves the company.**
   - Repaying a director's loan or current account is not taxed: it comes before a dividend.
   - Dividends: withholding tax 30 %. On shares that qualify for VVPRbis (art. 269 §2 CIR92):
     15 %, and 18 % for a dividend attributed from 1 July 2026 (programme law of 30 May 2026);
     the 20 % step of the second year exists only for a contribution made by 31 December 2025.
   - The liquidation reserve: 10 % contribution when it is booked (art. 184quater and 219quater
     CIR92), then a withholding tax on its distribution that depends on when it was booked. Up
     to 30 December 2025: 5 % after five years, 6.5 % between three and five, 20 % before three.
     From 31 December 2025: 9.8 % after three years, 30 % before (programme laws of 18 July
     2025 and 30 May 2026). Or keep the profit in the company.
   - These rates changed twice in a year: check the ones in force on the day you write.
   - Check the SRL distribution tests (art. 5:142–5:143 CSA).
   - An SNC/VOF or SComm/CommV (the facts say so: `company.partnership`, with the form in
     `company.legal_form_name`) is not an SRL: those tests are
     Book 5's, the SRL's, and komptine holds no rule on what its partners may take out or on
     how each partner is taxed. Say in the advice that this part is not covered, and leave it
     to the human's accountant.
3. **Advance payments for next year.** Estimate next year's tax and propose advance payments that
   avoid the surcharge for insufficient advance payments (art. 218 CIR92). For a calendar year the
   due dates are 10 April, 10 July, 10 October and 20 December; for another closing date, the
   10th day of the 4th, 7th and 10th month of the financial year and the 20th of its last month
   (closing on 30 June: 10 October, 10 January, 10 April and 20 June). Check them against today's
   date and give only those still ahead. When only the last date is left, about 1.5 times the
   estimated tax avoids the surcharge: a last payment earns 1.5 times the reference rate,
   against 2.25 times for the surcharge. These are the rules of 2025: check them for the year.
4. **Investments.** Assets acquired this year that may qualify for the investment deduction
   (art. 68 and following CIR92; komptine's `export form-275u`), and depreciation choices.
5. **Vehicles.** Deductible share of the costs (art. 66 CIR92), VAT (art. 45 §2 CTVA), benefit in
   kind for private use (art. 36 §2 CIR92); the effect of choosing a different vehicle type.
6. **Supplementary pension for the director.** An individual pension commitment or a free
   supplementary pension, deductible within the 80 % limit (art. 59 CIR92), when the remuneration
   allows it.
7. **Risks to regularise.** Private expenses (step 06, check 1), VAT rates and co-contracting
   (checks 2–4), invoices to correct (check 10), withholding obligations (check 7): the amount at
   stake and how to regularise it spontaneously (corrective invoice, VAT regularisation, booking on
   the current account, reporting a benefit in kind). A private expense neither repaid nor reported
   on the director's 281.20 exposes the company to a benefit in kind or to the special assessment
   of art. 219 CIR92. The interest not charged while the director's current account was in debit
   is itself a benefit in kind to report.
8. **Small items.** Restaurant, reception, gift and fine accounts (check 12), so that
   non-deductible expenses are neither missed nor overstated. Receptions and gifts are deductible
   at 50 % (art. 53, 8° CIR92) when the participants or recipients are kept on record.
   Non-specific clothing is not deductible at all (art. 53, 7° CIR92).

## Write the advice

The human asks what to do, not what you found: write recommendations, not a review. Structure, in
the human's language, at most two pages:

1. **What to do** — five or six recommendations ranked by the money at stake. Each gives the
   amount, the action, the deadline and the legal basis.
2. **To regularise** — the risks found, the amount at stake, the action.
3. **The detail of each lever** — estimated effect, conditions, legal basis, deadline; say when a
   lever of the list above does not apply.
4. **To decide and when** — general meeting, appropriation of the result, advance payments, invoices
   to request.
5. **Assumptions and limits** — what you assumed (`decisions.md`), what could not be checked, and
   the sentence: « Ces pistes sont à valider avec votre comptable ou conseiller fiscal avant toute
   décision. »

Rules: figures come from komptine, never estimates you cannot trace; cite the legal basis; propose
nothing aggressive or artificial, and nothing that hides income, documents or facts from the
administration; no advice on financial investments (securities, crypto).

## Publish it

Write it in Markdown to `<workspace>/conseil-fiscal-<year>.md` (headings, lists and tables are
shown as such; HTML is shown as text, and an image as a link with its address — the page never
loads anything from elsewhere), then:

```bash
uv run compta <slug> advice publish conseil-fiscal-<year>.md --year <year> --username agent
uv run compta <slug> advice show --year <year>    # what the dashboard shows
```

The dashboard shows it on the « Conseil fiscal » page, in the menu and on the home page, to the
superuser and user roles only. Publishing again replaces it; the earlier text stays in the
audit log. Summarise it in the handover message (step 09).

Next: [`09-handover.md`](09-handover.md).
