# BNB XBRL Filing Design Decisions

Design decisions related to exporting annual accounts in XBRL format for filing with the Belgian National Bank (BNB).

## BNB XBRL filing

**Context:** Belgian companies must file annual accounts with the BNB (National Bank) in XBRL format. The BNB CBSO taxonomy (v26.0) defines the structure. komptine exports an XBRL instance document that can be uploaded to the BNB filing portal.

**Decision — Dimensional model, not named elements:** The BNB taxonomy uses a dimensional XBRL model. Facts are generic metric elements (`met:am1` for positive monetary, `met:am2` for signed monetary, `met:str2` for strings, etc.). Each fact points to a context that defines the entity, period, and a set of dimension members (e.g. `bas:m2`, `prd:m1`, `part:m1`). This is fundamentally different from US GAAP–style XBRL where each concept has its own named element (e.g. `us-gaap:Assets`). The BNB approach means there are no `pfs:` named elements — rubric codes like "21/28" map to specific dimension combinations, not to named XML elements.

**Decision — Hard-coded rubric→dimension mapping:** The mapping from BNB rubric codes to their XBRL dimension combinations is extracted from the taxonomy rendering files (`*-rend.xml`) and cross-referenced with definition linkbases (`*-definition.xml`). This mapping is stored as Python dict literals in `bnb.py`, pinned to taxonomy v26.0. A taxonomy version change requires updating these dicts.

**Decision — XBRL via stdlib xml.etree:** The XBRL output is generated using Python's built-in `xml.etree.ElementTree`. No external XBRL library is needed — the BNB XBRL format is structurally regular XML with contexts, units, and fact elements. The output is validated by structure (well-formed XML, matching dimensions) rather than by an XBRL validator.

**Decision — Manual section data in JSON blobs:** Non-computable sections (identification, directors, off-balance sheet items, valuation rules, etc.) are stored in the `bnb_filing_data` table as JSON per section per year. This avoids creating many small tables for data that's only used once per year for filing. The Export page exposes entry forms for these sections.

**Decision — Single source of truth: balance_sheet() and profit_and_loss():** The XBRL export calls the same `balance_sheet()` and `profit_and_loss()` functions that render the website reports. It does NOT re-aggregate from raw `trial_balance()`. The raw trial balance misses read-time adjustments (depreciation via `accumulated_by_account()`, position carrying values via `all_position_carrying()`, P&L→equity carry, VAT expansion). Re-deriving these adjustments in `bnb.py` would duplicate the logic of `reports.py` and drift from it. Using the report functions directly guarantees the XBRL matches what users see.

**Decision — Micro (MIC-kap) as default, abridged (VKT-kap) available:** Both micro (`m07-a.xsd`) and abridged (`m01-a.xsd`) schemas are supported, selected via `schema` parameter (default: `"micro"`). Micro companies (art. 1:25 WVV: exceed at most 1 of turnover ≤ €900k, BS total ≤ €450k, employees ≤ 10; €700k and €350k for a financial year that started before 1 January 2024, law of 28 March 2024) use MIC-kap. The shared sections (BS, P&L, FA movements, appropriation) use identical dimension codes between models — confirmed by diffing taxonomy rendering files. Abridged-only sections (6.2 capital state, 6.3 debts maturity, 6.4 results detail, 6.6 related enterprises, 6.7 consolidation declaration) are excluded from computation and emission when `schema="micro"`. The export page UI has a toggle to switch between schemas; download links, section forms, and filing status table all adapt accordingly.

**Decision — kap/app legal form support:** A `legal_form` parameter (`"kap"` or `"app"`, default `"kap"`) is orthogonal to the `schema` parameter. This gives four model combinations: MIC-kap (m07), MIC-app (m87), VKT-kap (m01), VKT-app (m81). The app variant (SRL/BV sans capital) differs from kap only in the passiva section (s.03.02): three dimension members (`bas:m39` for capital, `bas:m40` for share premium, `bas:m41` for outside-capital) are absent, and the corresponding rubrics (10, 100, 101, 11, 1100/10, 1109/19) are excluded from aggregation, dimension mapping, and display. The app parent rubric 10/11 (Apport) is 110 (disponible) + 111 (indisponible), read from the PCMN's class 11 (see «Class 11 apport follows the PCMN» below). All other sections are identical between kap and app.

**Trade-off — Hard-coded dimension mapping:** The mapping is brittle to taxonomy changes. However, the BNB taxonomy changes infrequently (~2 years between major versions), and the mapping is small enough to verify manually. Parsing the taxonomy at runtime would add complexity and a dependency on taxonomy files being available at export time.

**Rule:** Never re-derive BS or P&L figures from raw trial balance data. Always use `balance_sheet()` and `profit_and_loss()` — they are the single source of truth for all financial reporting, including XBRL export.

## BNB section emission pattern — `_emit_section` and `sections.get()`

**Context:** XBRL and iXBRL generation in `bnb.py` iterate over section dicts to emit facts. Sections are keyed by string (e.g. `"3.1"`, `"6.3"`, `"12"`). Not all sections exist in every dataset — semi-auto sections (directors, bilan social, related enterprises) are only present when the user has entered filing data.

**Decision:** `_emit_section()` is the single pattern for emitting numeric XBRL facts from a flat `{rubric_code: value}` dict. It takes a section dict, a dimension map (`_*_DIMS`), a default period member, and a part member. Zero values are skipped. For sections that may be absent, callers use `sections.get("key", {})` — an empty dict produces no facts, which is correct (sans objet).

**Why `.get()` not `["key"]`:** The "Fail loud" principle (direct subscript for required keys) applies to financial data where absence is a bug. Section dicts are different — a missing section means the user didn't fill it in, which is a valid state (sans objet). Using `.get("12", {})` avoids crashing when the data lack that section. This is not a silent fallback hiding a bug; it's an intentional empty-is-valid semantic.

**Decision — Composite keys for multi-column sections:** Multi-column tables (e.g. the bilan social's full-time / part-time / FTE columns) are stored as flat keys with suffixes: `"105_ft"`, `"105_pt"`, `"105_fte"` — plus `"_prior"` suffixes where a prior column exists. This keeps section dicts flat. The bilan social itself does not go through `_emit_section()` — see "Bilan social — the taxonomy-verified cell map" below.

**Rule:** New semi-auto sections must use `sections.get()` in both `write_xbrl()` and `write_ixbrl()`. Reserve direct subscript (`sections["key"]`) for auto-computed sections (BS, P&L, fixed assets) where absence is genuinely a bug.

## Turnover disclosure — confidential gross-margin fold vs. explicit 70 / 60/61

**Context:** The BNB micro (m07) and abridged (VKT) income statements let a small
company either **fold** turnover (rubric 70, `bas:m53`) and cost of sales
(60/61, `bas:m119`) into the confidential gross margin (9900 Brutomarge,
`bas:m118`), or **disclose** the two rubrics explicitly — exactly as the schéma
complet always does. This is a **per-filing editorial choice, not a property of
the model**: two micro filers in the *same* m07 taxonomy can diverge — one
discloses 70 + 60/61, another folds them. Excluding 70/60/61 for **every** filing
would silently break the byte-reproduction of any deposit that disclosed them (a
fresh export would drop exactly those two facts).

**Decision:** Turnover disclosure is a per-year flag stored in `bnb_filing_data`
section `pnl_disclosure` (`{"disclose_turnover": bool}`), **defaulting to fold**.
`compute_annual_accounts` reads it into `data["pnl_disclose_turnover"]`;
`write_xbrl` folds `{"70","60/61"}` unless the flag is set, and
**`write_ixbrl` applies the identical fold** to the rendered P&L table, so the
human-readable export never prints (or inline-tags) the confidential turnover and
cost-of-sales rows a folded deposit omits. `_emit_section` skips the zero prior year, so only the current-year turnover discloses
when non-zero. The rubrics are always **computed** — folding is purely an
emission choice, never a data change, so enabling it needs **no corrective
journal**: with the disclosing year flagged, a fresh export is **byte-for-byte
identical** to the deposited file.

**Filed-lock-exempt writer:** `save_pnl_disclosure` / `clear_pnl_disclosure`
deliberately skip `check_bnb_not_filed` (mirroring `save_enrolled_tax`) — the flag
makes komptine *reproduce* a deposited filing, so it must stay settable on a filed
year; the generic `save_filing_data` **refuses** the `pnl_disclosure` section and
routes to the dedicated writer. CLI: `komptine bnb set-turnover-disclosure --year Y
[--disclose/--no-disclose] [--clear]`.

## CBSO vs PFS taxonomy — two different XBRL worlds

**Context:** accounts filed before the CBSO taxonomy use the older PFS (Plan Financier Standardisé) taxonomy (`pfs-mic-2021-01-01.xsd`), which is a named-element model — each concept has its own XML element (e.g. `AccruedChargesDeferredIncome`, `Capital`, `GainLossPeriod`). komptine uses the current CBSO taxonomy v26.0, which is a dimensional model (`met:am1` + dimension members). These are structurally incompatible: you cannot diff facts between a PFS filing and a CBSO filing at the element level. Both represent the same financial data but in completely different XBRL structures.

**Implication:** When validating komptine's XBRL output against historical filings, compare **financial totals** (BS total, P&L result, equity), not XBRL structure. The only definitive structural validation is the BNB filing portal's own validator.

## Reading a filed CBSO instance back — the emission tables, inverted (`bnb_import`)

**Context:** A company that arrives in komptine with last year's accounts filed elsewhere needs three things from that filing: last year's figures as this year's comparatives (`prior_override`), the filing identity (office, court, deed dates, directors, annex texts) and an opening balance. Every filing since the 2022 taxonomy is dimensional; reading it spares typing the comparatives by hand and rebuilding the opening rubric by rubric.

**Decision — invert komptine's own emission, never a second mapping:** `bnb_import._numeric_index` builds `(part, dimension set) → [(section, rubric)]` from the very tables `write_xbrl` emits from (`_BS_ASSETS_DIMS`, `_BS_PASSIVA_DIMS[_APP]`, `_PNL_DIMS`, `_APPROP_DIMS`, `_FA_*_DIMS`, the notes tables, `_CAPITAL_DIMS`, `_BS11_CELLS`), resolving the part exactly as the emitter does (`_PART_OVERRIDES`, then the rubric's own `part`, then the table's). A reading therefore cannot drift from komptine's writing: the tests round-trip all four models through `write_xbrl`.

- **Prefixes are the producer's:** members are canonicalised by the last segment of their namespace URI (`…/dict/dom/bas` → `bas`), so an instance binding the domains to `b:`, `d-bas:` … reads the same. Enumeration values (`lgf:m610`, `cct:m31`, `pcd:m1000`, `cty:mBE`, `atc:m001`) are turned into what komptine stores (the legal form's code `m610` — see « The yearly identity » below —, the court label, `1000`, `BE`, `m001`); court labels are embedded from taxonomy 26.0 (`COURT_LABELS`, fr/nl). A director's function in either language maps back onto komptine's slug (`_DIRECTOR_FUNCTION_ALIASES`); an unknown one is kept verbatim.
- **Period:** `prd:m1` → column N, `prd:m2` → N-1 — except the fixed-asset notes' `…P` rubrics (8059P, 8199P, 8395P, 8455P …), last year's closing as a rubric of column N. `8455P` shares every dimension with `8455` but the period, so the period decides.
- **Nothing silently dropped:** a fact komptine cannot place goes to `FiledAccounts.unmatched`, which the CLI prints — a fact whose `contextRef` names no context included. The deposit's own answers (prior-year amounts identical, corrective deposit, liquidation, accountant's verification) describe that deposit, not the company: known and skipped (`_DECLARATION_FACTS`).
- **Only directors are directors:** a natural person (typed `afnp`/`annp`) is read into the directors only when the fact carries `psn:m12`; another person (the accountant of the 2.2 mission is `psn:m16`) is listed in `unmatched`.
- **Only a text is a text:** the annex pages 6.5/6.6 are read on `met:str1` alone. A page filed as a document (`met:bsb1`, base64) is listed, never stored as the valuation text and re-emitted as `met:str1`: the rules are then typed with `komptine bnb set-text`.
- **Euro only, XML only:** a monetary fact (`met:am*`) whose unit is not `iso4217:EUR` (resolved through the instance's own prefixes), or names a unit the file does not define, refuses the file: USD amounts must never be read as euros. A file that is not well-formed XML (a truncated download) is refused with a message, never a raw `ParseError`.
- `parse_filed_xbrl` dispatches here when the instance has no pfs namespace (`bnb.pfs_namespace`). It is a reader: the comparatives are recorded by `import_prior_xbrl` (CLI) or `import_prior_comparatives` (the export page's upload), both through the checks below.

**Decision — one set of refusals, `check_filing`:** `bnb import-prior`, the export page's upload and `opening draft` refuse the same files: a balance sheet not read whole (both totals 20/58 and 10/49 present and equal — a partial or empty `prior_override` would be treated as complete), another enterprise number, a model whose kap/app differs from `company_info.legal_form` (`bnb.company_model`), an exercise other than the one expected (the upload: the page's year − 1), and a filed exercise or the next one BNB-filed in komptine. The old pfs format (upload only) goes through the same enterprise, exercise and totals checks; it names no model.

**Decision — the audited writer, `import_prior_xbrl` (CLI `komptine bnb import-prior`):** for a filing of exercise Y it writes Y+1's `prior_override` and Y's `identification`, `2.1`, `valuation`, `other_info` as filed — Y+1 inherits identity and directors through the carry-forward loaders, with the annual `approval_date` stripped as always. The `prior_override` row is `FiledAccounts.prior_override()`: the filing's column N of **every** section the Y+1 deposit prints again as N-1 (`assets`, `passiva`, `pnl`, `approp`, `results`, `csa`, `social`) and of the fixed-asset notes (`6.1.1`–`6.1.3`), each present (empty when the filing has none), plus `source_year`, `format`, `enterprise_number`, `schema`, `legal_form`, `source_file` and `recorded` — the sections this import wrote. The identification keeps no name (the company's settings hold it; the import fills `company_info.name` when empty, through `set_company`, and otherwise only notes a difference). Y+1's `valuation` is seeded from the filing **only when Y+1 has none** (valuation rules carry over unless the board changes them; never an overwrite of the year's own text). Refused: `check_filing`; a later BNB-filed year that inherits Y's identification or directors (`bnb_identity.refuse_change_inherited_by_filed_year`); sections already recorded unless `replace`. **With `replace` the result is the new filing's alone**: a section the previous import recorded (`recorded`, or for a row without that list its audit rows, which name the file) and the new filing lacks is removed, audited with what it held; Y+1's valuation follows the new filing while it is still the text the previous import copied (equal to the Y text it superseded), and stays when edited since. `dry_run` runs every check and lists the writes, the overwrites and the removals. One `log_audit` per section; the caller commits. `import_prior_comparatives` is the export page's upload — the comparatives only, replacing, audited with the signed-in user — and `clear_prior_override` its « effacer » button (audited, refused on a BNB-filed year).

**Decision — the next deposit prints the filed N-1 column, and only then says so:** `compute_annual_accounts` takes Y+1's N-1 appropriation, CSA note and (for an abridged filing) 6.4 results note from the recorded filing — re-deriving the appropriation as 14P = 14 − 9905 would lose the filing's allocation, and no import writes the Y sections the notes would come from — and the social balance's N-1 totals (1003/1013/1023) too, when the deposit carries a social balance (a value typed beside them that differs is reported, the filing's is used). The fixed-asset notes' `…P` rubrics stay the register's (they must foot with the year's movements) and are **compared** with the filing's closing: a difference is a warning, not a gap. `prior_year_identical` — the identification's **dcl:m1** « Les montants relatifs à l'exercice précédent sont-ils identiques à ceux publiés antérieurement ? » — is true for an imported column only when `prior_override_gaps` finds nothing: comparatives imported from the pfs format lack sections; the gap is named in the warnings, in `bnb_identification_status` and in the `write_xbrl` guard (re-import with `--replace`), so such a year is not exported claiming identity. komptine's own N-1 (`ensure_prior_override`, no `source_file`) and every BNB-filed year are declared identical.

**dcl:m39 is the liquidation question, not the comparatives':** the labels of `sect/s.01.00.1` (taxonomies 23.0, 25.0, 26.0 alike) are dcl:m1 « montants … identiques à ceux publiés antérieurement ? », dcl:m2 « dépôt rectificatif ? », dcl:m39 « société en liquidation ? ». Writing `not prior_year_identical` on dcl:m39 would declare a company in liquidation because its comparatives differ. `_identification_declarations` answers dcl:m1 from `prior_year_identical`, dcl:m2 and dcl:m39 "no"; a first exercise has dcl:m1 "yes" and no dcl:m39.

**Decision — the opening's rubric 14 is the filed one; a difference is warned, never blocked:** with imported comparatives Y+1 opens on the filed 14 (14P), and the rubric-14 override absorbs any difference with the books into 450/3. When the books' opening (their 14x balance on 1 January, the OUV entry included) states another 14, the accounts carry a warning (the export page lists the warnings of `compute_annual_accounts` above its download buttons) naming both amounts and what 450/3 shows instead of what it would show — the figures do not move and the export is not blocked: a deposited year is never restated, and a difference with it is corrected in an open year (a BNB-filed year is never warned). `opening draft` lists it among the assumptions (whatever replaces the draft — an accountant's closing balance — must state the filed 14), and playbook 02 checks it.

**Decision — the opening draft, `opening_draft` (CLI `komptine opening draft`):** per side, `_explain` walks from the root total (`20/58`, `10/49`) down to the most detailed rubrics the filing gives — a sum's components, else the narrower prefix rubrics — and books any residual on the prefix rubric itself (a sum rubric whose details do not add up raises). Each posted rubric takes the first `_DEFAULT_ACCOUNTS` candidate that, under komptine's own `_aggregate_bs_rows`, lands on it and on no other posted rubric outside its ancestors; the whole draft is then re-aggregated and compared with every filed rubric, and must balance. The candidate order covers both apport tables: `1109` lands on an SRL's 110 (110x/111x), `100` on an NV's capital. A loss on 14 is a debit on 141; uncalled capital (101, filed positive and subtracted) a debit on 101. Rubric 42 (the part of long-term debts due within the year) goes on 423, credit institutions, the usual case of a small company, and is an assumption to confirm: the PCMN reserves 420 for subordinated loans. Fixed assets go in at net book value per rubric, and the note's gross value / accumulated depreciation become an assumption, like every lump sum `_RUBRIC_NOTES` names. `missing_accounts` lists the draft's accounts the chart lacks, each with its nearest existing parent (which ones depends on the chart, which grows), so `opening load` never fails halfway.

**Limits:** rubric level only — an accountant's closing trial balance beats the draft and should replace it. The stale-649 warning of `compute_annual_accounts` assumes a komptine-derived `prior_override`; an imported abridged filing with genuine restructuring costs capitalised (649 ≠ 0) would trip it. The social balance's joint committees (typed `open` rows) are reported, not imported. A komptine-derived `prior_override` (`ensure_prior_override`) back-computes the N-1 14P as 14 − 9905: its years are deposited from the books, and their deposits must regenerate unchanged.

## The yearly identity: one legal-form list, the company's own name and numbers, filed years kept

**Context:** the CLI writers of `bnb_identity` and the export page's forms write the same sections, so they share one list of legal forms, one validation and one source for the name and the numbers. With two lists, a dashboard save would rewrite a form the page does not know to its first option, and a pre-CSA name would emit a member (lgf:m015) that list2 does not hold and Arelle rejects.

**Decision — one list, `bnb.LEGAL_FORMS`:** the CSA forms komptine's company models cover — SA/NV (m014) and SE (m027) with capital; SRL/BV (m610), SC/CV (m706), SNC/VOF (m011), SComm/CommV (m612) without — each with its lgf-enum:list2 member, its model and its fr/nl/en names. `resolve_legal_form` reads what a person types (abbreviation or full name, any of the three languages, or the code) and komptine stores the **code**. A pre-CSA SPRL/BVBA (and SCS) is recorded as the form the CSA converted it into by law (SRL/BV, SComm): its own member m015 is list1-only. The SCA, the SCRL and associations are refused with the reason. The writers refuse a form outside the company's model (`bnb.company_model`): lgf:m014 has no place in an MIC-app deposit. The emitters also read a value stored as a spelling (`legal_form_code`), and show a code as its abbreviation in the filing language and a spelling as recorded (`legal_form_label`), so a deposit already made regenerates unchanged; an open year whose recorded form is outside the model is warned.

**Decision — the forms save what they show:** the export page's identification and directors forms go through `bnb_identity.replace_identification` / `set_directors` (validated, audited with the signed-in user, 400 + the reason on a refusal). They show what the year uses (its own section or the inherited one); the legal-form select offers `LEGAL_FORMS` for the company's model plus the recorded value when it is something else, and the function select the recorded text when it is no slug: a value left as recorded is saved back as recorded, a changed one is validated. A director row may be incomplete there (the readiness check names what the deposit needs); the CLI's `add_director` asks every required field.

**Decision — the name and the numbers come from the company's settings:** the yearly identification keeps no copy: `update_identification` refuses `name` and `enterprise_number` (`komptine company set`), `bnb identity set` has no such options, a write drops a copy the row holds, and `compute_annual_accounts` takes the name from `company_info` for every open year — a different copy in an identification is reported, never wins. A BNB-filed year keeps what it was deposited with. An existing row is read, never rewritten behind the company's back.

**Decision — a filed year never changes through an earlier one:** a BNB-filed year with no identification or directors of its own shows the ones it inherits, so `bnb_identity` (and the import) refuse a write to an earlier year that would change what a later BNB-filed year inherits (the approval date, never inherited, stays writable).

**Decision — dates mean something:** the general meeting's approval date is after the exercise end (`bnb.exercise_window`) and never after today: the deposit's XBRL needs the date, so it waits for the meeting, while the iXBRL, which needs none, shows the accounts for it, and doctor does not hold step 07 open on the date; a director whose mandate does not cover the exercise is refused for that year, and an inherited list drops the mandates that do not cover the year inheriting it (`bnb.mandate_covers`) — a BNB-filed year keeps its list as deposited. An annex text is cleared with `bnb_identity.clear_annex_text` (`komptine bnb set-text --clear`, audited with the text it held; `bnb.delete_filing_data` refuses a BNB-filed year).

## Taxonomy model file naming — `-a` / `-f` / `-o` are not languages

**Context:** Each BNB model (e.g. m07 for micro, m01 for abridged) has three XSD variants: `-a`, `-f`, `-o`. These are **not** language variants.

| Suffix | Meaning | Sections included |
|--------|---------|-------------------|
| `-a` | Abbreviated filing | Sections 1–6 only (accounts + notes) |
| `-f` | Full filing | Sections 1–16 (accounts + notes + bilan social + other) |
| `-o` | Other documents only | Sections 7–16 (no accounts) |

komptine uses `-a` (abbreviated) for the standard annual accounts filing, and `-f` (full) when the data carry a bilan social or a conflict-of-interests text (`_needs_full_entry_point`, below): only the `-f` entry points import those sections.

**Rule:** Language (NL/FR) does NOT affect the schema reference. The XSD is identical for both languages. Language only affects: (1) string fact content (company name, valuation rules text), (2) iXBRL presentation labels. The `lang` parameter controls rendering, not schema selection.

## Taxonomy model codes — full mapping

**Context:** The CBSO v26.0 taxonomy has model directories (m01, m02, m04, m05, m07, m08, m81, m82, m87, m90) that map to BNB filing models. The mapping is **not** sequential by entity type — company sans-capital models are in the m8x range, not m08.

| | SA/NV (avec capital) | SRL/BV (sans capital) | ASBL/Fondation |
|---|---|---|---|
| **Complete** | m02 (C-cap) | m82 (C-app) | m05 |
| **Abridged** | m01 (A-cap) | m81 (A-app) | m04 |
| **Micro** | m07 (M-cap) | m87 (M-app) | m08 |

Other models: m90 = Country-by-Country Report (CbCR), m100/m101 = contact/producer metadata.

Section XSD files have letter suffixes identifying which models they belong to:

| Letter | Entity type |
|---|---|
| a | Complete kap (SA/NV) |
| b | Complete app (SRL/BV) |
| c | Abridged kap (SA/NV) |
| d | Abridged app (SRL/BV) |
| e | Micro kap (SA/NV) |
| f | Micro app (SRL/BV) |
| g | Complete associations |
| h | Abridged associations |
| i | Micro associations |

**Key finding — kap vs app micro diff is minimal:** Diffing m07-a.xsd (MIC-kap) against m87-a.xsd (MIC-app) shows only **two sections differ**: passiva `s.03.02.0.e` → `s.03.02.0.f` (equity structure: capital-based vs contribution-based) and own shares `s.06.02.0.e` → `s.06.02.0.f`. All other sections — activa, P&L, appropriation, FA movements, off-balance sheet, valuation rules, other info — are identical (shared suffix patterns like `ef`, `cdef`, `cdefhi`).

**Trap — m08 is NOT SRL/BV:** m08 is the micro model for **associations/foundations**, not for sociétés sans capital. It only has `-f` (full), uses different section variants (suffix `i`), and has a fundamentally different structure. The SRL/BV micro model is m87.

## Micro vs abridged — taxonomy section mapping

**Context:** The CBSO v26.0 taxonomy uses section numbers (s.06.01, s.06.02, etc.) that map to **different content** depending on the model size (complete/abridged/micro). Within the same size tier, kap and app variants share most sections — only equity-related sections differ.

| Taxonomy section | Abridged (c/d) | Micro (e/f) |
|------------------|----------------|-------------|
| s.06.01 | FA movements | FA movements (same) |
| s.06.02 | État du capital (own shares) | Actions propres (simpler) |
| s.06.03 | État des dettes (maturity) | Droits & engagements hors bilan |
| s.06.04 | Résultats (FTE, fin. detail) | Relations avec administrateurs |
| s.06.05 | Droits hors bilan | Règles d'évaluation |
| s.06.06 | Relations entreprises liées | Autres informations |
| s.06.07–09 | Consolidation, valuation rules, other info | *(not in micro)* |

**Key finding:** For shared sections (BS activa, P&L, FA movements, appropriation), the **dimension codes are identical** across micro/abridged and across kap/app — confirmed by diffing the taxonomy rendering XML files. This means the `_*_DIMS` mapping dicts work for all four company model variants without duplication. The only differences are: (1) which sections are included/excluded (size tier), and (2) the equity sub-structure (kap vs app).

**Rule:** When adding new section support, always check both the micro and abridged taxonomy rendering files. Shared sections reuse the same dimensions; model-specific sections have their own dimension maps. The section letter suffix in the XSD filename tells you which models it applies to.


## Identification completeness guard + carry-forward auto-fill

**Context:** `compute_annual_accounts` builds the `identification` dict from EMPTY-STRING defaults, then `.update()`s it from the `identification` filing-data section; `write_xbrl` then emits each identity fact only `if ident.get("field")`. An empty street / street number / postal code / city / court / deposit date therefore produces NO fact at all — a structurally valid but *incomplete* XBRL that Arelle rejects for missing mandatory identification (and, per director, missing rue/numéro). Separately, the address / court / directors are stable year-over-year: a new year should not start from blank sections.

**Decision — Fail-closed guard in `write_xbrl`:** `write_xbrl(..., allow_incomplete=False)` (default) validates the identification section (`REQUIRED_IDENTIFICATION_FIELDS`), the directors (`REQUIRED_DIRECTOR_FIELDS`, ≥1 director), and — for a non-first fiscal year — that the prior figures are present, raising `exceptions.ValidationError` with the full missing-field list before writing anything. The empty-string omission is a loud error, not a silent gap. `allow_incomplete=True` restores emit-whatever's-there (used only by emission-mechanics unit tests). Complete years emit byte-identically — the guard adds no facts, only a pre-flight check.

**Decision — Carry-forward-aware loaders:** `load_identification` / `load_directors` return the year's own section if present, else the most recent prior year's (searching year-1, year-2, …). `compute_annual_accounts` uses them, so a new year auto-inherits the last filed identity. This is byte-safe: a year that HAS its own section never triggers the fallback, so years already filled in are unaffected. `bnb_identity.seed_identification_from_prior` materialises the carried copy into `bnb_filing_data` for editing (no-op when the year already has it), audited, and refused when a later BNB-filed year inherits the section and would change; `ensure_prior_override` derives the year's `prior_override` from N-1's `compute_annual_accounts` (no-op for a first fiscal year / when already present, with a provisional-figures warning when N-1 is not yet BNB-filed). `komptine bnb prepare --year Y` runs both — the one-command per-year setup, after which the only annual field left to enter is the AG approval date.

**Why the required-field lists are model-independent:** The identification facts (address, court, deposit date, director addresses) are the same across micro/abridged and kap/app, so `bnb_identification_status` accepts `schema`/`legal_form` for signature parity with `compute_annual_accounts` but does not branch on them.

**Readiness surfacing:** The dashboard Export page shows a green/amber readiness indicator (`bnb_identification_status`); the XBRL download route returns 409 + the missing list when incomplete (mirrors the fiches export). Both are open to superuser and `user` only.

## Passiva → activa reclassifications: VAT overpayment and compte courant associé

**Context:** BNB rubric aggregation (`_aggregate_bs_rows`) sums the raw, correctly-signed `balance_sheet()` rows by PCMN prefix. A liability-typed account carrying a *debit* balance therefore *reduces* its passiva rubric instead of surfacing as a receivable on the asset side — economically wrong for the filing. Two such accounts occur: an over-paid VAT current account (`450/3` goes negative) and the owner current account (chart label `Compte courant …`, class 48, possibly split across sub-accounts `489x`). Its net flips sign whenever the associate has taken out more than they put in — and a net *debit* is a receivable from the associate. E.g. a director who lent the company €10,000 and later drew €12,000 leaves a €2,000 debit.

**Decision:** Two sibling passes inside `compute_annual_accounts`, applied to both the current and prior aggregated dicts (before any `prior_override` replacement), each a **strict no-op unless the source rubric is a net debit**, so complete/credit-balance years — including a filed year whose snapshot must equal the filed XBRL — emit byte-identically:

- `_reclass_vat`: moves a negative `450/3` in full to asset rubric `41` (Autres créances).
- `_reclass_cc`: nets the in-scope owner current-account rows and, when the net is a debit, moves `|net|` from passiva `47/48` to asset `41`. This mirrors the netted "Compte courant associé" rule in `reports.present_balance_sheet`, so the XBRL matches the human-facing statement — including that rule's deliberate exclusion of a current account with another company (`C/C Alpha NV`, not labelled `Compte courant …`), which stays in `47/48` as a distinct counterparty.

Each pass recomputes the affected sum rubrics on both sides afterwards; the dict-insertion order of `_BS_*_SUMS` guarantees the leaf→`42/48`→`17/49`→`10/49` (and `41`→`40/41`→`29/58`→`20/58`) cascade resolves in one pass. Every move is debit/credit-neutral, so `total_assets − total_passiva` (including any pre-existing rounding gap) is preserved exactly.

**Why scoped to class 47/48, not the raw `label LIKE 'Compte courant%'`:** only 47/48 accounts aggregate into the `47/48` rubric, so moving *their* net to `41` is a clean rubric-to-rubric shift. A chart can also carry a same-labelled *cash* account — `560 "Compte courant postal"`, an asset that lands in `54/58` — and netting it here (the reclass is additive to the rubric dicts, unlike `present_balance_sheet` which *moves* rows) would double-count it and invent a phantom `41` receivable. The `AND (code LIKE '47%' OR code LIKE '48%')` filter excludes it.

**Not done in `balance_sheet()` itself:** the raw function stays sign-faithful for the year-close snapshots, the integrity check and the JSON API (see `core-principles.md`, "Balance-sheet sign normalisation is a display layer"). The human-facing reclassification lives in `present_balance_sheet`; this XBRL pass is the machine-read equivalent, kept deliberately parallel so the two never diverge for the compte courant associé.

## Filing window derives from the year-group model (`default_fy_start`)

**Context:** a merged long first exercise (`company_info.pnl_year_groups`, e.g. a mid-year constitution date → the next year's 31 December) is ONE filing on its END year — the same rule as on the P&L and BizTax pages. A default `fy_start` of `{year}-01-01` on the BNB export paths (`compute_annual_accounts`, the dashboard `.xbrl`/`.html` routes, `bnb status`/`prepare`) would cover that calendar year only: the stub year's P&L would vanish and — because the fiscal engine keys the exercise's tax to the END year over the whole exercise window — the 450/3 tax provision would be understated and equity overstated by the same amount, so the export would contradict every dashboard report.

**Decision:** `bnb.default_fy_start(conn, year)` is the single derivation, applied by `compute_annual_accounts`, `bnb_identification_status` and `ensure_prior_override` whenever the caller passes no `fy_start`:

- a plain single-year exercise → `None` (the `{year}-01-01` default);
- a merged exercise's END year → the period opens on the exercise's **first January** — never the constitution date, though it is the legal start of the first exercise: komptine's read-time layers (positions, accrual VAT) are **year-granular** — the same invariant that makes `_validate_export_window` refuse `.xlsx` windows not starting on Jan 1 — so a mid-year window start would silently drop part of the first year's derived P&L, and the iXBRL's result (9905/14) and 450/3 tax provision would differ from the P&L page and the balance sheet. Jan 1 is also what the P&L dashboard, the BizTax XBRL context and a social secretariat's bilan-social proposal use; with no journal entries before the constitution the calendar window adds nothing else;
- a **stub year raises `ValueError`** — its accounts are filed on the end year, never on their own. The dashboard export page and `.xbrl`/`.html` routes redirect (303) to the end year, mirroring `/dashboard/pnl`; the CLI surfaces the message as a `ClickException`.

An explicit `fy_start` (query param year via `_parse_fy_start`, CLI `--fy-start`) overrides everywhere. `ensure_prior_override` follows the same rule: deriving year N's prior figures computes N-1 over N-1's own derived exercise window.

## Bilan social — the taxonomy-verified cell map

**Context:** the dimension members of the bilan social cannot be guessed from its rubric codes, and the `-a` model entry points do not import the section at all (m87-a stops at the section-6 annexes). A fact on an invented member, or under `-a`, fails BNB validation.

**The spec** (the NBB's CBSO taxonomy package 23.0.8): the abridged/micro bilan social is section `s.11.00.0.ef` (micro m07/m87) / `s.12.00.0.cd` (abridged m01/m81), imported only by the `-f` (full) entry points. Facts are generic metrics (`met:dec1/int3/int4/am1/am2`, all instant) whose meaning is carried entirely by explicit dimensions: `wrg` (plein/partiel/total), `gdr` (H+F/hommes/femmes), `epc` (contract type), `dgl` (education), `pfc` (category — m2 = Employés = rubric 134), `mmt:m2` (at closing), `qlt:m3` (ETP), `mdp` (entrées/sorties/reçu), `cvt` (formation type), `ntr/spec/bnf/typ` (cost natures), `prd` (current/prior — I.A only), plus `wkr:m1` + `part:m8` on every fact. Hours are **integers** (`int4`); averages/ETP are `dec1` (one decimal). The commissions paritaires are typed rows (`dim:open` → `<open:id>N</open:id>`) carrying `met:str2` = the CP number and, when the number is in the `jcc` enum, a `jcc-enum:list1` fact (`jcc:m200`); sub-CPs missing from the enum (e.g. 218) get the str2 fact alone.

**Decision:** `_BS11_CELLS` maps each storage key to its `(concept, full dims)` — extracted from and pinned against the taxonomy's own **template instance** (`Examples/87_FR_23.0_<enterprise no.>-data.xbrl`, where every social fact's value is its official rubric code; the fixture lives in `tests/bs11_taxonomy_example.py` and `TestBilanSocialCellMap` asserts cell-for-cell equality). A dedicated `_emit_bs11()` (and `_nf_bs11()` for iXBRL) formats per concept type and refuses negative values and fractional hours. `_schema_ref(..., full=True)` selects the `-f` entry point exactly when the computed data carries social content (`_has_social_data`), so a company without a bilan social emits `-a` byte-identically.

**Storage keys** follow the official rubric codes: I.A per-column `1001/1002/1003` (+ `1011…`, `1021…`, and `1003_prior`-style totals for N-1), closing/movement rows as `<rubric>_ft/_pt/_fte`, formation codes as-is, and `joint_committees` as a comma-separated CP string parsed by `parse_joint_committees` (dots dropped: CP 202.01 → 20201). The official category order is 130 direction / **134 employés** / 132 ouvriers / 133 autres.

## Wrong-side balances gross up the deposit (present_balance_sheet rule 3, mirrored)

**Context:** `present_balance_sheet` applies three display rules, and the deposit needs the mirror of each: a wrong-signed row netted inside its natural rubric in the deposit, while the dashboard grosses it to the opposite side, gives two different totals for the same books. E.g. the USD leg of a broker account in credit at the closing date is a debt on the balance-sheet page; netted inside rubric 50/53 it would violate the non-compensation principle (a debt may not be netted against unrelated assets) in the legal deposit.

**Decision:** `_reclass_wrong_side` in `compute_annual_accounts` mirrors rule 3 **per row**: an asset row with a net credit (other than a contra account, below, and outside the owner-C/C family that rule 1 owns) moves at absolute value to passiva **47/48** (autres dettes); a non-equity passiva row with a net debit (outside the C/C family and the 450/3 family that `_reclass_vat` owns at rubric level) moves to assets **41** (autres créances) — the same catch-all rubrics the two other reclasses use. Both sides grow by the moved amount, exactly like the page. Applied to current and prior dicts before any `prior_override` replacement; strict no-op when every row sits on its natural side.

**Class-5 currency families COMPENSATE:** sub-accounts of one financial account split only by currency (e.g. a broker account split into 5100 for its EUR leg and 5101 for its USD leg) are ONE account with the counterparty, so their balances net — a leg in credit is not a debt to a third party. `reports.currency_family_key` defines the family — class 51 (placements) nets at the **3-character level** ("the 510 level": every 510x account is one placements family), other class-5 codes at their 4-char parent (distinct banks never net); the netted line displays as its nearest existing chart ancestor, code and label ("51 Placements" when no 510 account exists — `currency_family_display`); `present_balance_sheet` nets a ≥2-member family into one line (per-currency members as subrows); the wrong-side rule treats the family as the unit: a wrong-signed member whose family nets ≥ 0 stays inside its rubric, and only a family whose NET is negative moves (once, as the net) to 47/48. The deposit and the dashboard therefore show the same netted total.

**Consequence for a current account with another company:** "C/C Alpha NV" stays excluded from the rule-1 *netting* (it is a distinct counterparty, not the owner's account family) — but when it carries a debit balance it is a receivable like any other and rule 3 moves it to 41, matching the dashboard.

**Rule:** the deposit and the dashboard balance sheet must show the SAME totals. Any new display normalisation added to `present_balance_sheet` needs its mirror in `compute_annual_accounts` in the same commit, and vice versa.

**Contra accounts stay:** the exemption is `accounts.is_contra_account`, shared with `present_balance_sheet`: a write-down or depreciation contra (349, 409, 2409, 2809 …) keeps its credit inside its rubric, and every other wrong-signed row — a 2810 receivable on an affiliated company in credit as much as a 400 — moves at absolute value. A BNB-filed year keeps the rule it was deposited under (`reports.filed_wrong_side_rule`: a class-2 row with real postings stays put, and any wrong-signed row outside class 2 moves), so its deposit and its `prior_override` do not move.

## iXBRL "masquer les lignes à zéro" toggle

Inline XBRL is a human-readable presentation with the machine facts embedded in the markup: the tagged facts are normative, the HTML around them is free. The iXBRL header carries a checkbox that CSS-hides (`body.hide-zeros tr.zero-row`) every non-total row whose current AND prior cells are all zero — main tables (`_table`) and the bilan-social tables alike. Display-only by construction: the rows (and any facts) stay in the document, so the inline-XBRL fact set is byte-invariant to the toggle (pinned by `TestIxbrlHideZerosToggle`), and `@media print` hides the checkbox itself. The BNB deposit is the plain `.xbrl` anyway — the iXBRL is komptine's reading render.

## Non-recurring charges and income: operating or financial by the legal chart

Annex 1 of the royal decree of 21 October 2018 splits classes 66 and 76 between operating
(rubrics 66A, 76A) and financial (66B, 76B), partly on the fourth digit:

| Financial (66B / 76B) | Operating (66A / 76A) |
|---|---|
| 661 write-downs on financial fixed assets; 761 their reversals | 660 depreciation and write-downs; 760 their reversals |
| 6621 provisions for financial risks; 7621 | 6620 provisions for operating risks, and a bare 662; 7620 |
| 6631 losses on disposal of financial fixed assets; 7631 gains | 6630 losses on disposal of other fixed assets, and a bare 663; 7630 |
| 668 other financial charges; 769 other financial income | 664–667 other operating charges; 764–768 |
| 6691 | 6690, and a bare 669 |

`bnb._non_recurring_split` reads `_NON_RECURRING_FINANCIAL`: every account of the class that
is not financial is operating, so no account of 66 or 76 falls outside the rubrics and
9904 = 9905 holds. Until this rule 660–664 were operating, 665 financial and 666–669
nowhere; an exercise already deposited keeps that split (`legal_chart=False`), current column
and comparative each by its own year.

**The seeded chart follows.** `data/pcmn_accounts.csv` carries the legal labels, with 6640
« Amendes et pénalités non récurrentes » for the fines an earlier chart kept on 663. A book
seeded earlier keeps its labels: `accounts.SUPERSEDED_SEED_LABELS` names 661, 662, 663, 761,
762 and 763, and the « Seeded chart labels » audit check lists them with the years they were
posted in. Its fines on 663 stay non-deductible through an override (migration 501,
`design/vat.md`).

**One departure stays.** The chart books third-party fees on 6180–6183, while the legal chart
keeps 618 for the remuneration of directors (6185 here). Both are rubric 61, so no figure of
the deposit moves; the numbering is tied to the 281.50 rule and the deductibility tables, and
is left as it is.

## Rubric 649 is the restructuring contra, not a sundry-expense bucket

Rubric 649 in the BNB model is «Charges d'exploitation portées à l'actif au titre de frais de restructuration (−)» — a **contra**-expense the 9901 chain ADDS back. A chart may use 649x for ordinary sundry charges and donations (e.g. 649 diverses, 6490 Libéralités, 6491 dons), so mapping them by prefix would (a) declare donations as capitalised restructuring costs and (b) add them to 9904 instead of subtracting them: 9904 and 9905 (the authoritative `net_result`) would differ by twice the donations.

**Decision:** the 64x prefix folds into rubric **640/8** whole and rubric **649 stays empty**, until a genuine capitalisation account ever exists (it would then need a dedicated account + mapping — sign conventions differ), in both `_compute_pnl_rubrics` (TB-based) and `_aggregate_pnl_rows` (rows-based). The 9904 == 9905 identity (absent 680/780/689/789 movements) is the cheap invariant that catches a wrong mapping, pinned in `TestRubric649Mapping`.

## Declared exercise dates are the legal ones; the computation window stays Jan-1

A merged first exercise declares its boekjaar from the constitution date, never from a 1 January before the constitutive act. The Jan-1 window is a **computation** necessity (year-granular read-time layers) but the **declared** period is pure metadata: `compute_annual_accounts` sets `financial_year.from` to the constitution date when it falls inside the first exercise, while every report window stays Jan-1 — identical figures by construction (no journal entries predate the constitution; a test pins the decoupling with a synthetic pre-constitution entry). Non-first years are untouched.

**A first exercise of one calendar year is a first exercise too.** `bnb._is_first_exercise` is the one rule: an exercise that opens in an earlier calendar year (a merged long first exercise), or one that holds the company's constitution date (`biztax.load_constitution_date`). Neither has comparatives to import or derive, so none are asked for. A single-year first exercise also declares its start at the constitution date (`_declared_exercise_start`, and the ISoc PDF); the computation window keeps 1 January. A company constituted before the year, even on 31 December, has a previous exercise.

Annex 6.4 has a related rule: rubric **9087** (effectif moyen ETP) must not print 0.00 beside a staffed bilan social. The taxonomy settles it: the MICRO model's 6.4 (`s.06.04.0.ef`) has **no 9087 cell at all** (only the abridged/full variants carry it), so the micro iXBRL drops the row entirely and emits nothing — the bilan social alone carries the headcount. For the ABRIDGED schema, 9087 defaults from the social balance's cell 1003 when no explicit `results` value is stored. ⚠️ The abridged 9087 coordinate (`_RESULTS_DIMS`/`int3` override) is UNVERIFIED — check it against `s.06.04.0.cd` before any abridged filing (the int3 type would truncate a fractional average).

## Arelle validation of the deposit

**How:** `pip install arelle-release`, then
`python -m arelle.CntlrCmdLine --file <data.xbrl> --packages <nbb-cbso-23.0.8.zip> --validate --formula run --internetConnectivity offline`
— the taxonomy zip the NBB publishes is a proper taxonomy package (META-INF/catalog.xml), so everything resolves offline, and `--formula run` executes the same assertion set the NBB validator applies. Severity conventions found in the 23.0 model: the m87-f **legal**-formula assertions carry NO severity arcs → default **error** (blocking); the **other**- and **sb**-formula assertions all carry `assertion-unsatisfied-severity → warning`.

**What it catches that structural tests cannot:**
- a dimension namespace (`gdr/wrg/epc/dgl/pfc/cvt`) missing from `_DIM_NAMESPACES`: QName *text* content needs the xmlns declarations the post-write patcher only injects for known prefixes, so every fact that uses it is dimensionally invalid;
- a wrong member for an app rubric: 110/111 take `sts:m7 Disponible`/`sts:m5 Indisponible`, not the capital notions `sts:m3 Souscrit`/`sts:m4`, which make the 110 fact dimensionally invalid and fail the blocking legal assertion `va_03.02.0_0003` (10/11 = 110 + 111);
- a legal form outside its list: the identification's legal-form fact is `lgf-enum:list2`, domain-restricted to the 20-member coarse list: SRL/BV = **m610** (not the KBO list1 code m015), SC = m706, commandites = m612. An SA (m014) is valid in both lists, so an SA's deposit does not exercise the mapping.

**Two warnings can be accepted when they state a fact**: `oa_01.00.1_0011` — a first exercise longer than 12 months; `cs_11.00.0_0003` — part-time hours and costs declared while the part-time *average* is blank, as a social secretariat's bilan-social proposal may leave it (the taxonomy's fallback rule «si 1002 n'est pas complétée alors 1003 = 1001» holds; a one-decimal average cannot represent a very small part-time ETP without falsifying the FT column). The I.A cost split 1021/1022 can be completed by hours apportionment, summing exactly to the book total.

**Rule:** run Arelle on any deposit-bound instance before filing; a new emission surface (new dims, new enum) is unverified until it has been through `--validate --formula run`.

## Three emission rules the assertions pin

1. **The 6.4 results annex is abridged-only.** The micro taxonomy carries the non-recurring 66A/76A splits inside the P&L part (part:m4 — `_PNL_DIMS` already emits them there); no part:m6 results hypercube exists in m07/m87, so an unconditional `_emit_section(sections["results"]…)` would produce dimensionally invalid facts for a micro filer with a non-recurring charge. The section is emitted for `schema == "abridged"` only.

2. **A purely DERIVED negative class-2 balance flips like any wrong-side row.** A class-2 account (e.g. 270) can carry a negative balance with zero journal lines through the year end: the accrual-VAT skew atom of an invoice for an asset under construction, dated in one year and capitalised the next, recognised in its own VAT period against the future asset's account. Where rule 3 keeps a class-2 row in place (a BNB-filed year, above), it keeps only an account with real postings **through the as-of date** (an unbounded check would see the later capitalisation), and an xxx9 depreciation contra never moves. `present_balance_sheet` applies the same test (`as_of_date`) so both surfaces gross the artifact to 47/48 identically.

3. **One cost basis end to end: the register override governs the atoms, the note streams the atoms** (`va_03.01.0_0040`). Two parts, one doctrine:

   **(a) The expansion honours `recoverable_vat_override`** (`journal._register_override_lines`, applied inside `vat_expansion_atoms` so every consumer — TB, B/S, ledger, 411, the note — inherits): an override records the recoverable VAT the booking actually has — 0 means the VAT was never deducted (e.g. VAT on a machine used only for an exempt activity) and belongs in the acquisition value (art. 3:13 KB WVV). Netting that VAT off the asset's account anyway would carry it as a phantom 411 receivable, the B/S would never tie to the register, and depreciation (computed on the register's gross base) would over time exceed the cost the B/S ever showed — which is the coherence test: *the B/S must match the FA register, else the annual depreciation is unverifiable*. Override 0 drops the line's atoms; a positive override scales them down to the stated figure (never up); a line whose linked assets are only partly override-carrying is left to the computed model (no stored association apportions it). Zero-override ledgers are byte-identical. Interaction with the timebar doctrine: state **D** (deductible, never claimed, lapsed) is still expensed via the `vat_write_offs` register in the expiry year; state **E** on a *capitalised* purchase is the override — the charge reaches the P&L through depreciation, and nothing further is booked when the window closes.

   **(b) The note streams the same atoms** (`bnb._fa_atom_netting` + `_compute_fa_movements` on register **gross** costs): each atom nets the acquisitions column of its **recognition year** — which also carries the case no per-asset figure can (an invoice dated in year Y paid in Y+1 nets the Y balance sheet while its register row only exists from Y+1). Closing(Y) = Σ gross ≤ Y − Σ atoms ≤ Y telescopes across filings; an atom on an account the wrong-side reclass flips (derived-only negative, point 2) is excluded, with prior-close continuity so opening always equals the prior filing's closing; a transaction-less row stores its cost VAT-exclusive by design (design/vat.md) and its attributed atoms are added back so the stream nets them exactly once. Depreciation columns stay on the register's schedules (what the B/S derived layer reads too).

   **Register data follows the same rule:** an asset linked to its transaction carries the gross booked line as its cost — entered at its ex-VAT amount, an asset of a split entry has its base netted twice by the split-line netting; an asset whose VAT was never deducted takes override 0, which also dissolves a derived 270 wrong-side flip. Either correction moves the B/S composition only (the asset accounts gross, no phantom 411), never the result.

## The 2x9 GL override applies only when the GL covers the WHOLE register

`_compute_fa_movements` derives the depreciation movement from the register's schedules, then **overrides** it from the GL accumulated-depreciation accounts (`2x9`) when those carry postings. The override exists for assets imported with prior depreciation baked in as of the closing year: `accumulated_depreciation` cannot reconstruct their *opening* balance, the in-year charge collapses, and the GL holds the booked truth.

Two guards are all-or-nothing — `_gl_accum_balance` returns None when the accounts carry **no journal lines at all** (register-only books), and a stale-GL guard keeps the register when the GL shows no in-year movement but the register does. Neither covers the **mixed** case: most assets depreciated on the fly, a handful *also* booked as real OD entries (e.g. on 2409/2419), while the register accumulates much more over all the assets. The GL then explains strictly *less* than the register; an override there would replace a correct closing balance with a partial one, the opening fact would vanish, and the note would stop footing against the balance sheet: **blocking legal assertion `va_03.01.0_0040`** (`22/27 = 8199 + 8259 − 8329`), dragging `ca_04.00.0_0002` (`630 = 8079 + 8279`) and `ca_03.01.0_0003` with it.

**Rule:** a GL that explains **less** accumulated depreciation than the register is incomplete, never authoritative — keep the register (`if _close < _m.closing_depr: continue`). The override fires for its intended case, where the GL knows *more* than the register can reconstruct. In each of the three branches (override, no 2x9 lines, partial GL) the note must telescope exactly: opening cost + acquisitions = closing cost, opening depreciation + charge = closing.

⚠️ Arelle needs a taxonomy package per model version, but **the NBB's package 26.0.15 bundles 19.5, 23.0, 25.0 and 26.0** — an instance on 25.0 validates offline against it. Only package 23.0.8 is version-limited.

## A disposed asset leaves the note's closing accumulated depreciation

`fixed_assets.accumulated_depreciation` is **FROZEN, not zeroed, at the disposal year** (a sold asset stops depreciating). Summed into `closing_depr` unconditionally, beside the disposal column (`depr_disposed`), it would keep the disposed asset's accumulated in the closing balance, and the note's NBV would understate the balance sheet — where the entry of the sale has taken it off — by exactly the reprise.

**Rule:** an asset disposed inside the fiscal window contributes its **at-disposal** accumulated (`accumulated_depreciation(asset, year)`, which the freeze makes include the disposal-year pro-rata charge) to `depr_disposed` and **nothing** to `closing_depr`; `depr_charged` keeps the pro-rata charge, so the per-asset identity `closing = opening + charged − disposed` foots to zero and the CBSO assertion `22/27 = 8199 + 8259 − 8329` holds. The *opening* accumulated would be right for a Jan-1 disposal only.

**The GL side:** the balance sheet carries the asset at its VAT-netted cost (the VAT was recovered through the read-time expansion in the acquisition year), and the read-time atom stays attached to the acquisition line forever. A disposal entry that credited the asset account (241) at the booked **gross** would leave it at a phantom **negative balance equal to the recovered VAT** and book that VAT a second time into the moins-value. **A disposal entry credits the asset at the B/S's VAT-netted cost** (the 661 moins-value then shrinks by exactly the recovered VAT), and note NBV == B/S. If the VAT was in fact never recovered, that is the `vat_write_offs` register's business in the expiry year — never the moins-value's.

## The filing language governs every emitted string

The export form stores a language-neutral SLUG for a director's function (the `dir_function` select in `templates/export.html`: `bestuurder` / `gedelegeerd_bestuurder` / `voorzitter` / `zaakvoerder`). Emitted **verbatim** by `write_xbrl` and `write_ixbrl`, an internal key would reach a deposited fact, in the wrong language for a French deposit and, for the compound slugs, not a word in any language. The identification table of the readable rendering picks its headings off `language` like every other section, so a French deposit never opens on a Dutch table.

**Decision:** `director_function_label(value, lang)` renders the slug in the filing language, and `_IDENT_LABELS` gives each identification row an nl/fr pair like every other heading. Free text in either language (e.g. a hand-typed `Administrateur`) maps back onto the slug, so it follows the language too. Anything unrecognised is emitted **VERBATIM** — a filer who typed a function komptine has no slug for ("administrateur-délégué à la gestion journalière") must see their own words in the deposit, never a silent substitution.

**⛔ The spellings are PINNED to what has already been deposited.** A regenerated filed year must still reproduce its instance byte-for-byte — the control that proves the dashboard equals the filing. So the slug spellings stay as earlier deposits carried them, and the nl/fr casing differs; that asymmetry is deliberate — correcting it is cosmetic, breaking byte-identity with a filed deposit is not. A test pins each half.

⚠️ When re-checking a merged first exercise, pass **no** `fy_start` — the declared date is derived (see the decoupling note above) and forcing the constitution date moves the computation window, costing part of the stub year's derived P&L.

## The règles d'évaluation are a mandatory annex page

Section **6.5 Règles d'évaluation** is never "sans objet", so `_SANS_OBJET_DEFAULT` does not hold it. Art. **3:88 AR 29/04/2019** (*contenu de l'annexe*, microschéma) opens with:

> « La description résumée des règles d'évaluation qui président aux constitutions et ajustements d'amortissements, réductions de valeur et provisions pour risques et charges et réévaluations »

It is the **first item** of the micro annex, and per art. 3:1 the annexe is a constituent of the comptes annuels — the BNB model's own contents page lists «l'annexe (section M-cap 6)» unconditionally, while sections 9-16 are qualified «le cas échéant». Every company has valuation rules. The micro version is *reduced* (art. 28 applies; other AR provisions imposing extra content in the summary don't apply unless indispensable to understanding the position and results) but it is required.

⚠️ **NBB acceptance does not show that the annex is complete.** A deposit without it is accepted, and Arelle reports zero errors either way: the validator checks structure, dimensions and arithmetic, not whether a free-text annex page was filled.

**Decision:** `valuation` and `other_info` are loaded into `sections` by `compute_annual_accounts` and emitted by both `write_xbrl` and `write_ixbrl` via `annex_text()` + `_ANNEX_TEXT_DIMS`, whenever the filer has written something; a stored `sans_objet` marker is honoured, and an empty/absent section emits nothing.

**Coordinates are pinned against the taxonomy, never invented:** from `sect/s.06.05.0.ef-rend.xml` and `sect/s.06.06.0.ef-rend.xml`, the tables the micro model's own presentation linkbase references —

| page | concept | dimensions |
|---|---|---|
| 6.5 règles d'évaluation | `met:str1` | `bas:m107`, `part:m6` |
| 6.6 autres informations | `met:str1` | `bas:m108`, `part:m6`, `typ:m2` |

`met:str1` is `xbrli:stringItemType`; komptine's usual `met:str2` is `pfs-dt:nonEmptyTokenStringItemType` — a **token**, which would flatten the paragraphs — hence the `element=` parameter on `_add_str`/`_ns` (default `str2`). Section 6.5 also admits a `met:bsb1` (base64 binary) variant for filers who attach the rules as a document; komptine emits the text form.

**6.6 is NOT legally compelled.** Art. 3:88's list is: I valuation rules · II fixed-assets table · III off-balance-sheet rights and commitments · IV management remuneration · V own shares. There is no "autres informations" disclosure item, and art. 7:228 CSA (alarm bell) requires a special report to the general meeting, not an annex note. Whatever text is stored there is therefore emitted because the filer wrote it, and is theirs to clear from the export page — a disclosure **choice**, not an obligation.

## The gross margin 9900 includes non-recurring operating income (76A)

The **76x** accounts (produits d'exploitation non récurrents) belong INSIDE 9900. The official model reads:

```
Marge brute ......................................... (+)/(-)   9900
       Dont: produits d'exploitation non récurrents .......      76A
```

`Dont:` — *of which*. It is a **disclosure sub-line of the margin**, not an addend of the operating result: `9900 = 70 − 60/61 + 71 + 72 + 74 + 76A`, at both sites that build the chain. Without it an exercise with non-recurring operating income understates its **margin** and its result, and breaks the standing invariant **9904 == 9905** (which holds whenever 680/780/689/789 are zero) by exactly `−76A`, failing the BNB's **legal** assertion `va_04.00.0_0012` (`9905 = 9904 + 789 − 689`) — blocking, so the year cannot be deposited.

⛔ **Do NOT add 76A to 9901 instead.** That also makes 9904 == 9905, and it is wrong: the BNB's own legal formula is

```
va_04.00.0_0004:  9901 = 9900 - 62 - 630 - 631/4 - 635/8 - 640/8 - 649 - 66A
```

with **no 76A term**, because 9900 already carries it. Adding it there double-counts and merely trades one blocking assertion for another: figures that tie to the cent show *how much* is missing, never *where it belongs* — read the model before changing a formula.

An exercise with no 76x activity validates clean either way, so a wrong mapping stays hidden on it. Two regression tests pin the rule (76A inside 9900; 9901 per the BNB formula without a second 76A term).

### Derived data outlives the rule that produced it

A stored `prior_override` keeps the mapping it was derived with. A row whose rubric 649 is not empty, for instance, is wrong *as a whole*: the charge sits in 9901/9903/9904 with the wrong sign, and the 649 fact lands on a coordinate the micro model does not admit (`xbrldie:PrimaryItemDimensionallyInvalidError`). It cannot be patched cell-by-cell, so `compute_annual_accounts` **warns** and names the remedy rather than silently zeroing the cell, and `ensure_prior_override(force=True)` re-derives a row that exists.

⚠️ **Rule: anything derived and stored — snapshots, `prior_override`, reference exports — must be re-derived after a rubric-mapping change, on every company's database, by the changed code.**

## The comparative column declares the previous EXERCISE, not the previous calendar year

The figures in the comparative column of the year after a merged first exercise are those of
the **merged long first exercise** (`prior_override` is derived from N-1's
`compute_annual_accounts`, which spans the whole exercise). Declaring that column as
`{year - 1}-01-01 … {year - 1}-12-31` would label a long exercise as a 12-month year, and
name a period the deposited prior instance itself never declared. No NBB assertion
cross-checks the comparative period against the prior filing, so nothing would catch it.

**Decision:** the comparative window derives from the same year-group model as
the current one. `compute_annual_accounts` resolves the
previous exercise as `exercise_for_year(conn, fy_start_year - 1)` and runs both
its start and the current one through the shared
`_declared_exercise_start(conn, start, end_year)`, the constitution-date rule.

Only a year whose **previous** exercise is merged is concerned, and it differs in
exactly one fact (`met:dte1` under `mmt:m1`/`prd:m2`); the following year's
comparative is unchanged.

**Generalisation:** the filing window, the declared start date and this comparative window
all derive from the year-group model. Any new per-year date or period in the export must be
asked of `exercise_for_year`, never of `year - 1`.

## Taxonomy enum tokens live in `ix:hidden`, never behind `display:none`

The identification block tags three fields with taxonomy **enumerations** rather
than free text: the legal form (`lgf-enum:list2` → `lgf:m014`), and, per
director, the address type (`atc-enum:list1` → `atc:m001`) and the country
(`cty-enum:list1` → `cty:mFR`); Belgian postal codes and joint-committee numbers
add `pcd:`/`jcc:`. The *value* of such a fact is a machine token — the human
label is not derivable from the instance, it lives in the taxonomy's label
linkbase — so the readable rendering has to show the label while the fact
carries the token.

Wrapping the fact in `<span style="display:none">` with the label after it **hides the token
from a CSS-styled viewport only.** The token stays in the document's text stream,
immediately followed by the label, so every consumer that reads the markup instead of
rendering it — text extraction, PDF conversion, an iXBRL viewer that reveals tagged facts —
would print the two glued together: `lgf:m014 NV`, or `cty:mFRFR`, where the token *ends* in
the ISO code and the label repeats it.

**Decision:** `_ne(..., display=…)` appends the fact to a `hidden_facts` list
and returns only the label; the list is emitted as a single `<ix:hidden>` block
— the iXBRL 1.1 container for facts that carry no rendering — as the **first**
child of `ix:header`, per that spec's content model (`hidden`, `references`,
`resources`). An enum-free filing emits no container at all, since `ix:hidden`
must hold at least one fact.

**Where a fact lives changes nothing about it:** same id, same `name`/`contextRef`, same
value. `write_xbrl`, which produces the actual deposit, carries the bare token and no label.

**Trap — the namespace scan.** `ns_attrs` declares only the prefixes it finds in
`_all_content`, and the enum facts hold the sole occurrence of `lgf:`/`atc:`/
`cty:`. The scan therefore covers `hidden_xml` too: without it the prefixes are
undeclared and the document does not parse.

**Country stays the bare ISO code** (`FR`, not `Frankrijk`/`France`): it is what the
identification block already prints for the company's own country (`Land : BE`),
it is language-neutral, and a partial per-language country table would render
some directors' countries as names and others as codes.

**Rule:** a taxonomy member code must never be written into a visible cell.
Anything enum-tagged goes through `_ne(display=…)`; anything slug-backed goes
through a label helper (`director_function_label`, `_ident_label`). A test pins
that no `lgf:m` / `atc:m` / `cty:m` / `pcd:m` / `jcc:m` survives past
`</ix:header>`.

## The deposit's FA-note footing is a standing audit check, not a deposit-time surprise

`audit._check_fa_note_ties_to_balance_sheet` re-derives `bnb.fa_note_movements(conn, year)` — the
EXACT figures sections 6.1.1/6.1.2 emit (register costs netted by the B/S's own VAT atoms + the GL
2x9 depreciation override), extracted from `compute_annual_accounts` so the check can never test a
different quantity — and asserts the CBSO legal footings (21 = 8059 − 8129, 22/27 = 8199 + 8259 −
8329) against the computed balance sheet, per audited year or (globally) every exercise still open
for BNB filing (severity **error**).

It foots rubric totals, so it cannot see one asset's depreciation on another's account within
22/27 (2409 against 2609, rubrics 24 and 26). `audit._check_fixed_asset_register_vs_balance_sheet`
compares each account of the register instead, for a sole proprietor too, with the note's own VAT
attribution (`bnb.fa_vat_by_asset`), and stops the close (`design/core-principles.md`, « The entry
of a sale takes off all of the depreciation »).

The register-coverage check cannot catch this class: it is debit-only and tolerates a
recoverable-VAT-wide band. Its booking-time sibling `_check_class2_credits_without_register_event`
(warning) flags class-2 credit lines (non-2x9, non-OUV) with no register explanation — no class-2
debit in the same entry (transfer), no register disposal that year on that account, no register
asset on the entry's own or an offset-linked bank tx (a supplier refund absorbed into an asset's
cost must be recorded as a register cost adjustment + offset).

**Rule: a disposal entry credits the asset at the B/S's VAT-netted cost, never the booked gross** —
else the read-time atom leaves a phantom negative and the moins-value double-counts the recovered
VAT.

## Debt maturity is a recorded year-end decision, never a derivation

**Context:** the balance sheet splits debts by REMAINING maturity at the balance-sheet date — rubric 17 (> 1 year), 42 (the part of it falling due within the year), 42/48 (≤ 1 year). Nothing in the ledger says when a debt falls due, so without a decision the split is a pure consequence of the PCMN account each booking landed on: nothing moves a long-term loan's next instalment into rubric 42, and a related-party balance classified within the year can contradict a going-concern assessment that counts on the same financing *not* being callable in the short term. Nobody answers the question the balance sheet asks unless it is asked.

**Decision — a recorded human answer with a mandatory basis (the `no_payroll` / `loss_deduction` posture):** komptine holds no loan agreements, no repayment schedules and no term data, so nothing in the ledger can decide this. The `debt_maturity` section of `bnb_filing_data` stores, per balance-sheet year: `within_one_year` (rubric 42), `one_to_five_years` / `over_five_years` (the split of rubric 17 — the abridged note's 8912 / 8913), `current_accounts_reassessed` (the ≤ 1-year classification of the shareholder / related-party current accounts was tested at that date) and `basis`. **No row = not answered**, and the export gate names the gap.

**Decision — the decision is checked against the books, never used to patch them:** `save_debt_maturity` refuses a split that does not foot: `one_to_five + over_five` must equal rubric 17 and `within_one_year` must equal rubric 42 **as booked**. A debt that the board decides falls due within the year must therefore be *reclassified* 17x → 42x in the ledger first; the row then documents the classification the deposit prints. This keeps the « komptine shows only the balance sheet as filed » invariant: no read-time overlay moves a euro between rubrics on the strength of a filing-data row. The abridged 6.3 `debts` note (8912 / 8913 / (42), typed by nature) stays manual; `debt_maturity_status` reports it when it disagrees with the decision.

**Decision — gate + audit, filed years exempt from the gate only:** `debt_maturity_status(conn, year, passiva=…)` is the one predicate. `compute_annual_accounts` carries it (read from the SAME passiva the deposit prints) as `result["debt_maturity"]` together with `result["bnb_filed"]`; `write_xbrl` raises `ValidationError` with the identification guard's missing list extended by it; `bnb_identification_status` (Export-page indicator, `komptine bnb status`, `GET /bnb/status`) does the same. A BNB-filed year is **exempt from the gate** — its deposit is what it is and regenerating it byte-for-byte must stay possible — but **not from the audit**: `audit._check_debt_maturity_reassessed` scans every exercise end (closed years from their snapshot, `_year_end_rows`), a *warning* while a year with debt is unanswered (the books are not wrong, a decision is owed — for a filed year, a restatement decision), an *error* once a recorded decision stops footing (the books moved under it, or a within-the-year part was never reclassified). The writer is filed-lock-exempt because the footing check makes a filed year's row unable to contradict its own deposit, and recording it is how that year's audit finding is answered.

**Hand-built `data` dicts are not gated:** the emission-mechanics tests build `data` by hand; only `compute_annual_accounts` carries `debt_maturity`, and `_validate_identification_for_xbrl` reads it with `.get`. Same shape as the identification guard, which also only checks what `data` contains.

## Class 11 apport follows the PCMN

**Context:** the PCMN (annex 1 of the AR of 21 October 2018, coordinated 20 August 2020) books every apport outside capital under **11 «Apport hors capital»**, split by availability: **110** disponible (1100 primes d'émission, 1109 autres) and **111** indisponible (1110 primes d'émission, 1119 autres). CNC advice 2019/14 adds the two cases an SRL can be in: a company constituted under the CSA books its apport on 1109 (on 111x when its statutes make it indisponible); a former SPRL's paid-up capital and legal reserve became indisponible by law on 1 January 2020 (art. 39 § 2 loi du 23 mars 2019) — booked 100 → 1119 and 130 → 1311 — and only a later amendment of the statutes makes it disponible. The NV's sub-rubric codes are not ranges (1100…1110 and 1109…1119 would count 1109 and 1110 in both, and 11 would not foot): they pair the leaves by nature across availability, the way `174/0` is 174 + 170: **1100/10 = 1100 + 1110** (primes d'émission), **1109/19 = 1109 + 1119** (autres).

**Decision — the mapping is the PCMN's:** kap `1100/10` ← 1100, 1110 and `1109/19` ← 1109, 1119 (a six-digit 110000 / 111900 follows its leaf); app `110` ← 110x and `111` ← every other 11x. Nothing is guessed for an 11x balance off the four leaves. On an NV (a pre-CSA «11 Primes d'émission», a bare 110 / 111, a home-made 1101) it stays in 11 and in no sub-rubric, and `compute_annual_accounts` warns. On an SRL the header 11, a pre-CSA «11 Primes d'émission» and 112–119 read as 111 (`_BS_PASSIVA_PCMN_APP["111"] = ["11", "!110"]`): in no rubric, they would drop out of 10/11, 10/15 and 10/49 and the deposit would not balance. An entry `!p` excludes the codes under `p`; `bnb._under` is the one matcher every aggregation uses. The seeded chart carries the seven class-11 accounts (the accounts «Default chart» note in `design/schema.md`).

**Decision — an SRL's apport still on 10x reads as 110 and gates an unfiled year:** an SRL's books may hold its apport on the capital account `100`. A 10x code cannot say which way it goes: for a company constituted under the CSA the statutes decide, for a former SPRL the law says indisponible unless the statutes were amended. A rule on the code is wrong either way, so:

- the **reading** stays rubric 110 (`_BS_PASSIVA_PCMN_APP["110"] = ["110", "10"]`), so a filed year regenerates byte-for-byte;
- the **answer** belongs in the ledger, never in a filing-data row — the debt-maturity rule: no row moves a euro between rubrics. Rebook 10x → 1109 or 1119 and the deposit follows the account;
- the **gate** is the debt-maturity one: `compute_annual_accounts` carries `legacy_apport` (the SRL's non-zero 10x balances at the year-end, `legacy_capital_apport`); for an unfiled year `write_xbrl` raises `ValidationError` and `bnb_identification_status` (Export page, `komptine bnb status`, `GET /bnb/status`) names it (`legacy_apport_missing`). A BNB-filed year is exempt. An NV's 10x is its capital and never gated.

**Around the gate:**

- **The apport is read from one source.** The readiness check and the export both read `apport_rows_at` — the live ledger of classes 10/11 at the year-end, one query, no derived layer — for the 10x gate and for the NV's off-leaf warning, never the closed year's snapshot, which a sanctioned `post_closed_year_correction` 100 → 1109 leaves behind. Debt maturity keeps its own source.
- **The warnings reach the place the export is decided.** `IdentificationStatus.warnings` (never blocking, unfiled years only) carries the NV's class-11 balance outside 1100/10 and 1109/19 (`class_11_off_leaf_warnings`) and a stale `prior_override`; the Export page's readiness block, `komptine bnb status` / `prepare` and `GET /bnb/status` show them. `compute_annual_accounts()["warnings"]` lists them too.
- **A `prior_override` whose class-11 split is not the ledger's is flagged.** `stale_prior_override_warnings` (with the rubric-649 check) compares a derived row's class-11 split — 110 / 111, or 1100/10 / 1109/19 — with what the N-1 ledger gives, and names the drift. An imported deposit (`source_file`) is the filed truth and never flagged, and neither is the row of a BNB-filed year (it keeps the comparatives it was deposited with; a re-derivation is refused there) nor one whose N-1 has no entry in komptine (a company whose books start in N: its comparatives came from the filing, and the books would give nothing — a stored share premium would read as stale against an empty 1100/10). Re-derive with `ensure_prior_override(conn, year, force=True)`, or clear the row on the Export page and run `komptine bnb prepare`.

**Rule:** never read an SRL apport's availability off a 10x code, and never patch it with a filing-data row: the ledger carries it, on 1109 or 1119.

## Section 13/14 «Conflits d'intérêts et contrats» reaches the deposit

**Context:** a decision taken under a director's conflict of interests obliges the reports of art. 7:103 / 7:231 al. 3 (an NV) and art. 5:77 (an SRL) to be filed *with* the annual accounts of the year it takes effect. The section is on the dashboard's filing checklist (free-text form, key `13` micro / `14` abridged), and both writers emit it.

**Decision — taxonomy-pinned text, `-f` entry point:** `sect/s.13.00.0.ef-rend.xml` (micro) and `s.14.00.0.cd-rend.xml` (abridged) define ONE table, `bas:m109` / `part:m7` / `typ:m33`, carrying `met:str1` (text) or `met:bsb1` (base64 PDF). komptine emits the text on `str1` (paragraph-preserving, the annex-text rule) from `sections["conflicts_of_interest"]`, loaded by `compute_annual_accounts` under the schema's own key (`conflicts_section_key`). ⚠️ The section is imported only by the **`-f`** model entry point — exactly like the bilan social — so `_needs_full_entry_point(data)` (social data OR a conflicts text) decides it at both `_schema_ref` sites. `m07-a-other-formula.xml` and `m07-f-other-formula.xml` carry the same existence assertions, so switching a staff-less filer to `-f` demands nothing else. Absent / empty / `sans_objet` emits nothing and keeps `-a`. The PDF variant (`bsb1`) is deliberately not built: the reports are text, and a binary field would need a file store the section does not have.

## Classes 69/79 are the appropriation: outside 9904/9905, read by section 5

**Context:** summed with the expenses and the income, a booked D 6920 / C 130 or D 694 / C 471 would cut the pre-tax result, the ISoc base (`compute_fiscal_tax`) and 9905 (= the P&L net result), and section 5 would subtract it a second time through 691/2 or 694/7: 9904 ≠ 9905 (blocking CBSO assertion va_04.00.0_0012), and the gap between the appropriation formula's (14) and the balance sheet's 14 would land in a phantom 450/3 through the reconciliation at the end of `compute_annual_accounts`. A dividend or a dotation to the reserves is also not deductible: the tax would be computed on too small a base.

**Decision:** `reports._appropriation_split` takes classes 69/79 (`accounts.is_appropriation_account`) out of the P&L rows and totals; they come back on `PnlReport.appropriation_rows` (69x debit-positive, 79x credit-positive), shown under the result on the P&L page. The balance sheet adds `appropriation_net` to the year's carried-forward result, so it balances with the counterparts on 13x/47x/11x; section 5 reads 69x/79x from the trial balance, and (14) equals the balance sheet's 14. Cadre I adds only what the appropriation moves out of or into 13/14 (691, 694–697 out; 791, 794 in — `biztax._results_equity_flow`): the dotations inside 13/14 reach them through their booked counterpart. A posting on 692 itself goes with the other reserves (6921): section 5 reads the whole 692 prefix.

**Filed years:** a 69/79 line dated in a BNB-filed exercise whose snapshot was frozen before this rule stays in that exercise's result (`year_close.old_form_years`, see `design/core-principles.md`, «A rule changed after a deposit keeps its old form»). A year closed with the rule keeps it once filed: komptine computed and deposited it without the 69/79 lines in the result. A database without 69/79 postings never reaches the split: `tests/test_appropriation.py` compares every figure with the split switched off.

**Not modelled:** tantièmes allocated from the profit (695) can be deductible as directors' remuneration (art. 52, 3° CIR92); komptine leaves every appropriation in the taxable base — the cautious side — and a company that allocates tantièmes handles their deduction by hand.

## Note 6.1.3 reads the write-downs from the 28x9 contras

**Context:** the financial fixed assets are not in the register. Built from the net rubric 28 alone, the note would show a write-down on participations (D 6xx / C 2809) as a lower acquisition value and a disposal (8375).

**Decision:** the write-down column is the 28x9 contras (`is_contra_account` and fourth digit 9: 2809, 2829, 2849 …) at the closing and the opening balance sheet; 8475 (actées) and 8485 (reprises) are their movement, 8525P/8525 the balances, and the acquisition value is rubric 28 gross of them, so 28 = 8395 + 8455 − 8525 − 8555 holds. The taxonomy carries the movements on their own cells (hypercubes HC5/HC7 of `sect/s.06.01.3.cdefhi`, assertions va_06.01.3_0001–0004), which `_FA_FVA_DIMS` emits; the opening «P» cells of the write-down, revaluation and uncalled columns carry `aln:m1` + `rut:m1` like 8395P (HC2). A BNB-filed year keeps the note it was deposited with, without a write-down column. The uncalled amounts (2801, 2821, 2841) stay in the acquisition value.

## 631/4 is a signed rubric

`_emit_section` drops a negative value of a rubric outside `_SIGNED_RUBRICS`. 631/4 «Réductions de valeur sur stocks, sur commandes en cours d'exécution et sur créances commerciales: dotations (reprises)» is `met:am2` with the «(+)/(-)» sign in every model (`sect/s.04.00.0.cd` and `.ef`, taxonomies 23.0 to 26.0), so it belongs to the set: without it, a year whose reversals (6311, 6341) exceed its dotations would be emitted without 631/4 while 9901 counts it, and va_04.00.0_0004 would fail.
