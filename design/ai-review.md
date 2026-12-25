# AI Document↔Entry Review (Sanity tab)

## Decision

Add a **semantic**, human-in-the-loop control that a superuser/user launches from the
Sanity tab: draw a **random sample** of document↔entry links, have **Sonnet 5 re-read
the original source document** from R2, and reconcile it against how the booking was
actually recorded — amount, provider, addressee, date, VAT, GL account, document type.
Each pair gets a structured verdict (`ok` / `suspect` / `wrong` / `unverifiable`) with
`error_types` and per-field detail. Suspect/wrong pairs are surfaced for a human to
confirm. Nothing is auto-corrected.

Module `ai_review.py`; tables `ai_document_check_runs` / `ai_document_check_results`;
dashboard routes `POST /dashboard/sanity/ai-check` (launch) and
`GET /dashboard/sanity/ai-check/{run_id}` (read back a past run).

## Why

`audit.py` already runs ~28 checks, but every one is **mechanical** — it ties out
*amounts* (over/under-allocation, bank-vs-document totals, balanced entries). None of
them can tell whether *this document actually belongs to this entry*. The failure modes
that slip past arithmetic are exactly the AI/matching false positives:

- a **mis-parse** at import (the first LLM read the wrong total/supplier) — invisible to a
  field-vs-field check because both sides trace back to that same parse;
- a **wrong attachment** (two similar invoices from one supplier matched to the wrong
  payment) — the amounts still tie out;
- a **wrong addressee** — an invoice billed to another company or to a private
  individual, booked into this one. It does not support the booking, and no amount check
  sees it.

Re-reading the *actual document* with an independent second model catches all three,
because it does not trust the stored fields — it reads the source and compares.

## Key choices

- **AI is triage, not truth.** The verdict is a *candidate for human review*, never an
  automatic correction. The control writes only its own findings; it never touches a
  booking. This keeps the human as final arbiter — the point of the feature is to catch
  AI mistakes, so a second AI pass earns trust only by pointing a human at the suspects.
- **Random + seeded.** A run stores its `seed`, `universe_size`, and `sampled_n`, so the
  draw is reproducible and the control can be repeated: a random sample with human
  confirmation gives an error-rate estimate of the bookings. Each launch uses a
  fresh random seed so repeated runs cover different pairs.
- **Re-read the document, not the parsed fields.** Sending the file is what makes the
  check able to catch parse errors. The document already goes to the Anthropic API at
  import (`docparse.py`); its booking does not, and the review sends it too (the entry, and
  the bank line's counterparty, amount and communications), which the README states under
  « What leaves your computer ». Non-PDF/JPEG/PNG files, a
  missing `file_key`, or an object missing in R2 degrade to `unverifiable` (with a reason)
  rather than failing the run.
- **Synchronous, bounded.** The launch runs the model calls concurrently (bounded by
  `CONCURRENCY`) and returns the full run + findings in one request — mirroring the
  existing await-with-spinner `/sanity/checks` pattern. `MAX_SAMPLE` caps pairs per run to
  bound cost and request time. (A Message-Batches path is the natural future optimisation
  for very large runs; the `runs.model` / status columns already leave room for it.)
- **Superuser and `user` only.** A `fiscaliste` cannot start a scan that costs API calls: the
  auth middleware refuses the role, and the handler checks `is_fiscaliste` as defense-in-depth.

## Structured output

The model is forced to a JSON schema (`output_config={"format": {"type": "json_schema",
...}}`, the same mechanism `docparse.py` uses): a `verdict`, a `confidence`, a `checks`
object with one `{status, document_value, booked_value, note}` per field, an `error_types`
array, and a one-line French `summary`. Unparseable / off-schema responses degrade to
`unverifiable`.
