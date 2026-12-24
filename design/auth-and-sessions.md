# Authentication & Sessions

Passwords are stored as PBKDF2-SHA256 with 600,000 iterations. Verification reads the
iteration count from each stored hash, so a hash written with another count still verifies.

## Stateful, revocable sessions

### Problem

A self-contained signed cookie (the user, an expiry and an HMAC over both) is verified
without a database read, but three things are then structurally impossible:

- **Listing** active sessions — nothing is stored, so "where am I logged in?"
  has no answer;
- **Revoking** one session — a logout can only delete the browser's cookie; a
  copied token stays valid until it expires;
- **Invalidating on password change** — the password is not part of the
  signature, so every token already issued keeps working.

The only kill switch is rotating the signing key: a restart that disconnects every
user of the instance at once.

### Decision

Sessions are DB rows (table `sessions`), modelled directly on the `api_tokens` pattern:

- The cookie, named after the display name (`branding.session_cookie()`:
  `komptine_session` by default, `design/naming.md`), carries an **opaque random
  token** (`secrets.token_urlsafe(32)`);
  only its **SHA-256 hash** is stored (`token_hash UNIQUE`): a copy of the database
  holds no usable credential, as with `_hash_token` for API tokens.
- One row per login, capturing `ip` and `user_agent` at creation for the
  active-sessions panel. **Revocation = set `revoked_at`** (append-only
  history, no deletes — the project-wide stance).
- `verify_session` rejects revoked/expired rows and sessions whose user
  is not in `users.json` (mirrors `validate_bearer_token`).
- A session's validity window is 30 days (`expires_at`).

Location alongside the data, not the users: the user store is
`users.json` (file), sessions live in the company DB. A session belongs to an
*instance* (one company DB per deployment), which is also what makes
revocation enforceable server-side.

### The read-cost problem and the request-scoped cache

A session lookup is a remote round trip (~85 ms on Turso). Two mitigations keep the
hot path at **one** session SELECT per request:

- The auth middleware verifies the credential once and caches the result on
  `request.state.auth_user`. `get_authenticated_user()` returns that cache
  when present, so the ~50 downstream `require_authenticated_user()` /
  `_base_context()` call sites cost nothing extra.
- `last_seen_at` is refreshed on a throttle (`_LAST_SEEN_REFRESH_SECONDS`,
  60 s): the UPDATE is issued only when the stored value is stale, so
  steady-state auth is a single SELECT, not SELECT+UPDATE.

### Revocation on password change

`set_password()` (auth.py) writes the new hash; **every** password-change path
follows it with `revoke_all_sessions()`, which also revokes the user's login
links not used yet (an unused link is a session waiting to be opened — see
below). The links go first, in the same transaction as the sessions: a link
used during the reset has then either opened its session already, which the
reset revokes, or finds itself revoked. In the other order, a link redeemed in
between would open a session the reset never sees:

- **Self-service** (`POST /dashboard/account/change-password`): revokes all
  the user's sessions *except the one making the change* — the standard UX
  (you stay in; anyone else holding the old credential is out).
- **CLI** (`komptine auth add-user` on an existing user): revokes *all* the
  user's sessions — an operator reset must cut off everyone, including a
  possibly compromised current session. Best-effort with a loud warning if
  the DB is unreachable (the password change itself must not be undone by a
  revocation failure).
- **"Sign out all other sessions"** (`POST /dashboard/account/sessions/revoke-others`)
  goes through the same function, links included.

A user's credentials also die with the user: `komptine auth remove-user` revokes
its sessions, unused links **and API tokens** (each is refused while the user is
absent, and would work again for whoever is later added under the same name).
A password reset leaves API tokens alone: they do not depend on the password.

`komptine auth add-user` for a name the users file does not hold revokes nothing.
The file it writes need not be the one the server reads: a Turso company's server keeps its own users file, and an operator's checkout reaches the
same database with another one, or none. Revoking there would kill the API token of
an integration that the server's file still holds. The command lists
instead what still signs in under the name in the database — live sessions, API
tokens, unused login links (`auth.active_credentials`) — each with the command that
revokes it (`auth add-user` once more, `token revoke ID`, `auth revoke-links`). The
operator revokes them when an earlier holder of the name left them, for instance a
user removed by editing `users.json`. Only a user the file already holds, whose
entry is replaced, loses its sessions and links.

`POST /logout` revokes the server-side row (`revoke_session_by_token`) before
deleting the cookie, so a copied cookie stops working too. It is a POST, sent by the
form in the navigation: a link, an image or a page elsewhere cannot log a user out
(the session cookie is `SameSite=Lax`, so it does not travel with a cross-site POST).
`GET /logout` only redirects to the dashboard. A revocation failure on logout
is reported loudly but never traps the user logged in.

### The account page

`GET /dashboard/account` (superuser and `user` roles only; a read-only viewer is
administered via the CLI):

- **Change password**: requires the current password (re-authentication),
  ≥ 12 characters, rate-limited (5 wrong attempts / 15 min, mirroring the
  login limiter).
- **Active sessions**: device (User-Agent summarised to "Browser · OS"), IP,
  signed-in / last-activity / expiry timestamps (UTC), a "this session"
  badge; per-row revoke + "sign out all other sessions". Ownership is
  enforced in `revoke_session(..., username=)` — a user can only ever touch
  their own rows. There is no cross-user admin view: the operator's tool
  is the CLI.

**No geolocation**: deriving location from IP needs either a
GeoIP database dependency or an external lookup call; the raw IP is already the
useful signal ("that is not my network"), and no user data leaves the instance.

## Unknown roles are denied

Roles come from `users.json` (`get_user_role`). komptine knows four:
`superuser`, `user`, `fiscaliste`, `lecteur` (`auth.KNOWN_ROLES`). Every role check below
the middleware is an `is_*` test for one of them, and anything that is neither
`superuser`, `fiscaliste` nor `lecteur` falls through to the ordinary-user path. A role
nobody handles would therefore be served as a `user`.

So an unknown role gets nothing:

- `auth.has_known_role(username)` is true only for an existing entry whose
  role is one of the four (a bare-hash entry and a dict without `role`
  are `superuser`, as in `get_user_role`). A missing user, a malformed entry,
  a non-string role, or any other string is false. It never raises.
- The auth middleware (`api.py`) checks it right after resolving the user and
  before anything else: an unknown role is answered 403 (HTML on
  `/dashboard`, JSON elsewhere) on every dashboard page and API route, reads
  and writes, whether it came with Basic credentials, a session cookie or a
  Bearer token.
- `POST /login` opens no session for it (401, the same answer as a wrong
  password).
- `komptine auth add-user --role` and `komptine auth set-role` offer only the four.

An entry with an unknown role is refused until `komptine auth set-role` gives it a known one
or `komptine auth remove-user` removes it from `users.json`.

## The read-only API reader, `lecteur`

### Problem

An external assistant should read a company's books — what was paid to a supplier, the entries
booked on those payments, an invoice's stored parsing and its file — and nothing else: no write,
no parse (a model call that costs money), no statement, no filing, and of the VAT only the reads
listed below. `user` reads every API route and writes in its domains; `fiscaliste` reads three
annual-accounts routes. Neither fits.

### Decision

A fourth role, `lecteur`, outside the `fiscaliste` < `user` < superuser nesting, with a default-deny
list of its own, `auth._API_LECTEUR_ROUTES`: exactly 20 GET routes, each one a `user` read
already (entities, bank transactions, the P&L by entity, journal entries, an account's ledger,
the chart of accounts, documents, a document's parse history and its file, the file hashes, the VAT return of a period, its reconciliation against the filed return, the reconciliation summary, the filing mode and a prepared return, and the documents linked to a journal entry).
None of them runs a model, so they answer without an Anthropic key.

- `is_api_allowed` answers true for a `lecteur` only for `"METHOD /template"` in the list (HEAD
  as GET), judged on the route the router dispatches to, like the other roles. Anything else —
  every write, the token routes, `GET /guide`, the exports, a route added later — answers
  `403 "Forbidden for the 'lecteur' role."` before its handler runs.
- `is_dashboard_allowed` refuses it every page, the `/dashboard` root included (HTML 403).
- Its API token is issued by a superuser with `komptine token issue <user> <label>`; it cannot mint,
  list or revoke one itself. A login also works and is held to the same list.

**Deliberately minimal.** A route outside the list answers 403 by design, not by oversight. Widening it is one line in `_API_LECTEUR_ROUTES` plus its literal copy
in `tests/test_api_role_matrix.py`, by a pull request the maintainer approves. A new endpoint is
never added to it by being filed in the matrix.

`tests/test_api_role_matrix.py` pins the list, walks every registered route and method with a
`lecteur` token (the 20 answer, everything else 403, nothing written; komptine's public paths answer
everyone and are not walked) and calls each of the 20 with no Anthropic key.

## One-time login links

### Problem

In local mode the agent hands the dashboard to a human who never chose a
password, and should not have to: `komptine setup` gives the first user a random
password nobody knows. Typing credentials into a page is also something the
agent must not do for them.

### Decision

A **login link** — `GET /login/link/{token}` — signs its holder in once.
`auth.issue_login_link(conn, username, *, hours)` stores only the SHA-256 of a
random token in `login_links`, with an expiry of 1 hour to 30
days. `sign_in_with_link` opens an ordinary session (`create_session`), then
consumes the link with one `UPDATE … WHERE used_at IS NULL AND expires_at > now`
and revokes the session it just opened when that UPDATE finds the link used or
revoked meanwhile: two clicks never both succeed, and a reset, which revokes the
links before the sessions, never misses a session a link opened. Consuming the
link first would leave a gap — the link used, its session not yet written —
that a reset could fall into. The route sets the cookie. A link whose
user has left `users.json` or holds an unknown role signs nobody in. The route is
public (`is_public_path`); a used, expired or unknown link gets the login page
with a 401.

Links are printed by `komptine auth login-link USER [--hours] [--base-url]` and by
`komptine serve` for the users file's only superuser (valid 7 days) — by `serve`
only in local mode **on the loopback alone**: bound to it (`127.0.0.0/8`, `::1`,
`localhost`) and admitting loopback host names only (below). Any other server
never prints one: its output goes to a journal that is kept, and a link is a
credential; it tells the operator to run `komptine auth login-link` in a terminal
of their own.

The token travels in the URL, so it lands in the browser history and the access
log; both are on the human's own computer, and the link is dead after one use.
The agent checks the server with `GET /health`, never by opening the link.

### Revoking a link

A link not used yet can be revoked (`revoked_at` — kept, never
deleted; `sign_in_with_link` consumes only a link that is unused, unrevoked and
unexpired). Besides the sign-out paths above, `komptine auth revoke-links [--user U]
--by WHO --reason TEXT` revokes the unused links of one user, or of every user,
and audits it (`audit_log`, entity `login_links`, the user or `*`, the ids
revoked and the reason; a call that finds none is recorded too). It prints what
it revoked. A session already opened through a link is a session: `auth
add-user U` signs U out everywhere.

### Plain http only on the loopback

Local mode's allowances for plain http — a session cookie without `Secure`, a
login link on `serve`'s output — hold only for a server on this computer's
loopback. `komptine serve` records the address it binds in `KOMPTINE_SERVE_HOST` for
the app it starts (`auth.is_loopback_host`); `create_app` sets the cookie
without `Secure` only when that address is a loopback one in local mode, and so
are the names it admits (below). A
local workspace served on another address is a server like any other: Secure
cookie (serve it over HTTPS), no link printed, and an app started otherwise
than by `komptine serve` (no `KOMPTINE_SERVE_HOST`) is treated the same way. Binding
every address (`--host 0.0.0.0` or `::`) also needs `KOMPTINE_ALLOWED_HOSTS`, the
names the dashboard is reached by: admitting any host name (`*`)
would let a page that rebinds its own domain to this computer reach it.

The bind alone does not tell: `serve` has no TLS option, so a
workspace served to other computers sits behind a reverse proxy (Caddy, nginx, a
tunnel) that forwards to 127.0.0.1, and `KOMPTINE_ALLOWED_HOSTS` must then admit the
proxy's public name. With the allowances, such a server would give browsers elsewhere
a cookie without `Secure` and print a fresh superuser link in the service's journal
at each start. So the allowances hold only on the loopback alone
(`auth.reachable_on_loopback_only`): a loopback bind, and every name
`KOMPTINE_ALLOWED_HOSTS` admits a loopback one (`localhost`, `127.0.0.0/8`, `::1`;
unset, `127.0.0.1,localhost`). A wildcard, or any other name, makes it a server:
Secure cookie, no link printed — `serve` says which names, and how to get a link
in a terminal of one's own — and, like another bind, it needs a user in the users
file.

## The JSON API role matrix

### Problem

`is_dashboard_allowed` returns `True` for every path outside `/dashboard`, so it says
nothing about the API. Without a rule of its own there, a `fiscaliste` login, given to an
outside accountant to *view* the annual accounts, could change the books through the API
with the same credentials (session cookie, Basic, or a token it minted itself), and a
`user` could make every superuser write the dashboard keeps from it. A route that took a
token's owner from the request body would go around any matrix: an authenticated role
could mint a token **for the superuser**.

### Decision

One table, one place. `auth.py` files every route outside `/dashboard` — the
JSON API, the exports, the file downloads, `/guide`, the OpenAPI docs — as
`"METHOD /path-template"`, exactly as FastAPI registers it, under the
**least-privileged role that may call it**:

| Table | Who may call | What is in it |
|---|---|---|
| `_API_FISCALISTE_ROUTES` | `fiscaliste`, `user`, superuser | `GET /reports/balance-sheet` and the two exports its pages link to (`/export/balance-sheet.xlsx`, `/export/pnl.xlsx`). Not the JSON P&L (`GET /reports/pnl`, a `user` read): its `tax_details` carry the texts of the recorded BizTax decisions — the loss-deduction block's basis and reference, the libéralités attest, the art. 218 exemption basis — which no fiscaliste page shows. No fiscaliste page calls the JSON statements; they serve API clients |
| `_API_USER_ROUTES` | `user`, superuser | every other read, and the writes of the user's dashboard domains: documents and the files behind them, bank transactions (incl. bank import, booking, lock, offsets, implied VAT, the bank page's auto-book), matching, entities and booking rules, the entry page's document links (link / unlink a document on an OD entry, both audited), feedback, its own API tokens, the tax advice of the year (`PUT /tax-advice/{year}`, « Conseil fiscal ») |
| `_API_SUPERUSER_ROUTES` | superuser | the writes whose dashboard pages are the superuser's (chart of accounts, company settings, journal entries, VAT, year-end and the filings, BizTax, BNB, fixed-asset register, vehicles, positions, FX, intercompany), plus, inside the user's own domains, what no user page offers: VAT lines typed by hand, the stored-file pool (skip / notes / page counts), the hard deletion of a stored file, the bank-account register (it creates and removes 55xx accounts), the cross-company entity import (`POST /entities/import`: bulk entities, IBANs and booking rules with no username and no audit row) |

On the API the roles nest (`fiscaliste` < `user` < superuser), so one least role per
route is enough. The middleware (`api.py`), right after the dashboard check,
resolves for every request of a `user` or `fiscaliste` the route the router will
dispatch it to (`dispatched_route_template(app.routes, scope)`), and when that
route is not a `/dashboard` page asks `is_api_allowed(method, template, user)`;
a refusal answers `403 {"detail": "Forbidden for the '<role>' role."}` before
any body is read or any handler runs.

- **Fail-closed.** A route the tables do not file is refused to `user` and
  `fiscaliste` (`api_route_least_role` returns `None`). A new endpoint is therefore
  closed to them until someone files it, and `tests/test_api_role_matrix.py`
  fails until they do: it compares the tables with the app's routes in both
  directions (no unfiled route, no filing for a route that is gone).
- **The route that will run, not a template the path fits.** Judging the request
  path against every filed template and taking the most restrictive match
  would be fail-open: a route nobody filed, registered ahead of a filed template its
  path fits (`DELETE /entities/purge-all` before `DELETE
  /entities/{entity_id}`), would inherit that template's role and run.
  `dispatched_route_template` resolves the request the way the router does —
  the routes in order, each one's own `matches`, the first FULL match (path
  and method) — on a copy of the scope, and the matrix is then an exact
  `(method, template)` lookup. HEAD is judged as GET.
- **A request no route takes keeps its 404 / 405.** When no route matches
  FULL, no handler runs: the router answers 405 (the path exists under
  another method), redirects to the trailing-slash variant (the redirected
  request is judged on its own), or answers 404. The middleware lets these
  through, so an unknown path or a wrong method answers the same for every
  role instead of a 403 that says nothing about the request. The app
  registers no low-priority (frontend) route that would serve such a request
  instead; the test pins it.
- **Included routers are walked.** FastAPI 0.139 keeps each `include_router`
  as one lazy `_IncludedRouter` in `app.routes`. `dispatch_order` flattens
  them with FastAPI's own `iter_route_contexts` (include prefixes applied,
  nested includes included); an older FastAPI, which copied the included
  routes into `app.routes`, is iterated as is. The resolver and the coverage
  test both walk that list, so an included router's route is neither judged
  by a wrong template nor missed by the test.
- **The superuser is never looked up**; with auth disabled (`username=None`)
  everything is allowed.

**`user` has every read.** The matrix does not limit its reads: a bookkeeper's API
client reads the journal and the trial balance. Narrowing `user` reads to its
dashboard domains would be a separate decision.

**Field-level rules inside a user route.** The matrix is per route; a few
fields of routes a `user` may call are the superuser's and are refused
in-route (403):

- **`vat_lines`** on `PATCH /documents/{id}` and `POST
  /documents/{id}/apply-reparse`. Both replace the lines exactly as the
  superuser-only `PUT /documents/{id}/vat-lines` does (lines, grids,
  headline amounts), so filing only the `PUT` would close nothing: a `user`
  could rewrite 21 %/1000/210/grid 82 into 5000/1050/grid 83 through the `PATCH`.
  The three routes share one
  check, run before the call's first write since the connection is shared
  and a refusal must leave nothing pending (`_check_vat_lines_replacement`:
  superuser, validation, headline amounts from the lines, and the closed
  year — the stored date and a new one the same call sets — whenever a value
  changes), and one writer (`_write_vat_lines_replacement`: the lines, an
  audit row `replace_vat_lines` with the old and new lines and amounts,
  allocations recalculated). Lines that change no value (the superuser's
  edit form re-sends them with every save, 0.21 for 21) pass in a closed
  year and write no audit row. The document page's re-parse modal does not
  offer a `user` the VAT lines; its Apply changes the other fields.
- **`?force=true`** on `PATCH /bank/transactions/{id}` — the overwrite of
  counterparty fields that are already set, the superuser's "Edit parsed
  fields". Without it a `user` sets only empty fields.

The document's other parsed fields (dates, numbers, supplier) are open to
a `user` on the API.

**The guide says which role each step needs.** An agent runs as `user`. Every
`agent_workflows` workflow and step in `GET /guide` carries `role`, the least
role that may run it, and a superuser-only route named in `critical_rules` is
marked as such; `tests/test_api_role_matrix.py` resolves every route a
workflow names and checks it against the role stated. Linking a document to an OD
entry and unlinking it (both audited) are `user` routes, as on the entry page; VAT
lines, creating an OD entry, registering a fixed asset, the bank-account
register, and closing and reopening a year are the superuser's.

**Every PR that adds a route files it.** The matrix is closed by default: a
route missing from the three tables answers 403 to `user` and `fiscaliste`, and the
coverage test fails. A PR adding an endpoint files it in the same commit,
under the least role that may call it, with the guide and
`design/api-surface.md`; `test_every_route_is_filed_exactly_once` fails until it does.

### API tokens: the owner or a superuser

A token carries its user's role, so the token routes enforce ownership
in-route, the way `revoke_session(..., username=)` does for sessions:

- `POST /auth/tokens` issues for another `username` only for a superuser
  (403 otherwise); the default owner is the caller.
- `GET /auth/tokens` lists everyone's tokens for a superuser, the caller's own
  for anyone else (403 when asking for another user's).
- `DELETE /auth/tokens/{id}` revokes any token for a superuser, the caller's
  own otherwise (`revoke_token(..., username=)`); a token that is missing or
  not the caller's answers 404.

`fiscaliste` reaches none of the three (not in its table). The CLI (`komptine token
issue/list/revoke`) is the operator's.

## Basic auth off by default, and auth fails closed

### Problem

- **The login limiter is a brake, in memory.** `api.AttemptLimiter` counts failures per
  address and typed username, drops a key with no recent failure and keeps a bounded
  number of keys. Each worker counts for itself and a restart forgets.
- **Basic auth goes around the login limiter.** Accepted on every protected path with no
  attempt limit, `Authorization: Basic …` leaves nothing of the form's 5 failures per
  15 minutes. A 401 that advertises `Basic realm="komptine"` also makes a browser whose
  session has expired prompt for the password and replay it on every request: no session
  row, nothing to revoke, and it survives `/logout`.
- **A server without users would run open.** With no user, a process that does not ask for
  authentication treats every caller as a superuser (`is_superuser(None)`). One mistake
  while editing `users.json`, or a deploy that replaces the folder holding it, would open
  the books to the internet.

### Decision

- `KOMPTINE_BASIC_AUTH=1` turns Basic credentials on (`basic_auth_enabled()`); by
  default they are ignored and the 401 challenge names `Bearer` alone. The
  dashboard signs in with its form; integrations use Bearer tokens. The test
  suite, which signs in with Basic throughout, sets the variable in an autouse
  fixture (`tests/conftest.py`).
- `auth_enabled()` fails closed: with no user it returns `True` when
  `KOMPTINE_AUTH=1` (a server says auth is required), so every request is refused.
  `KOMPTINE_AUTH=0` turns auth off explicitly. A process told neither (a dev or test
  setup) is open without users.
- `komptine serve` outside local mode refuses to start without users when
  `KOMPTINE_AUTH` is unset: the operator says which it is. With `1` it starts and
  refuses every request; with `0` it runs open. Production sets `KOMPTINE_AUTH=1`
  in its environment.
- `komptine serve` started with users pins `KOMPTINE_AUTH=1` for its own process
  and the workers it starts (`auth.keep_auth_on`), unless `KOMPTINE_AUTH=0` says
  otherwise: `auth_enabled()` reads the users file on every request, so without the
  flag a server whose users file later went missing or empty would let every caller
  in as a superuser. `komptine setup` writes `KOMPTINE_AUTH=1` into the workspace's
  `.env` as well.
- **A client that signs in with credentials** (a script, an integration) uses a Bearer
  token (`komptine token issue <user> <label>`), or a server that sets
  `KOMPTINE_BASIC_AUTH=1`.

## Security headers on every response

### Problem

Without an anti-framing header, any page can be shown inside another site's frame
(clickjacking). Without a cache directive, the books and the pièces stay in the browser's
cache after `/logout`, readable on a shared computer.

### Decision

`security_headers_middleware` (`api.py`) sets, on every response:

| Header | Value | On |
|---|---|---|
| `X-Frame-Options` | `DENY` | every response |
| `X-Content-Type-Options` | `nosniff` | every response |
| `Referrer-Policy` | `same-origin` | every response |
| `Cache-Control` | `no-store` | every response outside `/static/` |
| `Content-Security-Policy` | `default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'self'; object-src 'none'; form-action 'self'` | HTML responses |

- **It wraps the auth middleware** (it is added after it), so the 401, the 403
  and the redirect to `/login` carry the headers too. It sits inside
  `_RequestConnection` and touches no database connection
  (`tests/test_request_rollback.py` pins the order).
- **A page loads from this site and sends to this site.** `default-src 'self'` covers
  scripts, styles, fonts, images, frames and `fetch`. Inline scripts and styles stay
  allowed, because the templates carry them: a script injected into a page could still
  act on this site, but could neither load code from elsewhere nor send the books
  elsewhere. FastAPI's `/docs` and `/redoc` fetch their viewer from a CDN and keep the
  policy without `default-src`.
- **A route's own header wins** (`setdefault`): the « Conseil fiscal » page
  keeps its stricter `TAX_ADVICE_CSP`, and a stored file keeps the headers of
  `stored_file_headers` (`design/documents-and-files.md`).
- **The policy is on HTML only.** On a PDF it could stop the browser's own
  viewer. It restricts framing, `<base>`, plugins and form targets. It does not
  restrict scripts: the templates carry inline scripts and `on…=` handlers, so
  a `script-src` without `'unsafe-inline'` would break every page. The defence
  against script injection is the escaping rule of `design/core-principles.md`
  (« Page JavaScript escapes every value it puts into HTML »).
- A reverse proxy in front of komptine need not add any of these.
