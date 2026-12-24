---
name: komptine-tax-advice
description: "Write a Belgian company's tax advice from komptine's own figures and publish it on the dashboard's « Conseil fiscal » page: what to do first, ranked by the money at stake, each recommendation with its amount, action, deadline and legal basis, then the risks to regularise and the assumptions. Use when someone asks for tax advice or what the tax advice is (conseil fiscal, fiscaal advies), how to lower the corporate tax within the law, what to do about dividends, the director's remuneration, advance payments, a vehicle or a pension, or once the year-end figures are ready."
---

# komptine-tax-advice — what to do, ranked by what it is worth

The method lives in `docs/playbook/08-tax-advice.md`; this skill only tells you how the advice
must read.

## Gather

- `uv run compta <slug> tax facts --year <year> --json` gives every figure as the company files or
  publishes it. Quote them, never recompute them.
- **Read `final` and `blockers` first.** While `final` is `false`, the BizTax fill sheet has a
  blocker: the tax computed is not the tax due. Resolve the blockers (step 07, `komptine-year-end`),
  or write the advice with its figures marked provisional, each blocker named as the reason.
- Add the review findings (step 06) and `decisions.md`: what is provisional, what the human
  answered.
- Check today's date. Every deadline you give must still be ahead.

## Write advice, not a review

- **Open with what to do**: five or six recommendations ranked by the money at stake. Each one
  gives the amount, the action, the deadline and the legal basis. A finding without an action
  belongs further down.
- Then what to regularise, then the detail of each lever, then the assumptions and limits, ending
  with the sentence the playbook requires. Advice written over a blocker says so at its top: its
  figures are provisional until the blockers are resolved.
- Go through every lever of the playbook's list for this company, and say when one does not apply.
- Write in the human's language, at most two pages. Nothing aggressive or artificial, nothing
  that hides income, documents or facts from the administration, and no advice on financial
  investments.

## Publish

Write the advice in the company's workspace, `<workspace>/conseil-fiscal-<year>.md`, where
`<workspace>` is `~/komptine/<slug>/`, the folder `komptine setup` created — never in the komptine
checkout: `uv run` runs there, and git would see it. Then
`uv run compta <slug> advice publish <workspace>/conseil-fiscal-<year>.md --year <year>
--username agent`, and `uv run compta <slug> advice show --year <year>`. The page is
`/dashboard/tax-advice`. When the human answers an open point, rework the figures and publish
again: the audit log keeps the earlier text.
