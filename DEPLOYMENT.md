# Deployment Guide

This guide covers everything needed to deploy komptine on your own
infrastructure. komptine is a Belgian double-entry accounting system
with a web dashboard and a REST API.

To keep one company's books on your own computer, you do not need any
of this: `komptine setup` creates a local workspace (a SQLite file and a
documents folder) — see the Quick install in [`README.md`](README.md).

A server is for a company's own books, shared between its people and its
accountant. Keeping the books of other companies as a self-employed
activity is reserved in Belgium to registered professionals (law of
17 March 2019 on the professions of accountant and tax adviser, art. 3
and 5): hosting komptine for others does not replace that registration.

## Prerequisites

- A Linux server (Ubuntu recommended) with a public IP
- Python 3.11 or later
- A reverse proxy that handles TLS (Caddy, nginx, etc.)
- DNS A record pointing to your server
- Ports 80 and 443 open

## External services

komptine relies on three external services. You will need accounts with
each provider before deploying.

### Turso (database)

The database is hosted on [Turso](https://turso.tech), a managed
libsql service. There are no local database files in production.
Create a database on Turso and note the URL and auth token.

### Cloudflare R2 (file storage)

Source documents (PDFs, images) are stored in
[Cloudflare R2](https://developers.cloudflare.com/r2/), an
S3-compatible object store. Create a bucket and generate an API
token with read/write access to it.

If R2 is not configured, the application still runs but file
upload and download operations will fail. Document metadata
(amounts, dates, VAT lines) is stored in the database regardless.

### Anthropic (document parsing)

Optional. With `ANTHROPIC_API_KEY` set, komptine sends documents to
the [Anthropic API](https://docs.anthropic.com/) to read their
invoice data: « Parse with AI » on the upload page, « Re-parse with
AI » on a document's page, the Sanity tab's AI review, and
`komptine doc ingest --read` (within its `--max-usd`). The AI review
also sends the booking beside each document: its entry, and the
payment's counterparty, amount and communication. The entity fuzzy
match uses the API too, only when `KOMPTINE_ENTITY_LLM` says so (off
by default): it sends the counterparties' names, aliases and VAT
numbers. Without the key those buttons do not work, but manual
document entry still functions.

---

## Environment variables

### Required

| Variable | Provider | Description |
|---|---|---|
| `TURSO_DATABASE_URL` | Turso | Database URL, the `libsql://` address Turso gives your database (written `libsql://db.example` in this guide) |
| `TURSO_AUTH_TOKEN` | Turso | Auth token for the database |
| `KOMPTINE_SECRET_KEY` | — | Not used: sessions are DB-backed and revocable. Safe to leave set; safe to omit. |

### File storage

| Variable | Provider | Description |
|---|---|---|
| `R2_ENDPOINT_URL` | Cloudflare | R2 S3-compatible endpoint (e.g. `https://<account-id>.r2.cloudflarestorage.com`) |
| `R2_ACCESS_KEY_ID` | Cloudflare | Access key for R2 |
| `R2_SECRET_ACCESS_KEY` | Cloudflare | Secret key for R2 |
| `R2_BUCKET_NAME` | Cloudflare | Bucket name |

All four must be set for file operations to work. If any is missing,
uploads and downloads return an error but the rest of the application
is unaffected.

### Optional

| Variable | Provider | Description |
|---|---|---|
| `ANTHROPIC_API_KEY` | Anthropic | Enables AI-powered document parsing from uploaded PDFs and images |
| `KOMPTINE_ENTITY_LLM` | Anthropic | The model the entity fuzzy match asks when exact VAT and alias matching fail: `off` (the default), or `anthropic` (billed, needs `ANTHROPIC_API_KEY`; it sends the counterparties' names and VAT numbers) |
| `GITHUB_ISSUES_TOKEN` | GitHub | Enables the *Feedback* page and `POST /issues` endpoint, with `KOMPTINE_ISSUES_REPO`. Must be a personal access token with `repo` scope on the repository where issues should be created |
| `KOMPTINE_ISSUES_REPO` | GitHub | The repository (`owner/name`) where feedback becomes issues. It must be private: a public one is refused, since feedback holds what users wrote about the books |
| `KOMPTINE_USERS_FILE` | — | Path to the users JSON file (default: `users.json` in the working directory) |
| `KOMPTINE_AUTH` | — | `1` on a server: authentication is required, and with no user every request is refused (fail closed). `0` disables authentication entirely (local development). Unset, `komptine serve` outside local mode refuses to start without users |
| `KOMPTINE_BASIC_AUTH` | — | Set to `1` to accept HTTP Basic credentials. Off by default: the dashboard uses its login form and integrations Bearer tokens |
| `KOMPTINE_ALLOWED_ORIGINS` | — | Comma-separated list of the origins allowed to call the API from a browser (CORS). Unset, none is: a dashboard that komptine serves itself is on the same origin and needs none |
| `KOMPTINE_DB_POOL_SIZE` | — | Database connections per worker process, one per request in flight (default: `4`). See `design/db-transport.md` |
| `KOMPTINE_DB_POOL_TIMEOUT` | — | Seconds a request waits for a free connection before answering 503 (default: `30`) |
| `KOMPTINE_DISPLAY_NAME` | — | The name the deployment shows: the pages, the messages, the software fields of the files it generates (SAF-T, the workbook's « Source », the Intervat references). Default « Komptine ». Plain text: letters, digits, spaces, `-`, `.` and `’`, at most 40 characters; anything else stops every start. The session cookie and the pages' stored filters are named after it (`<name>_session`), so changing it signs everyone out once. See `design/naming.md` |
| `KOMPTINE_VAT_CLAIM_DIR` | — | Absolute path to this company's private VAT claim dossiers, with a subdirectory per chargeability year. Give the service read access. [Layout and contents](design/vat.md#preparing-a-vat-claim) |
| `KOMPTINE_LOG_FILE` | — | The server's log file (default: the workspace's `logs/` in local mode, else `/var/log/komptine/<company>.log`, whose folder the service's user must be able to create) |
| `KOMPTINE_LOG_LEVEL` | — | The log lines a command prints on the console: `WARNING` (the default: warnings and errors), `INFO` or `DEBUG` for more. `compta <slug>` reads it from the company's env file. `serve` keeps its own levels |

---

## Installation

```bash
# Clone the repository
git clone <repository URL> ~/app
cd ~/app

# Create a virtual environment and install
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Database initialization

Initialize the schema and seed the Belgian chart of accounts (PCMN):

```bash
export TURSO_DATABASE_URL="libsql://db.example"   # your database's URL
export TURSO_AUTH_TOKEN="..."

komptine db init --company "Your Company Name"
komptine accounts seed
```

`db init` creates all tables and applies pending migrations.
`accounts seed` loads the standard Belgian PCMN account plan. Both
commands are idempotent and safe to run again: `accounts seed` adds the
missing codes and never changes an existing account. It lists the accounts
that keep a label whose code means something else in the chart (691,
680/689, the 28x depreciation labels …); relabel those, and check what was
posted on them, rather than letting the new codes sit beside them.

## User management

Authentication is file-based. When a `users.json` file exists with
at least one user and `KOMPTINE_AUTH` is not `0`, all routes except
`/health` require a login. Set `KOMPTINE_AUTH=1` on a server: if the users
file then goes missing or empty, every request is refused instead of the
dashboard opening to everyone.

```bash
# Create users (prompts for password)
komptine auth add-user admin --superuser
komptine auth add-user bookkeeper
komptine auth add-user accountant --role fiscaliste   # annual-accounts-only viewer
komptine auth add-user reader --role lecteur          # read-only API reader (below)

# List and remove users
komptine auth list-users
komptine auth remove-user bookkeeper

# Change an existing user's role
komptine auth set-role accountant fiscaliste
```

Passwords are hashed with PBKDF2-SHA256 (600,000 iterations). The
file is stored outside the repository (by default `users.json` in
the working directory, or wherever `KOMPTINE_USERS_FILE` points).

**Roles:**

- **Superuser** — full access to all dashboard pages including
  financial statements, journal, ledger, fixed assets, VAT, and
  sanity checks.
- **Normal user** — access limited to documents, bank transactions,
  entities, matching, and feedback. On the JSON API it reads every
  route, but writes only in those domains (plus booking rules, linking
  a document to an OD entry, and its own API tokens); every other write
  (journal entries, VAT, year-end and the filings, fixed assets,
  vehicles, positions, chart of accounts, company settings, the
  cross-company entity import, …) answers **403 Forbidden**, and so do
  replacing a document's VAT lines and overwriting a bank
  transaction's counterparty fields (`?force=true`).
- **fiscaliste** — read-only "Annual accounts" viewer. Access is limited to
  exactly three pages: `/dashboard/balance-sheet`, `/dashboard/pnl`,
  and `/dashboard/pnl-by-year`. The sidebar shows only the *Annual
  accounts* link; all other links are hidden. Drill-down links on
  those pages (ledger detail, the *by entity* tab) remain visible but
  return **403 Forbidden** when clicked — a fiscaliste user cannot navigate
  any deeper. On the JSON API it may only read the balance sheet
  (`GET /reports/balance-sheet`) and download the two exports its
  pages link to; every other route — the JSON P&L, writes and token
  creation included — answers **403 Forbidden**.
- **lecteur** — a read-only API reader for an external assistant, by token, with no dashboard page: exactly 20 reads (entities,
  bank transactions, the P&L by entity, journal entries, an account's
  ledger, the chart of accounts, documents, a document's parse history
  and file, the file hashes, a period's VAT return and its reconciliation with the filed return, the filing mode, an entry's linked documents; the list is in `design/api-surface.md`).
  None runs a model. The list is deliberately minimal: every other
  route, writes and token routes included, answers **403 Forbidden** by
  design. Widening it is one line in `_API_LECTEUR_ROUTES` plus its
  test, by a pull request the maintainer approves — never by promoting
  the user. To create it and its token (a superuser runs both; the token
  is printed once, store it where the reader's configuration expects it
  and nowhere else):

  ```bash
  komptine auth add-user reader --role lecteur   # prompts for a password nobody needs to keep
  komptine token issue reader "external reader"
  ```

  Rotate: `komptine token issue reader "external reader"` again, put the new
  token in place, then `komptine token revoke <old id>` (`komptine token list
  --user reader` shows the ids). Remove: `komptine auth remove-user reader`
  (its tokens are revoked with it).
- Every route outside `/dashboard` is filed in the API role matrix in
  `src/komptine/auth.py`, and a request is judged by the route that will
  serve it. A route the matrix does not file answers **403** to normal
  users and fiscaliste (the superuser keeps every route). A path no route
  serves answers **404**, and a wrong method **405**, for every role.
- When an API client gets **403 Forbidden for the '<role>' role.**,
  look up the route it called (method and path template) in the
  matrix first: a route filed for a higher role is a deliberate
  boundary — have a superuser make that change (the guide marks such
  steps `"role": "superuser"`) rather than promoting the client; an
  unfiled route is a missing filing to fix in the code. Promote a
  client with `komptine auth set-role <name> superuser` only when it is
  meant to hold every superuser power.
- API tokens: a superuser may issue, list and revoke anyone's; any
  other role only its own.
- **Any other role** — no
  access at all: login is refused and every dashboard page and API route
  answers **403 Forbidden**. Remove such entries with
  `komptine auth remove-user`.

**Authentication methods for API clients:**

1. Bearer token: issue via `komptine token issue <username> <label>`,
   then pass `Authorization: Bearer <token>` in requests.
2. HTTP Basic Auth (`curl -u username:password https://...`) only on a
   server that sets `KOMPTINE_BASIC_AUTH=1`. It is off by default: a Basic
   header is the password itself on every request, with no limit on the
   attempts and no session to revoke.

## Starting the server

```bash
komptine serve --host 0.0.0.0 --port 8000 --workers 3
```

| Flag | Default | Description |
|---|---|---|
| `--host` | `0.0.0.0` | Bind address |
| `--port` | `8000` | Port |
| `--workers` | `3` | Worker processes (ignored with `--reload`) |
| `--reload` | off | Auto-reload on code changes (dev mode, single worker) |
| `--log-file` | `KOMPTINE_LOG_FILE` | Path for the server's log, DEBUG level, every request included (rotating: 10 MB, 5 backups) |

Once running, the application exposes:

- **Dashboard**: `http://localhost:8000/dashboard/`
- **API docs** (Swagger): `http://localhost:8000/docs`
- **Health check**: `http://localhost:8000/health`
- **Machine-readable guide** (for AI agents): `http://localhost:8000/guide`

## Reverse proxy

The server listens on HTTP. Place a reverse proxy in front of it to
handle TLS. Example with [Caddy](https://caddyserver.com/):

```
# /etc/caddy/Caddyfile
komptine.example.com {
    reverse_proxy localhost:8000
}
```

Caddy provisions TLS certificates automatically via Let's Encrypt.
After editing the Caddyfile, reload with `sudo systemctl reload caddy`.

komptine sends its own security headers on every response (no framing, no
caching outside `/static/`, `nosniff`, a same-origin referrer): the proxy
need not add them. See `design/auth-and-sessions.md`.

Set `KOMPTINE_ALLOWED_ORIGINS` to your domain so that CORS headers
are correct:

```bash
export KOMPTINE_ALLOWED_ORIGINS="https://komptine.example.com"
```

## Running in production

Use a systemd unit file with an environment file so the service
restarts automatically on crash or reboot and secrets stay out of
the command line.

### Environment file

Create `~/alpha.env` in the komptine user's home directory (readable
only by the komptine user). `<home>` below stands for that directory:
systemd does not expand `~` inside an environment file.

```bash
TURSO_DATABASE_URL=libsql://db.example
TURSO_AUTH_TOKEN=...
R2_ENDPOINT_URL=https://...
R2_ACCESS_KEY_ID=...
R2_SECRET_ACCESS_KEY=...
R2_BUCKET_NAME=...
ANTHROPIC_API_KEY=sk-ant-...
GITHUB_ISSUES_TOKEN=ghp_...
KOMPTINE_ISSUES_REPO=<owner>/<feedback repository>
KOMPTINE_ALLOWED_ORIGINS=https://alpha.example.com
KOMPTINE_USERS_FILE=<home>/alpha-users.json
KOMPTINE_AUTH=1
```

`KOMPTINE_AUTH=1` makes authentication a requirement: if the users file is
ever missing or empty, every request is refused instead of the dashboard
opening to everyone.

```bash
chmod 600 ~/alpha.env
```

### User-level systemd service

Services run as user-level systemd units under the `komptine` user.
This requires lingering to be enabled (one-time setup as a sudo
user):

```bash
sudo loginctl enable-linger komptine
```

Then as the `komptine` user, create the service (`%h` is systemd's
name for the user's home directory):

```bash
mkdir -p ~/.config/systemd/user

cat > ~/.config/systemd/user/komptine-alpha.service << 'EOF'
[Unit]
Description=komptine accounting server (Alpha)
After=network.target

[Service]
WorkingDirectory=%h/app
EnvironmentFile=%h/alpha.env
ExecStart=%h/app/.venv/bin/komptine serve --port 8001 --workers 3
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now komptine-alpha
```

No sudo needed for service management:

```bash
systemctl --user status komptine-alpha
systemctl --user restart komptine-alpha
journalctl --user -u komptine-alpha -f
```

### CLI wrapper for multiple companies

When running CLI commands (db init, user management, imports),
use a wrapper script to avoid accidentally targeting the wrong
company:

```bash
cat > ~/compta << 'EOF'
#!/bin/bash
set -e
company="$1"
shift || { echo "Usage: compta <company> <komptine args...>"; exit 1; }
envfile="$HOME/${company}.env"
if [ ! -f "$envfile" ]; then
    echo "No env file found: $envfile"
    exit 1
fi
set -a; source "$envfile"; set +a
source ~/app/.venv/bin/activate
exec komptine "$@"
EOF
chmod +x ~/compta
echo 'export PATH="$HOME:$PATH"' >> ~/.bashrc
```

Usage:

```bash
compta alpha db init --company "Alpha NV"
compta alpha accounts seed
compta alpha auth add-user admin --superuser
```

### Multiple companies on the same VPS

Create one environment file and one systemd service per company,
each on a different port. They share the same komptine installation
but connect to separate Turso databases.

```
~/alpha.env        → komptine-alpha.service    (port 8001)
~/beta.env         → komptine-beta.service     (port 8002)
~/company3.env     → komptine-company3.service (port 8003)
```

Each `.env` file has its own `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN`,
`R2_BUCKET_NAME`, `KOMPTINE_USERS_FILE`, and `KOMPTINE_ALLOWED_ORIGINS`, and
sets `KOMPTINE_AUTH=1`.
Shared services (R2 endpoint, Anthropic key) can be the same across
files if desired.

Each systemd service file is identical except for the `Description`,
`EnvironmentFile` path, and `--port` number.

Use Caddy to route each domain to the right backend:

```
# /etc/caddy/Caddyfile
alpha.example.com {
    reverse_proxy localhost:8001
}

beta.example.com {
    reverse_proxy localhost:8002
}

company3.example.com {
    reverse_proxy localhost:8003
}
```

Initialize each database with the wrapper:

```bash
compta alpha db init --company "Alpha NV"
compta alpha accounts seed
compta alpha auth add-user admin --superuser

compta beta db init --company "Beta SRL"
compta beta accounts seed
compta beta auth add-user admin --superuser
```

## Personal data

Besides the books themselves (counterparties, invoices, payroll
documents: records the company must keep), a server keeps personal
data in these places. How long each is kept is yours to set, as the
owner who deploys komptine: apart from the log file's rotation,
komptine deletes none of it on its own, and the table says which a
command deletes.

| Where | What | komptine keeps it |
|---|---|---|
| The users file (`KOMPTINE_USERS_FILE`) | each user's name, role and password hash | until `komptine auth remove-user` |
| `sessions` (database) | each sign-in: the user, its times, the IP address and the browser (user agent) | for good, a revoked session included |
| `login_links` (database) | each one-time login link: the user, its times, the IP address that used it | for good |
| `fiche_beneficiaries` (database) | each 281.50 beneficiary's name, address and national number | until `komptine fiches delete-beneficiary` (audited without the values; refused while the slips of a year marked filed name the beneficiary) |
| `audit_log` (database) | who changed what in the books, and when | for good: it is the books' audit trail |
| The log file (`--log-file`) | every request: time, IP address, method, path and query string | rotated: 10 MB, 5 backups |
| The service's journal | the same request lines | as long as journald keeps them |

Your reverse proxy may keep its own access log too.

## Deploying updates

All as the `komptine` user, no sudo needed:

```bash
cd ~/app && git pull && source .venv/bin/activate && pip install -e . --quiet
systemctl --user restart komptine-alpha komptine-beta
```

Migrations are applied automatically on startup — there is no
separate migration step.

## Local development

Run locally without authentication against the same Turso database:

```bash
source .venv/bin/activate
KOMPTINE_AUTH=0 \
TURSO_DATABASE_URL="libsql://db.example" \
TURSO_AUTH_TOKEN="..." \
komptine serve --reload
```

The `--reload` flag enables auto-reload on code changes.

## Verifying the deployment

```bash
# Health check (no auth required)
curl https://komptine.example.com/health
# Expected: {"status":"ok","db":"turso"}

# API with a Bearer token (`komptine token issue admin check` prints one)
curl -H "Authorization: Bearer <token>" "https://komptine.example.com/bank/transactions?limit=1"

# The security headers are there
curl -s -o /dev/null -D - https://komptine.example.com/login | grep -i -E "x-frame-options|cache-control"
# Expected: x-frame-options: DENY and cache-control: no-store

# Dashboard
# Open https://komptine.example.com/dashboard/ in a browser
```

## CLI reference

Beyond `serve`, the CLI offers commands for data management:

| Command | Description |
|---|---|
| `komptine db init` | Initialize schema and run migrations |
| `komptine accounts seed` | Load the PCMN chart of accounts |
| `komptine auth add-user` | Create a user |
| `komptine token issue` | Issue a Bearer API token |
| `komptine bank add-account` | Register an IBAN with its GL account code |
| `komptine import bank` | Import bank statement CSV |
| `komptine doc import` | Import documents from documents CSV |
| `komptine match auto` | Run auto-matching |
| `komptine audit` | Run data integrity checks |
| `komptine vat return` | Compute a VAT return |
| `komptine export workbook` | Export reports to Excel |

Run `komptine --help` or `komptine <command> --help` for full details.
