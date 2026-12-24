# FX Companion — Foreign Suppliers, Multi-Currency Cash, and a Foreign-Currency Loan

**Read this together with [`positions-and-fx.md`](positions-and-fx.md).** That document is the
authoritative model; this one is a practical bridge for a company whose currency exposure is
**pure-fiat monetary** (CHF and JPY in the examples), with no non-monetary holding. It maps three
concrete situations — foreign-currency suppliers, multi-currency accounts with FX conversions,
and a loan in a foreign currency — onto komptine's position register, and lists exactly what to
configure.

The governing rule does not change:

> **Only EUR amounts are summed trivially. Every non-EUR value flows through the position
> register (balance sheet) or its settlement anchor (income statement). Nothing is re-marked at
> the year-end rate by an ambient layer — re-marking happens *only* inside a position, per its
> revaluation rule.**

In one sentence: **a non-EUR balance-sheet account is worth its _position carrying_;
a non-EUR P&L line is worth the _EUR it settled against_.** Everything below is a corollary.

---

## 0. How a fiat-only company differs from one holding a non-monetary currency

A company may hold a non-monetary currency, such as gold (`XAU`). A fiat-only company does not.
That single fact simplifies several choices:

| Concern | With a non-monetary currency (e.g. XAU) | Fiat only (e.g. CHF/JPY) |
|---|---|---|
| `company_info.non_monetary_currencies` | `["XAU"]` | **`[]`** (empty) — CHF and JPY are monetary |
| Realisation routing (close of a position) | non-monetary → **752/652**; monetary → **655/755** | **always 655/755** — every FX result is an *écart de conversion* |
| 752 ↔ 652 net presentation | fires on disposals of the non-monetary currency | never fires (no non-monetary realisations) |
| 655/755 *écart* netting | fires | **the main FX line** |
| Paired positions (`paired_position_id`) | used for an asset held and owed in the same currency | only for such a pair; otherwise unused |
| Revaluation rule of the typical position | LCM / MtM on a holding of the non-monetary currency | monetary cash & loan — see §4 |

Because `non_monetary_currencies` is empty, **`position_realizations()` routes every closure to
755 (gain) / 655 (loss)** — Belgian *écarts de conversion*. 752/652 stay essentially
untouched. Set it explicitly to `[]` so the intent is on record; do not leave it unset.

> **Belgium note.** The company is a Belgian entity, so the same GAAP rule that drives the
> whole model applies: **income and expense are recognised at the rate when the transaction
> occurred, not the closing rate.** This is *why* a foreign expense anchors to its settlement
> instead of being translated at year-end (see `positions-and-fx.md` §"The one EUR valuation").

---

## 1. Suppliers paid in CHF / JPY

A foreign-currency purchase invoice is an ordinary `documents` row with native amounts; the
booking is a gross 2-line entry (bank ↔ expense), both legs tagged `original_currency`. The
expense leg is class 6 — a **non-EUR P&L leg** — so it is valued at its **settlement anchor**.
There are two sub-cases, and they behave very differently.

### 1a. Paid from a **EUR** account (the bank does the conversion)

The cash leg is EUR, so it *is* the settlement anchor. The expense is recognised at **exactly
the EUR debited from the bank account** — the real conversion the bank performed. **No position is
needed**; nothing is non-EUR on the balance sheet. The CHF/JPY figure is just narration on the
line. This is the simplest path: foreign suppliers paid from a EUR account need no
position at all.

```
Dr 6xxx expense   1 200.00 [CHF]      ← non-EUR P&L leg, anchors to ↓
Cr 55xx EUR bank  1 280.00            ← EUR settlement anchor (real rate the bank gave)
```

Stored unbalanced at the raw level (different currencies); `_validate_lines()` skips the balance
check because `original_currency` is set. The expense lands at **1 280.00 EUR**.

### 1b. Paid from a **CHF / JPY** account

Here the cash leg is itself non-EUR, so the **bank account must be covered by a position** (§2),
and the expense anchors to the **EUR carrying movement of that cash position** — i.e. the value
of the foreign cash spent, at that cash pool's carrying rate (weighted-average cost, or
closing rate if the pool is mark-to-market). The difference between the day's spot rate and the
pool's carrying rate does not distort the expense; it surfaces later as a realised *écart de
conversion* (655/755) on the cash position when it is revalued/closed. This keeps the expense at
a clean historical-cost-of-cash basis and isolates the FX effect on the cash itself — exactly
what Belgian GAAP asks.

**Takeaway:** booking a CHF supplier paid from a CHF bank does **not** require
computing a EUR expense by hand. Book it native, ensure the CHF bank has a position, and the
report-time anchor produces the EUR figure. Never post a manual 655/755 line at booking time.

### VAT on foreign suppliers

Foreign suppliers usually carry **no reclaimable Belgian VAT**:

- **Foreign VAT** (any rate that is not Belgian 6/12/21%) is **not reclaimable** — zero the
  `vat_rate`/`vat_amount` on the `document_vat_lines` and fold it into the base. (See
  « Foreign VAT is not reclaimable » in `design/vat.md`.)
- Most cross-border **services** are **reverse-charge / autoliquidation** for the Belgian
  recipient: intra-EU services → grid **88**; other (non-EU, e.g. Switzerland, Japan) reverse charge →
  grid **87**; co-contractor → **45**. Set only `vat_grid_code`; keep `vat_rate=0`,
  `vat_amount=0`. The output/input VAT (grids 55/56/59) is derived at report time.
- Intra-EU **goods** → grid **86**. Non-EU import VAT is handled via the customs/clearing
  document, not the supplier invoice.

So a typical Swiss or Japanese SaaS or subcontractor invoice is **base-only with grid 87 (88 for
an EU supplier), no VAT amount**. An 8.1% Swiss VAT line entered as
reclaimable is wrong.

---

## 2. Multi-currency accounts and FX conversions

### One currency per balance-sheet account

A class 1–5 account is denominated in a **single** currency (`positions-and-fx.md` §"Balance-sheet
accounts have exactly one currency"). A multi-currency IBAN is therefore modelled as **several
GL accounts**, one per currency. komptine's `bank_accounts` table has PK **`(iban, currency)`** —
register the *same IBAN once per currency*, and each registration auto-creates its own 55xx GL
account. So one physical multi-currency account becomes, say:

```
IBAN …1234 / EUR  → 5500  (summed trivially, no position)
IBAN …1234 / CHF  → 5501  (non-EUR → needs a CHF cash position)
IBAN …1234 / JPY  → 5502  (non-EUR → needs a JPY cash position)
```

Every non-EUR sub-account balance **must be covered by a position**, or `balance_sheet()` raises.
Run `coverage_check(conn, as_of_date)` when in doubt — it returns, per (account,
currency), the native journal balance vs the sum of position `remaining_quantity`, flagging any
mismatch > 0.01. That list *is* the worklist of balances that still need a position.

### An FX conversion is a cross-currency entry

Converting CHF→EUR (or CHF→JPY) inside the account is one entry with legs in two currencies,
each tagged `original_currency`, intentionally **unbalanced at the raw storage level** —
`_validate_lines()` skips the balance check for an entry that mixes currencies (one in a single
currency must balance), and the balanced-entry audit excludes entries with
more than one distinct `original_currency`. Example, selling CHF for EUR:

```
Dr 5500 EUR bank  10 650.00            ← EUR proceeds (real rate)
Cr 5501 CHF bank  10 000.00 [CHF]      ← CHF given up
```

The EUR actually received vs the carrying value of the CHF given up is a **realised FX
result**. Because CHF is monetary (not in `non_monetary_currencies`), it crystallises to
**755 (gain) / 655 (loss)** — an *écart de conversion* — through the CHF cash position's
movement at report time. The 655/755 line is **not** posted by hand; it falls out of the
register (`position_pnl_breakdown()` / `position_realizations()`).

**Practical pattern for heavy conversion flow:** treat each currency sub-account as a **single
running position** in that currency (one position per (account, currency)), not one position per
conversion. Drawdowns/inflows add quantity; conversions/outflows consume it. The weighted-average
cost basis then represents the blended EUR cost of the foreign cash on hand, and revaluation +
realisation handle the rest. (Contrast with a *loan* lot model — see §3.)

---

## 3. A loan in a foreign currency

A CHF loan, drawn and then repaid in instalments, whose EUR value also moves with the rate, is a
**monetary position in CHF** sitting on a liability (for the borrower) or receivable (for the lender)
account — e.g. a 17x long-term debt, or a 416/489 current account.
Non-EUR, so it **needs a position**, and its EUR value is its **position carrying**, never a
year-end re-mark by an outside layer.

### Modelling the loan: lots in, closures out

komptine positions are a **lot + closure** register, which fits a loan cleanly:

- **Each drawdown** = open a new position (a lot) for the CHF drawn, `cost_eur` = EUR value at
  the **drawdown-date rate** (the real EUR received/advanced). `currency = CHF`,
  `quantity` = CHF principal of that draw.
- **Each repayment** = a `position_closures` row consuming `quantity_consumed` CHF, against the
  open lots (weighted-average cost). The closure's `consideration − carrying` is the realised FX
  on the repaid slice → monetary → **655/755**.
- **`remaining_quantity`** across open lots = CHF principal still outstanding; `coverage_check`
  reconciles it to the GL balance of the loan account.

This is exactly the partial-closure mechanism in `positions-and-fx.md` §"Partial closures" —
a loan is a position opened at each drawdown and closed in slices.

> Where a single perpetual position is easier to reason about, run
> **one running position** (like the cash pools in §2) whose quantity goes up on draw and
> down on repay. Either is valid; the lot model gives per-draw cost tracking, the running
> model a blended rate. Pick one **per position group** and apply it consistently
> across years (Belgian GAAP consistency).

### Interest accrues in CHF too

Interest on a CHF loan is a **non-EUR P&L leg** (650/651 charges or 751 income) → anchored to its
settlement (the EUR paid, or the CHF-cash carrying movement if paid from a CHF account, per §1).
If interest is **capitalised** onto the principal rather than paid, it **increases the CHF
quantity** of the loan position (a new lot or an addition), and its EUR cost is the rate at
capitalisation date. Don't translate accrued interest at the closing rate — anchor it.

### Both books (if the other party also runs komptine)

If the other party runs komptine too, the loan should **mirror** across the two books. komptine's
intercompany reconciliation (`intercompany.py`) verifies symmetry of balances and bookings via
`intercompany_account_mappings` (`mapping_type` ∈ {cc, interest, **balance**, pnl}); a loan
principal pair is `balance`, the interest pair is `interest`. Note the mirror config is
**single-sourced in the canonical DB** and oriented to each side — read `design/intercompany.md`
before wiring this. Both sides must hold the **same CHF quantity** with opposite sign; their EUR
carryings will differ only if they (wrongly) use different rates — so seed shared rates (§5).

If the other party is **not** on komptine, skip the reconciliation entirely; just keep the
position and its closures accurate on the company's side.

---

## 4. Choosing the revaluation rule (monetary items)

Per-position-group choice (`positions.revaluation_rule`): `frozen`, `impairment_only`,
`mark_to_market`. For **monetary** CHF/JPY cash and loans:

- **`mark_to_market`** — translate the outstanding balance at the closing rate, recognising both
  gains and losses through 655/755. This is the cleanest match for *monetary translation at the
  closing rate* and is usually right for cash and for loan balances.
- **`impairment_only`** (LCM) — recognise unfavourable moves, reverse only up to cost. Closer to
  strict Belgian **prudence**, which keeps *latent exchange gains* off the result. Belgian
  GAAP traditionally defers unrealised exchange **gains** on monetary items (latent, via 4950/4951)
  while recognising unrealised **losses** — `impairment_only` approximates the asset-side of that;
  the symmetric treatment is `mark_to_market`. **This is an accounting-policy call for the company's
  accountant, not a code default** — surface both options, don't silently pick one. The CNC's
  opinion 152/1 recommends the deferral and tolerates taking every difference to the result as a
  permanent policy, on condition that the valuation rules say so: write it in the annex text
  (`komptine bnb set-text`), whichever is chosen.
- **`frozen`** — only for genuinely fixed historical-cost items; wrong for a loan or live cash.

Whatever the choice, make it **per group and apply it consistently across years**. Document the
choice (a short note in the company's `decisions.md`) so the close is reproducible.

---

## 5. Setup checklist

1. **`company_info.non_monetary_currencies = []`** — set it explicitly (empty JSON list). CHF and
   JPY are monetary; every realisation then routes to 655/755.
2. **Seed exchange rates for CHF *and* JPY.** `seed_known_year_end_rates()` seeds only
   **EUR→USD** (ECB) and its derived USD→EUR. **Add CHF and JPY**: store source
   **EUR→CHF** and **EUR→JPY** (ECB reference) per year-end `rate_date`, and the **derived
   `CHF→EUR`** and **`JPY→EUR`** rates, because `_load_rates()` resolves via `from_currency → EUR`. Missing rates raise `MissingRateError` and halt the report
   (by design — better than wrong numbers). Extend the seeding function; don't hand-insert ad hoc.
3. **Register each currency sub-account**: one `bank_accounts` row per `(iban, currency)`. Each
   auto-creates its 55xx GL account. EUR sub-accounts need no position.
4. **Tag every non-EUR journal line** with `original_currency` (+ `original_amount` = the native
   debit/credit). `book_bank_transaction()` propagates it from the bank tx currency; **manual OD
   entries must set it explicitly.** An untagged line on a non-EUR account is a data bug.
5. **Open a position for every non-EUR B/S balance**: each CHF/JPY cash sub-account, the CHF loan
   (a lot per drawdown, or one running position). `create_position()` checks that the linked entry's
   lines targeting the account carry the position's currency — so it cannot cover an untagged
   (silently-EUR) balance.
6. **Pick a revaluation rule per group** (§4) and record the choice.
7. **Run the gates after booking a period:**
   - `coverage_check(conn, as_of_date)` → must be empty (no uncovered non-EUR balance).
   - `balance_sheet()` → must not raise.
   - Result-before-tax should be invariant to the per-account FX split (the total non-EUR
     contribution is fixed at `Δ(net_position_carrying) − funding_into_positions`); only the
     655/755 vs anchor *distribution* changes.
8. **EUR positions are a no-op** — don't create them; they would double-count and are skipped by
   the valuation layer anyway.

---

## 6. Quick decision tree

```
Foreign-currency event?
├─ Supplier invoice
│   ├─ paid from EUR account  → expense anchors to the EUR cash leg. No position. (§1a)
│   └─ paid from CHF/JPY acct  → CHF/JPY bank needs a position; expense anchors to its
│                                carrying movement. VAT usually reverse-charge (87/88). (§1b)
├─ FX conversion in a multi-ccy account
│   → cross-currency entry, both legs tagged; realised FX → 655/755 via the cash position. (§2)
├─ Loan drawdown (CHF)
│   → open position lot, cost_eur at drawdown rate. (§3)
├─ Loan repayment (CHF)
│   → position_closures slice; realised FX (consid − carrying) → 655/755. (§3)
└─ Year-end
    → positions revalue per their rule; coverage_check + balance_sheet must pass. (§5)
```

**Never** post a 655/755/752/652 line by hand at booking time, **never** translate a foreign
expense or accrued interest at the closing rate, and **never** leave a non-EUR balance-sheet
account without a position. The register does the EUR valuation; the books carry native facts,
with the positions in sync with the GL.
