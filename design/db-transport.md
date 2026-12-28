# Database Transport & Console Runner

## Two transports to one Turso database

### Problem

komptine talks to Turso through the native `libsql` extension, and the wheel does
not exist for Windows: an install there can import the package but never open a
connection. A second problem sits next to it: switching companies in one shell by
sourcing a different `.env` leaves behind whatever keys the second file does not
set — the intercompany URL, the R2 bucket, an API key — and a cached connection
keeps serving the previous company.

### Decision

`komptine.turso_http` implements the raw connection surface `komptine.db`'s wrapper
consumes, over Turso's official HTTP `/v3/pipeline` protocol. One server-side
stream (the *baton*) carries the connection and its transactions across calls;
a `get_autocommit` probe rides along with **every** request, so
`in_transaction` is the server's answer rather than a client-side guess.

The transport is chosen by `komptine.db._connect_raw`, governed by
`KOMPTINE_DB_TRANSPORT`:

- `auto` (default) — the native extension whenever it is installed; **HTTP only
  on Windows** when it is not. Anywhere else a missing extension raises. A
  Linux server must never drift onto a transport with different transaction
  and recovery behaviour because a wheel broke after a Python upgrade — that
  would be a silent fallback under every live session.
- `http` / `native` — force one; `native` without the extension raises.
- Anything else raises rather than picking one.

`komptine.console` (`compta <société> <commande komptine>`, or `--python script.py`)
is the runner that makes the environment explicit: it loads `<société>.env`
from the repo root by name (never a path), **deletes every inherited company
variable first** (the prefixes of `console._PREFIXES`: `TURSO_`, `R2_`,
`INTERCOMPANY_`, `KOMPTINE_`, `ANTHROPIC_`, `GITHUB_` …), refuses duplicate keys and a company whose database equals its
intercompany counterparty, never executes the file as a script, never prints a
value, and closes the cached connection when the command ends.

### What differs from the native path — and is deliberate

- **Transactions are not a difference.** The native client opens an implicit
  transaction too: libsql-python's `connect()` defaults to
  `isolation_level="DEFERRED"` and sends `BEGIN` before an `INSERT`, `UPDATE`
  or `DELETE` while the connection is in autocommit, and its `in_transaction`
  is the server's answer, piggybacked on every request (read in its source,
  0.1.0 to 0.1.11, with libsql 0.9.10 to 0.9.22; not observed on the server).
  The HTTP transport mirrors `sqlite3`'s legacy behaviour, which is the same
  (it also counts `REPLACE` and a statement behind a leading comment): an
  implicit `BEGIN DEFERRED` before the first DML, held on the server until
  `commit()`, and **`close()` rolls back whatever was never committed**. A write path that
  forgets `conn.commit()` loses its writes when the command ends; on the
  server it loses them when the request ends, since each request has a
  connection of its own that is rolled back when given back (see the section
  below). "Always `conn.commit()`" is the documented contract; the risk sits in
  ad-hoc `--python` scripts, which is why the runner's help says so.
- **Ambiguity is never retried.** A transport failure, a non-200 reply or an
  unreadable body marks the connection unusable and every later call —
  including `commit()` — raises "outcome is unconfirmed". The command is
  restarted after checking the remote state. The native wrapper's
  reconnect-and-replay is exactly what must *not* happen to a write whose
  transaction may or may not have landed.
- **Idle streams.** Turso reaps a stream after a few seconds of inactivity. The
  native wrapper reconnects and replays; the HTTP transport reopens a stream
  and resends **only when no transaction was open** — the server refused the
  whole pipeline, so nothing ran and nothing is lost. Inside a transaction the
  same rejection is fatal ("transaction lost") and never resent.
- **Messages avoid the wrapper's markers.** `komptine.db._is_protocol_error`
  matches substrings such as `stream expired`, `baton`, `hrana` and then
  rebuilds the connection and replays the statement. The transport's messages
  are worded around them and the server's error code is logged, never
  interpolated — a test pins that none of its messages matches.
- **Parity, not more.** Parameter adaptation (`Decimal` → `str`) still happens
  in the wrapper; unsupported parameter types raise `TypeError` exactly where
  the native client would reject them. The cursor mirrors the native one
  (`fetchone`/`fetchall`/`description`/`lastrowid`/`rowcount`) and iterates
  its rows.
- **A cursor iterates on every transport.** `komptine.db`'s cursor
  wrapper iterates whatever cursor the transport returns through `fetchone`,
  as `sqlite3`'s cursor does, so `for row in conn.execute(…)` — code written
  and tested on SQLite — runs on Turso too. A test runs `komptine doctor`,
  `doctor done`, `GET /doctor` and `doc ingest --plan` through the wrapper over
  a local SQLite file.
- **Rows read like `sqlite3.Row`.** Both remote transports return `db._LibsqlRow`,
  which finds a column whatever the case of its name, the first match winning,
  as `sqlite3.Row` does. Every test runs on `sqlite3.Row`, and SQLite names
  `SELECT KEY …` after the declared column (`key`): a case-sensitive row would
  make an export fail on the server only (`tests/test_libsql_rows.py`).
- **A script raises its failing statement on every transport.**
  libsql-python's `Connection.executescript` drops the error of the script it
  ran (`let _ = …`, every release from 0.1.0 to 0.1.11, read in its source);
  its cursor's `executescript` raises it. libsql runs a script as one batch
  whose every step waits for the previous one to succeed, so through the
  connection a failing statement would stop `init_db` half way through
  `schema.sql` without a word, and `komptine db init` would go on to the migrations.
  The wrapper therefore runs a script through
  the raw cursor: `sqlite3`'s runs it as its connection does, and the HTTP
  transport's cursor has an `executescript` that calls the connection's. The
  error reads `` Hrana: `api error: `SQLite error: …`` ``: libsql reports a
  script's first failing statement with the server's message alone.
  Every statement of `schema.sql` is `CREATE … IF NOT EXISTS`, which cannot fail
  over a database that holds the object already. A failing statement stops
  `komptine db init` with its error, before the migrations.

### Non-goals

The server never uses this transport, and it is not a performance path: every
statement is one HTTPS round trip plus the autocommit probe, with no
render-scoped cache of its own (that stays in `RenderCacheConnection`).

## Local mode — one SQLite file per company

### Problem

Someone who runs komptine on their own computer, with an AI agent doing the books,
should not need a Turso database and an R2 bucket before the first command: two
accounts, two credentials, and a network round trip on every statement, for data
that never leaves one machine.

### Decision

`KOMPTINE_DB_PATH` names a SQLite file; when it is set, `db.get_connection()`
returns `connect_local(path)` — a **new `sqlite3` connection per call**, which
the caller's `close()` really closes. The API test suite runs every route on the
same kind of connection, so the code paths are the tested ones. Each connection gets `PRAGMA foreign_keys=ON`,
`journal_mode=WAL` (the dashboard reads while a CLI command writes) and
`synchronous=NORMAL`; the 15 s busy timeout makes a second writer wait for the
first instead of failing at once. `KOMPTINE_FILES_DIR` names the documents folder
behind the same `storage` functions as R2 (the file under its MD5 key, its
original name and type in `.meta/<key>.json`, written through a temporary file
and `os.replace`). The R2 client is cached with the settings it was built from:
a process that serves a second company (`db._invalidate_cache()`, then the other
environment) gets another client.

- **Never both.** A company has one database and one file store: both
  `KOMPTINE_DB_PATH` and `TURSO_DATABASE_URL`, or both `KOMPTINE_FILES_DIR` and the
  `R2_*` variables, raise instead of picking one silently.
- **A missing file is an error,** not a fresh empty database: only
  `komptine setup` creates one.
- **`RenderCacheConnection.close()` delegates** to the wrapped connection:
  a no-op on the shared Turso wrapper, a real close on the per-request
  SQLite connection.
- **The workspace** (`komptine.workspace`, `komptine setup <slug>`) is a folder
  outside the repository — `~/komptine/<slug>/` or under `KOMPTINE_WORKSPACES` —
  holding `.env`, `komptine.db`, `files/`, `logs/`, `backups/`, `users.json` and
  `decisions.md`. Setup refuses:
  - a folder a cloud service synchronises — syncing an open SQLite file can
    corrupt it. Every folder above the workspace is read (iCloud, OneDrive,
    Dropbox, Box, Nextcloud/ownCloud, pCloud, macOS `CloudStorage`, and Google
    Drive's roots in English, French, Dutch and German: `My Drive`/`Mon
    Drive`/`Mijn Drive`/`Meine Ablage`, `Shared drives`/`Drive partagés`/
    `Gedeelde drives`/`Geteilte Ablagen`), names compared NFC as macOS
    decomposes them, and on Windows the drive's label, since Google Drive and
    pCloud mount a drive of their own. The workspace's own folder is the slug,
    a company's name, and is not read: a company called `box` is not a sync
    folder. On Windows the folders the clients declare are read too,
    since a synchronised folder need not carry a service's name:
    OneDrive's own, from the variables it sets (`OneDrive`,
    `OneDriveCommercial`, `OneDriveConsumer`: a moved or renamed folder keeps
    them); the one where it syncs the organisation's SharePoint and Teams
    libraries, `%USERPROFILE%\<Organisation>\<Site> - <Library>`, the
    organisation being the one the work folder `OneDrive - <Organisation>`
    names; and every sync root a client registered with Windows' Cloud Files
    API (`HKLM\…\Explorer\SyncRootManager`: OneDrive and its libraries,
    Dropbox, Box, iCloud, Proton Drive…). Not detected: macOS iCloud « Desktop
    & Documents », which syncs `~/Desktop` and `~/Documents` in place, under
    their usual names — no name or setting setup can read reliably says so, so
    playbook 01 has the agent ask before choosing a folder there;
  - a network share — a UNC path (`\\server\share`, `\\?\UNC\…`) or a mapped
    network drive on Windows: SQLite's WAL keeps its index in memory shared by
    the processes of one computer, so two computers could write the file at
    once. The path is read as written, never resolved (that would contact the
    server). A network mount on macOS or Linux is not detected;
  - a git checkout (a `.git` folder or file above it): the companies' files
    never sit in a code repository;
  - on Windows, a folder outside the user folder (`%USERPROFILE%`).
    A Windows folder inherits the access list of the folder above it, and only
    the user folder admits no other account than its owner's (besides the
    system and the administrators); by default `C:\` and a data drive let every
    account of the computer read the folders below them and change them — the
    books, the documents, `.env`, and `users.json`, where a superuser can be
    added. Setup refuses rather than set an owner-only list with `icacls`:
    it edits no access list, and a FAT or exFAT drive could not hold one;
  - a slug whose `<slug>.env` the repository already holds (a Turso company).
    `compta <slug>` loads the repository's `<slug>.env` or the workspace's
    `.env`, and refuses when both exist, naming both: it never picks a
    database for the human.

  The workspace is its owner's alone: setup makes its folders 0700 and its
  files 0600 (the database is created 0600 before SQLite opens it, so its
  `-wal`/`-shm` get the same mode), the root too when setup creates it, and
  closes them again on each run; `db backup` writes 0600. POSIX only — on
  Windows the user folder's access list, which a workspace must lie under,
  keeps other accounts out. A re-run
  records the identity through `company.set_company` (audited): a VAT number
  recorded for another company than the numbers given is removed, with the
  own entity's copy and komptine's VAT filing mode (a company without a VAT
  number files no return; refused once komptine recorded a return).
- **Serving.** In local mode `komptine serve` binds 127.0.0.1 with one worker, logs
  to the workspace, admits only the loopback host names (`TrustedHostMiddleware`
  — a page that rebinds its own domain to 127.0.0.1 is refused), allows no
  cross-origin caller by default (not even the Turso servers' default origin),
  and — on the loopback alone: bound to it, with loopback host names only — sets
  the session cookie without `Secure` (plain http on 127.0.0.1) and prints a
  one-time login link. Binding another address, or admitting another name in
  `KOMPTINE_ALLOWED_HOSTS` (a reverse proxy's), needs a user in the users file and
  makes it a server: Secure cookie, no link printed, and every address
  (`0.0.0.0`) needs `KOMPTINE_ALLOWED_HOSTS` (`design/auth-and-sessions.md`).
- `komptine db backup` copies the live file with SQLite's online backup API.
- **A non-editable install carries its migrations and chart.**
  `pip install .` builds a wheel of `src/komptine` alone, while `migrations/` and
  `data/pcmn_accounts.csv` sit at the checkout's root. The wheel force-includes the
  two (hatch's `force-include` in `pyproject.toml`) as `komptine/migrations` and
  `komptine/data/pcmn_accounts.csv` — never anything else under `data/`. `db.shipped_path`
  finds them for every caller (`db init`, `serve`, `setup`, `accounts seed`,
  `POST /accounts/seed`): the package's copy first, else the checkout's root.
  `db.migrate()` raises on a folder that does not exist instead of returning an empty
  list, and `setup` names the two paths and asks to install the product again.

### Non-goals

Local mode changes nothing for a Turso instance: a shared connection, and `serve`'s
server defaults (0.0.0.0, three workers, `/var/log/komptine`, its CORS origin).

## One connection per request on the server

### Problem

A connection holds one transaction from its first write until a commit or a rollback. If
the requests of a uvicorn worker shared one connection, they would share a transaction:

- a handler that writes and then fails leaves its writes pending, and the next commit,
  whichever request makes it (a session's `last_seen_at` refresh, the bearer token's
  `last_used_at`), persists them: `PATCH /documents/{id}` writes the metadata and its
  audit row before `set_not_invoice_or_assimilated` can refuse;
- one request's `ROLLBACK` (`auto_book_bank_to_account` on an error) drops another's
  pending writes while that one answers 200, and an explicit `BEGIN` left open makes
  the next request's `BEGIN` fail.

Bookkeeping on one shared transaction cannot repair this: rolling back a failed request
means retiring the connection under unrelated requests in flight, and a `ROLLBACK`,
`ROLLBACK TO` or `RELEASE` of one request still drops or keeps another's writes. A
transaction per request is the only isolation.

### Decision

A small **pool per worker process** (`db._Pool`), used by the server only:

- `api._RequestConnection` is the outermost middleware, inside Starlette's
  `ServerErrorMiddleware` only (which never touches the database). It lends the
  request a connection before anything else runs and sets it as
  `db.request_lease`, a context variable that Starlette's threadpool,
  `asyncio.to_thread`, streaming bodies and background tasks inherit: every
  `get_connection()` of the request returns that connection, so the auth
  middleware's session refresh and bearer `last_used_at` are
  written on the request's own connection too. A test pins the order.
- The connection is **given back once the whole response has been sent**, body
  and background tasks included. A transaction still open is rolled back, and
  logged with the method, path and status. That includes a request that
  answered 2xx/3xx without committing: its writes are lost, and the log line
  names it.
- A connection in an **unknown state is closed and dropped**, never lent again,
  never retried: the wrapper gave up on it (a protocol error that persisted
  through the reconnects, an interrupted statement, a protocol error during a
  commit — `_LibsqlConnectionWrapper._uncertain`), the HTTP transport marked it
  unusable after an ambiguous outcome (`turso_http.Connection.unusable`), or
  its rollback raised or left a transaction open. Closing rolls back on the
  server too. The next request opens a fresh connection.
- **`conn.rollback()` exists on the wrapper**, as on `sqlite3.Connection`: the
  error paths that undo a half-done change call it. A protocol error during it
  means the stream took the transaction with it, so the connection is rebuilt and
  marked uncertain and nothing is raised: the caller's own error surfaces. One
  test checks that every method the code calls on a connection exists on the
  wrapper, since the suite itself runs on sqlite3.
- Connections are opened on demand, up to **`KOMPTINE_DB_POOL_SIZE`** (default 4)
  per worker. A request that finds none free polls, without blocking the event
  loop, for up to **`KOMPTINE_DB_POOL_TIMEOUT`** seconds (default 30), then
  answers **503** with `Retry-After: 5`; nothing ran. A value that is not a
  positive number raises. Shutdown (the lifespan) closes the pool.
- Once given back, the request's lease is emptied: a thread that outlived its
  request and calls `get_connection()` gets an error, never another request's
  connection.
- The **auth middleware runs its database work in a worker thread**
  (`run_in_threadpool`). With separate connections its writes wait for another
  request's write to end; on the event loop that wait would freeze the worker, and
  the request holding the lock needs the loop to be given back: the bearer request
  would fail "database is locked".
- `/static/` requests borrow nothing. Without `TURSO_DATABASE_URL` (the tests'
  per-call connections, a local SQLite database opened per call) there is no
  pool. Outside a request — the CLI, scripts, the startup checks —
  `get_connection()` returns the process's cached connection.

`tests/test_request_rollback.py` runs the app with `db._connect_raw` opening a
separate `sqlite3` connection to one temp-file database each time, as
independent as Turso connections; run against one shared connection instead,
every test of a failed request or of two concurrent ones fails.
`tests/test_turso_http.py` gives pooled connections back over the fake HTTP
server (ROLLBACK sent once, never COMMIT, never retried).

### What it does not do

- **Within one request**, its own later commit persists what it left pending.
- **Writers wait for each other inside a worker too**, as two workers do:
  SQLite has one writer. An `async` dashboard handler that writes on the
  event loop thread can still wait there for another request's write; if that
  request needs the loop to end (being given back), the wait lasts until the
  wrapper's busy retries give up.
- A request holds its connection for its whole life, waits that are not
  database work included (document parsing, the AI review): they count against
  `KOMPTINE_DB_POOL_SIZE`.
- The native wrapper's reconnect-and-replay after a stream failure inside a
  transaction drops that transaction's earlier writes (a statement the
  server refused does not reconnect: see the next section).
- Not observed on the live Turso server: the tests use `sqlite3` connections
  and the fake HTTP server.

## A statement the server refused is not a lost stream

### Problem

The native client raises the server's refusal of a statement as a Hrana
*stream error*, the Debug form of the server's `Error { message, code }`
(libsql's `HranaError::StreamError`, which libsql-python raises as a
`ValueError`; read in their sources):

    Hrana: `stream error: `Error { message: "SQLite error: duplicate column name: revoked_at", code: "SQLITE_UNKNOWN" }``

The `hrana` marker alone reads it as a wedged connection, and a reconnect is the wrong
answer: `_execute_with_retry` would reconnect three times, replay a statement that fails
the same way each time, then give the connection up (`_uncertain`,
`_invalidate_cache()`). A reconnect is a new stream, and closing the old one
rolls back its transaction, so a caller that carries on past the error would commit
without what it ran before, and nothing would report the loss. Such callers exist:
`apply_migration`
tolerates "duplicate column name", "already exists" and an `ALTER TABLE`'s "no
such column" (a RENAME or DROP COLUMN that already ran) — any other statement's
"no such column" is a misspelt column, raised before the migration is recorded;
`accounts.seed_accounts` skips a code it already holds on `IntegrityError`; an
`except OperationalError` fallback for a table an older database lacks does the same.

### Decision

`db._statement_error_code` reads the server's code from the stream error. The
statement's codes are those the HTTP transport raises as statement errors
(`turso_http._STATEMENT_ERROR_CODES`, whose `BLOCKED` the read-only exclusion
already raises at once): an SQLite result code (`SQLITE_…`; libsql-server
names SQLITE_ERROR `SQLITE_UNKNOWN`), `SQL_INPUT_ERROR` — an SQLite error
SQLite places at a token, worded `SQL input error: … (at offset N)`: a syntax
error, `no such column` and `table … already exists` (SQLite's error offset,
checked with 3.50.4), two of the errors `apply_migration` tolerates — and
`ARGS_INVALID`. A script (libsql's `execute_batch`, behind `executescript`)
reports its first failing statement as an API error with the server's message
alone, `` Hrana: `api error: `SQLite error: …`` ``; `db._is_statement_error`
takes that form as the statement's too — an HTTP status reads
`` api error: `status=… `` — and, without a code, only its message can name a
constraint. Such an error:

- is not a protocol error: no reconnect, no replay, and the connection is not
  marked uncertain — it stays cached, or goes back to the pool;
- is raised at once as the `sqlite3` exception SQLite raises, its message kept
  whole (callers match its text): `SQLITE_CONSTRAINT` is an `IntegrityError`,
  a trigger's `RAISE(ABORT, …)` too, so the closed-year guards raise the same
  exception on Turso and on SQLite, and anything else an `OperationalError`;
- on `SQLITE_BUSY`, keeps the backoff retry on the same connection: the
  statement did not run;
- on `commit()` alike: a deferred constraint that fails the COMMIT leaves the
  transaction open, as SQLite does, and the pool rolls it back.

Everything else keeps the reconnect: an HTTP status, such as the server's
answer on a stream it reaped,

    Hrana: `api error: `status=400 Bad Request, body={"message":"The stream has expired due to inactivity","code":"STREAM_EXPIRED"}``

a transport failure (`http error`), a closed stream, and a stream error whose
code is the server's own state (`TRANSACTION_TIMEOUT`, `PROXY_ERROR` …). The
auth and read-only refusals are told apart before all this (`_is_auth_error`,
`_is_readonly_error`).

`tests/test_db.py` runs the wrapper over a fake native stream on a SQLite
file, which words its errors as the native client does and rolls back its
transaction when a reconnect closes it.

The HTTP transport has no such confusion: it reads the code of each result
the server returns, raises a statement error as `sqlite3`'s with the server's
bare message, which carries none of the wrapper's markers, and marks the
connection unusable on any other code — closed, never replayed. A test pins it
through the wrapper. This includes errors inside an HTTP batch: if the server
reports a lost transaction in a batch step, a later commit refuses to report
success. A constraint error in a step leaves the transaction available for rollback.

### What it does not do

- A stream failure inside a transaction reconnects and replays (see
  above), and a stream error with any other code counts as one: a
  `TRANSACTION_TIMEOUT` loses the transaction on the server too.
- The tests use the fake stream, with errors worded as in the libsql sources.

## Migrations

`schema.sql` is the starting state of a database. `migrations/500_first_rows.sql`, the
first file, adds the rows a new database starts with; a later change of the schema is a
new file numbered from 501, and the same change in `schema.sql`. `migrate` applies the
files in the order of their names and records each in `_migrations` by its file name, so
a file keeps its name once a database has run it.

`schema.sql` cannot change a table a database already holds, and no file adds a column
of the first schema. So before it changes anything, `migrate` refuses a database that
holds recorded migrations, but not the first file, and lacks a column `schema.sql` has;
it names the missing columns. The check allows columns added by migrations and absent
tables that a pending migration creates. If a table exists with missing columns,
`CREATE TABLE IF NOT EXISTS` cannot repair it, so the column check still applies.
A missing migrations folder raises an error to prevent a false report that the database is up to date.

## A database behind the code

### Problem

Only `komptine db init`, `komptine serve` and `komptine setup` apply migrations. Updating
komptine without running one of them leaves the database without what the new migrations
add, and the first command that reads it would fail on SQLite's own words (« no such
column: … »), with a traceback and nothing to say what to do.

### Decision

When a command fails on a missing column or table (« no such column », « no such table »,
« … has no column named », raised or behind the command's own message), the `komptine`
command (`cli._KomptineGroup`) reads the migrations the database has not recorded
(`db.pending_migrations`, read only). If any, the error becomes a message that counts them, names the first and the
last, and says that `komptine db init` applies them. The migrations are read only after
such a failure, so a current database costs nothing, and the error of a database up to date
stays the one shown. A migration that fails while it is being applied is its own error,
never a database behind: running `db init` again would fail the same way.

### What it does not do

It does not check the database before each command: one that reads nothing a missing
migration adds runs. Nor does it apply anything: `db init` run from a newer
checkout on a Turso database a server uses would change the schema under the server's
older code, so the message names both ways and the operator chooses.

## Output in UTF-8

Help pages and messages hold « ↔ » and « → ». A Windows pipe, as an agent's tools run a
command, gives Python the ANSI code page (cp1252), which has neither: `komptine --help`
would raise UnicodeEncodeError and print nothing. Both entry points, `komptine` and
`compta`, first switch the output and the errors to UTF-8 when they are in another encoding
(`utils.utf8_output`), each stream keeping its own handling of errors. A console, already
in UTF-8, is left as it is, and no `PYTHONIOENCODING` is needed.

## Loading a company's environment

The env files may use `export KEY=value` lines, so sourcing one exports its variables to child
processes; a program that parses the files instead strips the leading `export `. `set -a`
sourcing is harmless either way:

```bash
set -a; source <company>.env; set +a
python3 -c "
from komptine.db import get_connection
conn = get_connection()
# ... queries ...
conn.close()
"
```

To switch companies mid-session, drop the cached connection, then source the other env:

```bash
set -a; source <other-company>.env; set +a
python3 -c "
from komptine.db import get_connection, _invalidate_cache
_invalidate_cache(); conn = get_connection()  # the other company
"
```

`compta <company> <komptine command>` (`komptine.console`) does the same for one command, after purging
every variable a company env file sets, and needs no sourcing.
