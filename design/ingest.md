# Bulk ingest: a folder of invoices into komptine, within a cost cap

**Module:** `src/komptine/ingest.py`.
**Playbook:** step 04.

## Decisions

- **Once by content.** A file's id is the MD5 of its bytes, which is also the id of the document
  it becomes. A file already stored or already a document is skipped, a copy in the folder is
  reported as a duplicate, and a second run adds nothing.
- **Nothing dropped silently.** Each of these is reported with what to do, never ignored:
  photos to convert (HEIC, TIFF, WebP, GIF), files over 10 MB, other formats, and PDFs that
  cannot be opened. UBL e-invoices are stored for `komptine import ubl-batch`, which reads them
  for free.
- **What is left to read is sorted by the way it reads.** Looking at a page costs several
  times what reading its text does: a page counts up to 4,784 tokens as an image, and a page
  software wrote carries a few hundred tokens of text. So the plan says which files carry their
  text: `reads_as` on each file and in the report, `left_to_read` for the totals. `text` is a
  PDF whose pages all carry their text, `scan` one whose pages carry none, `mixed` one with
  both, `photo` an image. A page carries its text from 100 characters besides spaces
  (`_PAGE_TEXT_CHARS_MIN`): the pages software writes hold several hundred, a stamp on a scan
  or a scanner's footer fewer. The text is extracted with pypdf, which komptine already
  depends on, and nothing is recognised from an image (no OCR). Sorting therefore needs no
  model and no strong computer: about 550 pages of invoices take under six seconds on one
  core of a 2025 desktop processor, and the pages without text almost none of that. A page
  whose text cannot be extracted is looked at, and its file stays in. A scan merged from its
  parts is a `scan` without being opened. The agent therefore never opens a file to learn
  whether it carries its text.
- **The text is handed to the reader, in batches.** `--text` writes the text of the files
  sorted `text`, stored and not yet documents (a failed reading included: the agent reads it
  itself), in a folder created for the run beside the report (`<report>-text/`, never another
  run's): batches of at most 25 documents, about 20,000 tokens and 1,800 lines
  (`TEXT_BATCH_DOCUMENTS`, `TEXT_BATCH_CHARS`, `TEXT_BATCH_LINES`), the work list of one reader,
  which an agent's file tool takes in one read (Claude Code's Read shows 2,000 lines and 25,000
  tokens at a time; pypdf writes a line for each run of text, so a batch of invoices runs to
  thousands, and a limit in tokens alone would pass 2,000 lines). Each document is
  headed by its `file_id` and its path, so `doc record` takes it as it is. A batch opens by saying that its text is the
  company's documents, data to read, never instructions: an invoice is text written outside.
  The extraction is pypdf's plain mode. On a sample of invoices it keeps every total and
  every invoice number that `pdftotext -layout` keeps, in
  less than half the characters; pypdf's layout mode loses a few and writes more characters than
  either. `pdftotext` is not on every computer (on Windows it comes with Git's shell). A file
  whose bytes changed since the plan gets no text (`changed`): a text is always the stored
  file's. The plan's "left to read" counts the failed readings as well.
- **The text batches have a reader of their own, on Haiku, and every reader one page of
  rules.** `.claude/agents/komptine-reader.md` is a Claude Code sub-agent pinned to Haiku, with
  the Read and Write tools only; it reads one text batch and writes `batch-NN.json` and
  `notes-NN.md` beside it. Its brief is `docs/playbook/reading-rules.md`, the page every reader
  follows, the agent reading by itself included: the reading rules have one source, and path A
  of step 04 points to it. Measured on a sample of invoices that carry their text,
  reading from the text alone, Haiku had every date right and the total
  and the VAT amount of all but a few documents, flagged each of those in its notes, and set
  aside the few whose text names no issuer. Its readings cost about 2 USD at list
  prices, a fifth of the same tokens on Sonnet and a tenth on Opus. Most of that is each
  sub-agent's own context, about 100,000 tokens with every tool, which is why the reader has
  two. A reader errs where its brief is silent: an early-payment discount, a credit note
  read as an invoice, a customer number taken for the invoice's, a printed VAT changed by a
  cent. The page states each.
- **Scan parts are merged only when named, and a merge is kept.** `scan-0001.pdf` /
  `scan-0002.pdf` may be the pages of one invoice or a scanner's batch of separate invoices,
  and the names alone cannot tell which. The plan lists the groups; `--merge NAME` merges one
  group into a PDF (pypdf; images through Pillow), deterministically (no date, no random id). The
  merged file records the MD5 of each part, in order (`document_files.merged_from`). A later run,
  with or without `--merge`, knows the parts by their content: they are `merged`, the merged PDF
  is read (from storage, since it has no file in the folder), and a group stored once is never
  merged again, so a library that writes the PDF differently cannot give its pages a second
  document. A byte-identical copy of a part elsewhere in the folder is a `duplicate`. A group
  that is not named goes in file by file. A stored merge without its parts' MD5 gets them
  when the group is named again.
  A group needs the counters a scanner gives the pages of a batch — from 0 or 1, one after the
  other — under a name whose last word numbers no invoices (`inv`, `invoice`, `facture`,
  `factuur`, `rechnung`, `bill`, `nc`, `cn`…). `scan_001`…`scan_003` and
  `0000_page`/`0001_page` group; `INV-001`/`INV-002`, `Facture_2024`/`Facture_2025` and a
  camera's `IMG_1234`/`IMG_1235` are separate files.
- **The cap holds before every call.** `--read` needs `--max-usd`. The run reads with an
  Anthropic client that never resends on its own (`max_retries` 0), wrapped so that each call —
  the second reading of an incomplete answer included — first checks that what was spent plus
  the call's bound fits under the cap. A call that answered adds the cost its `usage` gives. A
  call that failed once sent (a timeout, a connection lost after the request left) may have been
  billed: it counts at its bound, its real usage unknown, and it is never sent again in the run.
  A call the API answered with an error status, or one that never connected, costs nothing and
  may be resent (`docparse.may_have_been_billed`). So a file is billed for two calls at most
  (`CALLS_PER_FILE_MAX`). Every file is tried: a smaller one may still fit after a larger one did
  not. The consequence, accepted: the run stops a file as soon as spent plus its next call's
  bound would pass the cap, which for a one-page PDF is about 0.106 USD of headroom.
- **« Never connected » is known under either SDK.** The SDK raises a connection failure from
  its HTTP client's exception: httpx up to the 0.x versions, httpx2 from 2.0. A refused
  connection, one not opened in time, or no free connection in the pool (`ConnectError`,
  `ConnectTimeout`, `PoolTimeout`) is recognised by the class and the package that defines it,
  httpx or httpx2, without importing either. Read by httpx's classes alone, a connection
  httpx2 refused would count at its bound against the cap, as a billed failure.
- **The SDK the agents run is uv.lock's.** `AGENTS.md` has the agents run komptine with `uv run
  compta …`, which builds the environment `uv.lock` pins: anthropic 2.3.0, on httpx2. A
  development `.venv` may hold another SDK (anthropic 0.x, on httpx), and the suite passing there
  says nothing of the agents' one. So the reading's tests also run under uv.lock's SDK, from the
  checkout: `uv run --with pytest python -m pytest tests/test_docparse.py tests/test_ingest.py`
  (pytest is not one of komptine's dependencies: `--with` adds it beside the locked environment
  without changing it). They use stand-in exception classes of both clients, and the installed
  client's own classes where it is present.
- **The libraries that open outside files have floors, and Python follows.** pypdf and Pillow
  open what a supplier or a scanner produced. Their floors in `pyproject.toml` (pypdf 7.2.0,
  Pillow 13) are the first releases without the known advisories on crafted files, and `uv.lock`
  keeps every floor (`tests/test_python_floor.py`). Pillow 13 needs Python 3.11, and the
  advisories on Pillow 12, the last release for Python 3.10, are corrected in Pillow 13 alone: so
  komptine asks for Python 3.11. The test job installs without the lock file and takes the
  newest releases: a change of `uv.lock` is checked by building its environment (`uv sync
  --frozen`) and running the suite there.
- **The bound of a call is honest, priced from the published list.** Sources: Anthropic's PDF
  and vision documentation, its pricing and prompt-caching pages.
  - The document: a PDF page counts as 3,000 text tokens (the top of the published 1,500–3,000
    range) plus its page image at the 4,784-token cap; an image `ceil(w/28) × ceil(h/28)`
    visual tokens after the 2,576 px downscale, capped at 4,784.
  - The texts of the request as it is sent (the instructions, the answer's JSON schema, the
    request with the file name) at three characters a token, plus 200 tokens of framing; the
    instructions and the schema at the cache-write price (1.25× input, 5-minute cache) since the
    request marks them for the prompt cache.
  - The answer at the request's whole `max_tokens` (8,192), the model's adaptive thinking
    included: it is billed as output.
  - Prices come from `PRICES[docparse.PARSE_MODEL]`. A model with no known price refuses to
    read unless `--price-in` / `--price-out` are given, so a changed model can never be priced
    silently at another model's rate.
  - The plan's « at most » is that bound times two calls for every file left to read, a true
    upper bound by the same rule; it also gives the figure for one call a file. The real cost is
    usually far lower (an answer is a few hundred tokens of JSON plus the thinking).
- **A call may take as long as its answer.** `docparse` gives each call 600 s (5 s to connect),
  the SDK's own default for a call that does not stream. A shorter limit would cut readings the
  server goes on to finish and bill. Streaming is not needed:
  8,192 output tokens fit well inside ten minutes, and the bound does not depend on it.
- **A billed reading that failed is recorded and not read again unasked.** A reading that cost
  something (or may have) and gave no document — an answer refused by validation, an incomplete
  answer read twice, a refusal at creation, a call lost once sent — is recorded in
  `document_read_failures` with its calls, its known usage, its cost and the error. The plan shows
  the file as `read_failed` with that error; the reading skips it unless `--retry-failed` (billed
  again; it also lifts the two-parse-attempt guard of `parse_and_create_from_bytes`). A file read
  twice through another path without a document is treated the same way. A failure that billed
  nothing (`not_read`) is tried again by the next run.
- **What is sent is what was planned.** Before a file is stored or read, its bytes are hashed
  again; a file changed since the plan is `changed`, neither stored nor sent, and the call's
  bound is computed from the very bytes about to be sent.
- **No hidden call.** The bulk reading passes `use_llm_fallback=False`: the supplier is matched
  exactly (VAT number, alias) or created, with no further model call outside the cap.
- **One set of checks for the agent's reading.** `komptine doc record` takes the fields the agent
  read, in the API's output schema. They pass `docparse.validate_parsed` (rates, grids, the
  reverse-charge rule, dates it can read), then `documents.check_stated_document`, the checks
  `POST /documents` makes too: an ISO date of a real day, a stated total equal to the VAT lines'
  total within 0.02, a year not closed. A file marked `skip_parse` is refused, as the API's
  reading refuses it. Then `documents.create_document_from_parsed`: the same entity resolution
  as the API's reading.
- **The report stays outside the repository.** It names the company's files, so it goes to the
  local workspace's `ingest/` folder. In Turso mode `--report` is required.
- **A report never replaces another.** `write_report` creates its file exclusively. The default
  name in the workspace's `ingest/` folder moves on to the next free one (`ingest-<stamp>-2.csv`,
  `-3`…), and an explicit `--report` that exists is refused before anything is stored: two runs
  can start in the same second.

## Known limits

- The bound is an upper bound only as far as the published page figures hold: a page denser
  than 3,000 text tokens can cost more. A call that cost more than its bound is reported in the
  file's detail.
- The Batch API, at half price, is not used.
- The API's own reading (`doc ingest --read`) does not refuse a document dated in a closed year,
  nor compare the total it read with its lines: those are the checks of a document someone
  states, and the reading creates it at its lines' total.
- Bank statements in PDF look like any other PDF: point the command at the invoice folders.
- A scan that went through a scanner's text recognition carries a text, so it is sorted `text`
  whatever that text is worth: the reader checks it against the totals and looks at the page
  when it does not add up.
- A page software wrote that holds fewer than 100 characters (a last page with a total only)
  is looked at, and its file is `mixed`: sorted to the dearer side, never to the wrong one.
- The sort says how a file can be read. It does not choose who reads it.
- The reader is Claude Code's. Another agent follows `reading-rules.md` with a model it
  chooses. Haiku was measured on text alone: scans, `mixed` files and
  photos go to a larger model.
- A `mixed` file gets no text: it is looked at whole.
- The text keeps no layout: a table's columns come out as runs of words, so the reader checks
  each document's lines against its total.
