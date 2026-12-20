# Names: the program and the display name

## The program is komptine

The package, the commands (`komptine`, `compta`), the environment variables
(`KOMPTINE_*`), the module paths, the format identifiers (`komptine-doctor/1`,
`komptine-tax-facts/1`, `komptine-statement/1`), the workspace folder
`~/komptine/<slug>/` and its `komptine.db`, the logs, the CLI's help and the API's
documentation for agents (`/guide`, the routes' texts) name the program, on every
deployment. They are what one types or what a program parses: one name everywhere.

## What a person sees: the display name

`KOMPTINE_DISPLAY_NAME` (`branding.py`), « Komptine » by default, names the product
wherever a person reads it:

- the pages: title, menu, the login page, every note and message a template shows, a
  company that has no name yet;
- the messages, whoever prints them (the CLI, the API, a page): `display_name()` in the
  text, `komptine` in a command the text cites (« Exemple does not prepare the return of
  2026-Q3 » on a deployment named Exemple, and still `komptine vat enable-filing`, since
  that is the command it has);
- the generated files: the SAF-T's `SoftwareCompanyName`, `SoftwareID`,
  `SoftwareVersion` (unless the company records its own) and `HeaderComment`; the
  workbook's « Source » line; the Intervat `DeclarantReference`, the name's slug and
  the period, cut to the schema's 14 characters (`komptine2026Q3`, `exemple2026Q3`);
- the HTTP authentication realm and the OpenAPI title.

**Why a setting.** A deployment may carry a name of its own. What its users, and a
read-only reader such as an accountant, see on the screen or in an export keeps that name
whatever version of the program runs underneath.

**What the browser keeps is named after it.** The session cookie (`<slug>_session`), the
cookies that remember the year (`<slug>_year`) and the language (`<slug>_lang`), and the
pages' stored filters (`<slug>_bank_filters`, `<slug>-filing-lang`…) take the name's slug
(`name_slug`: ASCII
letters and digits, `_` between words). A deployment that keeps its name keeps its users
signed in and their filters; one that changes it signs everyone out once, since a cookie
of another name is ignored.

**Plain text, checked at start-up.** Letters, digits, spaces, `-`, `.` and `’`, at most
40 characters, with a Latin letter or digit for the slug. The name goes into XML
attributes, an HTTP header and JavaScript strings: nothing in it needs escaping. Every
entry point refuses to start on another value.

**Not a stored identifier.** A value code reads back keeps the program's name
(`exchange_rates.source = 'komptine seed'`, the Q4 export's `client_listing_nihil_by`).
A note a person reads later (a filing's `vat_submissions.notes`, the basis `komptine
setup` records) takes the display name when it is written. PDFs carry no software name
(the company is their author), nor does the XBRL.

No file is regenerated to be compared with stored bytes: a VAT filing is recorded from
the stored export whose SHA-256 is the uploaded file's (`vat_filing.record_filing`), so
a return exported before an upgrade is recorded after; year-close snapshots hold
figures, and the integrity check compares figures.
