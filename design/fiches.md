# 281.50 Fee-Fiches / 325.50 Relevé (Belcotax)

Native generator for the annual fee-fiches filing (`src/komptine/fiches.py`). The design goal is
to compute the declarable set art. 57 CIR92 asks for from komptine's own ledger, and to produce
the per-beneficiary reconciliation between it and a filed relevé — **not** to reproduce a relevé
filed elsewhere byte for byte. Scope: komptine files from the first income year a company chooses;
an earlier year an accountant filed is a read-only reconciliation reference, never re-filed from
komptine.

## Cash-paid basis, gated on the journal expense leg

Art. 57 CIR92 declares *sommes payées ou attribuées* (cash basis, hors TVA).
komptine derives this from `bank_transactions` (signed amounts net refunds
automatically), but the **nature** of a payment lives on the journal entry:
the non-`55x` leg of the tx's entry is the expense leg, and only fee-nature
accounts qualify (`FEE_ACCOUNT_PREFIXES` 603x and 618x, give or take the
company's own accounts). For the rare mixed-nature
entry the fee-leg portion is used and a warning emitted. Per-beneficiary
totals are floored at €0 — a fiche amount is never negative.

**Which accounts are fees.** komptine's rule is the PCMN's
603 « sous-traitances générales » and 618, where komptine's chart books the fees
(`data/pcmn_accounts.csv`: 6180 comptables, 6181 avocats, 6182 consultants,
6183 notaire). It is not 613: komptine's chart and its deductibility tables read
613x as frais de représentation (6131 réception, 6135 hôtels), so a 6131/6135
rule would turn every reception and hotel bill into a fee candidate. A chart
departs from this two ways, and the company records each, exact account codes
(`fiches.FeeAccounts`, read by `fee_accounts(conn)`):

- `fiche_fee_accounts` — accounts outside 603 and 618 that hold fees (a chart
  that books them under 613, say): `komptine company set --fiche-fee-accounts`;
- `fiche_non_fee_accounts` — accounts under 603 or 618 that hold none, the
  director's remuneration above all (`6185` in komptine's chart), which goes on a
  281.20, not a 281.50: `komptine company set --fiche-non-fee-accounts 6185`.

Each code must change the rule (a fee account under 603/618, or a non-fee one
outside them, is refused).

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
