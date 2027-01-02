# 281.50 Fee-Fiches / 325.50 Relevé (Belcotax)

Native generator for the annual fee-fiches filing (`src/komptine/fiches.py`). The design goal is
to compute the declarable set art. 57 CIR92 asks for from komptine's own ledger, and to produce
the per-beneficiary reconciliation between it and a filed relevé — **not** to reproduce a relevé
filed elsewhere byte for byte. Scope: komptine files from the first income year a company chooses;
an earlier year an accountant filed is a read-only reconciliation reference, never re-filed from
komptine.

## Cash-paid basis, gated on the journal expense leg

Art. 57 CIR92 declares *sommes payées ou attribuées* (cash basis, hors TVA).
komptine derives this from `bank_transactions` (signed amounts: a refund nets
once it says what it reverses, below), but the **nature** of a payment lives on the journal entry:
the non-`55x` leg of the tx's entry is the expense leg, and only fee-nature
accounts qualify (`FEE_ACCOUNT_PREFIXES` 603x and 618x, give or take the
company's own accounts). For the rare mixed-nature
entry the fee-leg portion is used and a warning emitted. Per-beneficiary
totals are floored at €0 — a fiche amount is never negative.

**A fee invoice booked unpaid at a closing date** (`design/year-end.md`) is paid on
the supplier account: its payment has no fee leg, and before `_settled_fees` it was
in neither year's slips. The closing entry says what the invoice was for, the
settlement (`open_item_settlements`) what was paid and when. The payment counts in
the year of the movement that settles it, for the part of the closing entry on fee
accounts, excluding the invoice's own share of VAT, and as a payment linked to its
invoice for the art. 57 al. 3 exemption. A fee invoice closed without a bank
movement is not counted — a set-off or a payment in cash is a payment, a loss is
not, and nothing recorded tells which: the computation names it in its warnings.

**Which accounts are fees.** komptine's rule is the PCMN's
603 « sous-traitances générales », the chart's 615 « sous-traitants » and 618, where
komptine's chart books the fees (`data/pcmn_accounts.csv`: 6180 comptables, 6181
avocats, 6182 consultants, 6183 notaire), without 6185: the directors' remuneration
goes on a 281.20 (art. 57, 2° CIR92), never on a 281.50. It is not 613: komptine's chart and its deductibility tables read
613x as frais de représentation (6131 réception, 6135 hôtels), so a 6131/6135
rule would turn every reception and hotel bill into a fee candidate. A chart
departs from this two ways, and the company records each, exact account codes
(`fiches.FeeAccounts`, read by `fee_accounts(conn)`):

- `fiche_fee_accounts` — accounts the rule does not read as fees and that hold some
  (a chart that books them under 613, say): `komptine company set --fiche-fee-accounts`;
- `fiche_non_fee_accounts` — accounts under 603, 615 or 618 that hold none, such as a
  director's remuneration booked elsewhere than 6185:
  `komptine company set --fiche-non-fee-accounts <code>`.

A fee account the rule already reads as one, or a non-fee one outside those prefixes,
is refused. 6185 stays accepted as a non-fee: books recorded it when the rule still
read it as a fee.

**Excluding VAT.** Cadre 3 of the slip takes amounts excluding VAT (the
administration's « avis aux débiteurs »). Entries are stored gross, so the VAT comes
from the invoices: `_invoice_coverage` reads each payment's allocations and takes out
each invoice's own share of VAT. A payment linked to no invoice shows no VAT and
stands whole. `Fiche.native_totals` keeps what left the bank. A refund is read the same
way, with its sign: linked to a credit note (or to the invoice it reverses), it takes that
document's VAT out and reduces the part invoices cover, since the supply it reverses was
invoiced. A refund linked to no credit note or invoice, settling nothing and paired with no
payment (`komptine bank offset`) says neither which supply it reverses nor of which year: it is
**not netted**, and a warning names it with the two commands that tie it. Netted, it let a refund
of an earlier year's supply cancel an unrelated fee of this one: an invoice of 2024 paid in full
(the matcher then refuses the refund on it, nothing being left to allocate), 500.00 back in 2025
and 600.00 paid without an invoice left 100.00, under the threshold, and no slip. A refund nets
for the amount that is tied, no more: the part its credit notes or invoices are allocated, and the
part paired with a payment of the year it returns (a wash inside one account,
`matching.create_offset`, whose `amount` is what the pair covers). The rest is left out and named:
500.00 paired with a payment of 100.00 netted whole and left 200.00 of 700.00 paid. A part paired
with a payment of an earlier year, or allocated to a credit note or an invoice of an earlier year,
is that year's refund, left out of this year's amounts and named for that year's slip: a 2024
credit note refunded in 2025 cut 600.00 paid in 2025 to 100.00 for a payee outside the
exemption. A pair ties only to a payment the slips count, booked on a fee account: paired with a
movement imported and never booked, 500.00 back cut 600.00 to 100.00 with no warning. The pair
can be made once the earlier year is closed (`design/schema.md`, `bank_transaction_offsets`). A
payee left with refunds alone is listed nowhere but in the warnings. Until January 2027 a
refund kept its VAT and covered nothing: a credit note of 100.00 + 21.00 took 121.00 off the
fees, and for a payee in the EEA took it off the part with no invoice (#77). Under the exemption the invoiced and uninvoiced parts are added up apart: what is reportable is what the payments without an invoice come to, whatever the refunds of invoiced supplies, so a refund of an earlier year's invoice (500.00 back in 2025 on a supply of 2024) never cancels this year's 600.00 paid without one. A refund that reverses documents of earlier years is named in a warning, each year with the part of the refund allocated to its invoices (500.00 over a 2023 invoice and a 2024 one: 200.00 on 2023, 300.00 on 2024), since each year's slip is the one to check. It gives the bank refund, which its invoices were allocated, and its part on fee accounts when the two differ (500.00 refunded, 300.00 of it fees); a credit note booked unpaid and settled later the same way, from the settlement's own amount. The warning about the year's invoices linked to no payment counts them one by one: an invoice of an earlier year that a refund of this one is linked to is not one of the year's, and no longer hides one left unmatched. The summaries show the two parts, never their netted total: a payee under the threshold shows what it was paid without an invoice (249.00, not the -251.00 a 500.00 refund of a 2024 invoice leaves), an exempt payee its invoiced part plus its uninvoiced one, each at least 0. The reconciliation with the filed slips and the Excel récap read the same amounts.

**The exemption is per supply.** Art. 57 al. 3 CIR92 (law of 21 January 2022, for
sums attributed from 2021) exempts the supplies of a taxable person established in
the EEA « pour lesquelles une facture a été délivrée ». So a payment allocated to an
invoice is exempt and the same payee's other payments are not: one invoice no longer
exempts the payee. `Fiche.amount_eur` is what is left, `Fiche.covered_eur` the exempt
part; a payee whose rest is under €250 is listed as dispensed, with the rest named.
An invoice of the year that is linked to no payment exempts nothing, and a warning
says how many there are: the matching (step 05) must be finished before the slips.
`dispense_override` still decides for the whole payee, either way. A payee exempt
from VAT under art. 44 CTVA issues no invoice in principle, so nothing is linked and
its payments are reported; whether an invoice it issues anyway qualifies is not
settled, and the override is there for that call.

Alternatives rejected: P&L-based amounts (accrual, wrong basis for art. 57);
`pnl_by_entity` (excludes non-EUR lines entirely).

## Canonical beneficiary grouping

`merge_entities` re-points references physically, but *unmerged* duplicate
entity rows exist (e.g. a supplier paid via one id while the name-matching row
is another — a single-id query silently drops payments). The compute unions
entities whose names match case-insensitively or whose name equals another
entity's alias (aliases are globally unique, so no alias↔alias case). This is
deliberately conservative and deterministic — no fuzzy matching; anything the
union misses shows up as a separate candidate for a human to merge properly.

## Payment-date FX with graceful degradation

A daily ECB series can be imported into `exchange_rates`
(`komptine fx import-ecb`); a year without one holds only year-end rates. Per
payment: exact tx-date rate
(`payment_date`) → nearest on-or-before within **7 days** (`nearest_prior` —
the normal ECB weekend/holiday case, incl. a 2-day-old prior-year-end rate on
Jan 2) → the fiche-year **year-end** rate (`year_end` — what a year with no
daily series, e.g. one before daily rates were imported, degrades to) → as a last resort a months-stale prior
rate, else the payment is excluded with a loud warning. The staleness window
exists so a March-2024 payment does not silently pick up the *2023* year-end
rate when the intended fallback is the 2024 one. Every fiche carries its
`fx_method` so the basis is transparent in the report and to whoever reviews
it.

## Identity is human-confirmed, never inferred

`fiche_beneficiaries` holds what komptine's schema cannot
express: person/company flag, surname/firstname split, address, Belcotax/ONSS
numeric country code, one clean fiscal ID (entity_vat_numbers can hold several numbers, some unverified),
and the two judgment-call overrides (art. 57 al.3 dispense; 2.060/2.061
routing). `compute_fiches` tolerates the table missing (à la
`load_vat_deductibility_overrides`) — candidates without a complete identity
land in `unresolved` and the writer refuses to emit them.
`seed_beneficiaries_from_belcotax_xml` carries a filed year's confirmed
identities forward, matching by exact case-insensitive name/alias only —
unmatched or ambiguous names are reported, never guessed — and marks rows
`seeded from a filed relevé, confirm`.

## The box follows the nature of the sum

The 281.50 form puts a sum in its box by its nature, whoever is paid (cadre 3 of the
form, and the SPF's « Avis aux débiteurs »): commissions, brokerage and trade rebates
paid to intermediaries → 2.060 (cadre 3a), fees (« honoraires ou vacations ») → 2.061
(cadre 3b). A company's fees go in 2.061 like an individual's.

komptine emits 2.061, the box of fees, which is what the fee accounts it reads hold
(`603x`, `618x`). A beneficiary paid commissions carries `fiche_code_override = '2.060'`
in `fiche_beneficiaries`, the human-confirmed identity layer; the override wins.

**One convention, `all_2061`.** The box never depends on whether the beneficiary is a company
or an individual, so `_code_convention` accepts `all_2061` only. A `code_convention` section saved
as `strict` (companies in 2.060, individuals in 2.061) would file a company's fees in the
commissions box: it is refused for a year whose relevé is not filed, with the way out (save
`all_2061`, give a beneficiary paid commissions its override). A filed year keeps it, so the slips
computed for it stay those it filed.

## Byte-valid Belcotax writer

Belcotax is strict about the file's form: element order is
XSD-significant; UTF-8 no BOM; CRLF; 2-space indent; single-quoted XML
declaration; amounts as unsigned integer cents; optional tags (`f2114`,
`f50_2109`) omitted, never empty; fiches sorted DESC by amount with contiguous
`volgnummer`. Control totals are structural invariants asserted in tests:
per fiche `2064 = 2060+2061+2062+2063`, `2059 = 2×2064`; per declaration
`r8010 = N+2`, `r8011 = N(N+1)/2`, `r8012 = Σ2059`; envelope `r9010 = 3`,
`r9011 = r8010+2`, `r9012 = r8011`, `r9013 = r8012`. The ISO→NIS landcode
table comes from the official ONSS annex of the IY2025 Belcotax brochure:
check a landcode against it before upload.

## Export surface

`komptine export fiches` writes the files, and the Export page offers two year-scoped endpoints
(`api.py`):

* `GET /export/fiches.xml?year` — the deposit XML; 409 with the list of issues while a candidate
  is unresolved or the filer envelope is incomplete, so a partial deposit file is never emitted;
* `GET /export/releve-325-50.xlsx?year` — the 325.50 summary on one sheet
  (`excel.write_releve_325_50_xlsx`); 409 while a candidate is unresolved.

Both files hold the beneficiaries' personal data (home addresses, fiscal IDs) and are open to the
superuser and `user` roles only: `fiscaliste` is refused by the API role matrix and, in-route, by
`_deny_fiches_pii_roles`.
