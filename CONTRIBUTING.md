# Contributing to komptine

komptine improves through pull requests, most of them written by AI agents: its maintainers',
and anyone's from a fork ([From a fork](#from-a-fork)). A bug or a gap you do not fix yourself
goes in an issue ([Issues](#issues)), and the maintainers take it from there. This file is the
protocol;
[`AGENTS.md`](AGENTS.md) is the short version every agent reads first, and
[`REVIEW.md`](REVIEW.md) is the review rubric.

## The loop

1. **A gap is found** — a bug, a missing capability, a doubtful accounting rule — often by an agent
   keeping a company's books ([`docs/playbook/`](docs/playbook/README.md)). In that case it is
   first written in the workspace's `decisions.md`.
2. **An issue** describes it, from a template, with a synthetic reproduction.
3. **A pull request** fixes it: one subject, its tests, its docs. A defect is fixed at the rule
   it breaks, not at the one example reported ([Fixing a defect](#fixing-a-defect)).
4. **Checks run before every push, on the contributor's machine.** The workflows in
   `.github/workflows` (lint and tests, the privacy guard, the Claude review) run the same checks
   where GitHub Actions is enabled; every contributor also runs them locally: the commands of
   « Before you push » — ruff, the format of the changed files, the test suite and the privacy
   guard. Then say in the pull request what ran and with what result. The Claude review
   ([`REVIEW.md`](REVIEW.md)) is run by hand when a maintainer wants one.
5. **A maintainer other than the author approves and merges.** Nobody merges their own pull request, and an
   agent merges only when its maintainer tells it to, never a pull request opened by the account
   it acts as. While the repository has a single maintainer account, its human reads and merges
   the pull requests the agent opened under it.

## Fixing a defect

A defect report is one example of a rule that does not hold. The fix is for the rule, not for
the example. Fixes that answered only the example they were given came back from review several
times, each time with the same rule broken through another command, another layout of years or
an older database. The aim is one thorough review, one correction and one verification.

This section binds every fix to a figure komptine computes or stores. A typo or a wording
change needs none of it.

### 1. Name the rule first

Before changing code, write the rule the defect breaks, in one sentence that must always hold.
Then answer:

- Where does the code decide this rule, and in how many places?
- Which other commands, routes, imports and year-end steps reach the same figure?
- Why did the tests and checks that exist not see it?
- Can one shared function decide it for every caller?

The rules komptine's figures keep:

- every entry balances;
- an economic event is counted once: one invoice, one cost, its VAT deducted or written off
  once;
- a payment and the document it pays can always be reconciled;
- a closed, deposited or filed year does not change until it is reopened or its filing
  withdrawn: to the cent, down to each account, whether or not a snapshot holds the figure;
- an operation run twice has its effect once;
- a refused operation leaves the database as it was, its audit rows included;
- an operation undone puts the books back: unlink then match again, void then restore, reopen
  then close;
- a register agrees with the ledger (fixed assets, positions, open items), and a report with
  the entries under it.

### 2. Every way in

The same figure is reached through the CLI, the API, the dashboard, automatic and manual
matching, the imports (bank statements, documents, UBL, card packs), the year-end commands, the
closed-year corrections and the settings. Enforce a rule where those paths meet: in the writer
they all call (`matching._create_allocation`, `locked_years.hold`, a table's audited writer),
not in one route or one command. Before adding a second check, find the first one and move it
down.

### 3. The databases that already exist

komptine computes most figures when they are read, so a changed calculation changes every year
ever booked, closed and filed ones included. For each change to a calculation, say what
happens to:

- a database created before the change: its open years, its closed years, its deposited
  accounts and its filed returns (a rule changed after a deposit keeps its old form for that
  exercise, `design/core-principles.md`);
- an installation that skipped releases, or stayed on an old one for months. Never date a
  database by the day a change reached `master`;
- history that is missing: a snapshot frozen before a field existed, a year of a long exercise
  with no snapshot of its own, a setting stored before its check.

The integrity check proves less than it seems. It reads what a snapshot holds, within one
cent. A year without a snapshot, the split of an amount between two accounts, a single cent:
none of them shows there. For those, compare the figures themselves before and after the
write.

Test an upgrade on a database the earlier code built: check that commit out in a worktree,
build, close and file with it, then read the database with the new code. A database edited to
look old proves little.

### 4. Try to break your own fix

When the regression test passes, look for the case that breaks the fix, and write first the
tests you expect to fail. Choose what the change can reach among:

- one movement or document, and several; paid in full, in part, over several days, across two
  years;
- several accounts on one entry; several VAT rates or deduction rates; a cent at a rounding
  edge;
- refunds, credit notes, reversals;
- the same steps in another order; the operation run twice; done, undone and done again;
- a financial year that does not end on 31 December; a short or a long first exercise;
- a year that is open, closed, deposited or filed; a year with no snapshot of its own;
- a database from an earlier release; a stored value no release can read;
- a refusal: is anything written, and who commits?

A handful of cases chosen because they could fail is worth more than hundreds generated.

### 5. One more exception is a question about the model

A second special case, one more fallback for old data, a value rebuilt from traces (a
timestamp, an audit row): each says the model lacks something. So does a review that finds the
same rule broken a second time. Stop patching. Ask whether to store the missing fact where it
is decided, to have one function compute the figure, or to stop supporting a case no real book
can be in. Put the question to the maintainers in the pull request, with what each answer
costs, before writing a third patch.

### 6. One subject

Keep the pull request on its rule. A defect found on the way that was there before, and that
the fix is safe without, gets its own issue (synthetic reproduction), linked from the pull
request. One that makes the fix unsafe belongs in it.

### 7. What the pull request says

For a defect fix, the description answers each line below in a sentence or two. « None » is an
answer.

| | |
|---|---|
| Rule | the sentence of step 1 |
| Root cause | why the rule did not hold |
| Fix | where the rule is enforced now, and for which ways in |
| Examined | the other workflows and calculations looked at, and what was found |
| Tests | the case that failed, the cases of step 4, and which of them fail on `master` |
| Existing databases | the answers of step 3 |
| Integration | current `master`, and each open pull request on the same rule: merged together, with the tests run on the result (« no conflict » is not that) |
| Limits | what is not covered, and the issue that follows it up |

A suite that passes shows that nothing a test knows of broke. It does not show that the rule
holds.

### 8. A second reader before the reviewer

For a change to how a figure is computed, have an agent that did not write the fix try to break
it before you ask for review, where your tools allow it. Give it the rule, the original defect
and the diff, not your reasoning: a reader handed a conclusion tends to confirm it. Ask for
counterexamples, ways in that were missed and regressions, run on synthetic books of its own.
It posts nothing. What it finds goes into the fix or into the Limits line.

## Branches and pull requests

- Branch from `master`, or from the branch of the pull request yours builds on (say so in the
  description). An agent names it `agent/<issue>-<slug>` and works in a separate worktree when
  another session uses the main checkout.
- Never push to `master`. Open a pull request, one subject each, and fill in the template.
- An agent pushes, opens pull requests, comments, approves and merges as the GitHub account it is
  given, and commits under that account's name and noreply address. GitHub shows the account
  behind every action, and a commit keeps its author's address. Once the allowlist names the
  accounts' addresses (`identity:` lines), the privacy guard refuses a commit by anyone else on
  a branch of this repository; from a fork it takes any GitHub noreply address
  ([From a fork](#from-a-fork)).
- Commit messages: a short subject, then a body that says why. AI-written commits end with the
  agent's `Co-Authored-By:` trailer.
- A page's text is written in English and translated in the same pull request, an engine's
  message a page shows included (`M_(…)`, which keeps what the CLI and the API print): every
  language of `src/komptine/locales/` gets the new or changed messages (`python -m
  komptine.i18n update fr`, then `nl`, writes the ones to translate; `tests/test_i18n.py` names
  any left). Adding a language is adding one catalogue: [`design/i18n.md`](design/i18n.md).
- A comment on GitHub carries the trailer of the agent that writes it (`— Claude`, `— Codex`,
  `— Grok`) as its first and last line ([`CLAUDE.md`](CLAUDE.md)).
- A shortcut that merges (a skill, a script) is a maintainer's own: an agent runs it only when
  its maintainer types it.

## Before you push

Install once, in your virtual environment (a worktree uses the main checkout's: see below),
komptine and the two tools at the versions `.github/workflows/ci.yml` pins:

```bash
python -m pip install -e . "pytest==9.1.1" "ruff==0.15.22"
```

Then before every push:

```bash
ruff check src tests .github/scripts
ruff format <the Python files you changed>
python -m pytest -q
python .github/scripts/privacy_guard.py --base origin/master
```

With uv, `uv sync` and `uv pip install "pytest==9.1.1" "ruff==0.15.22"` install them, and each
command then starts with `uv run`.

From a fork, the guard takes one more option ([From a fork](#from-a-fork)).

These are the checks the pull request relies on. If gitleaks is installed, `gitleaks git --log-opts=origin/master..HEAD` (gitleaks 8.19 or
later) also scans your commits for the credentials the privacy guard does not know.

On Windows, deselect two tests that hang there (`-k "not time_limit_aborts_runaway and not
times_out_one_bad_file"`). The rest of the suite passes there as on Linux: a test reads what komptine
writes as UTF-8, and writes its files under `tmp_path`, never at a fixed path that two runs would
share.

The suite runs the same in any shell, a sourced company `.env` included. `tests/conftest.py`
drops every `TURSO_`, `R2_`, `INTERCOMPANY_`, `KOMPTINE_`, `ANTHROPIC_` and `GITHUB_` variable
before komptine is imported (`tests/company_env.py`) and again before each test, and
blocks Python socket connections, datagrams and DNS as well as non-file `urlopen` calls.
This includes HTTP clients such as `httpx`; in-process ASGI transports and local files still
work. Only the standard library's internal `socketpair` connection is allowed, so Windows
event loops can initialize; ordinary loopback connections stay blocked. A test that needs
one of these variables sets its own; a test of an outgoing call
stubs its transport (`tests/github_stub.py` does it for GitHub's issues API) and asserts what
would be sent. This fixture is not an OS sandbox for subprocesses or native clients.

In a worktree that shares the main checkout's virtual environment, run the tests with
`PYTHONPATH=src python -m pytest` from the worktree: `PYTHONPATH` comes before the editable
install, so the worktree's own code runs and nothing shared changes (the whole suite runs
in-process, CliRunner included, so the run is the same). Never run `pip install -e .` there: the
editable install is one pointer, used by the main checkout and every concurrent session, and
repointing it breaks their runs (the main checkout's pytest fails on a module the worktree added).
It must always point at the main checkout:
`python -c "import komptine; print(komptine.__file__)"` shows where it points, and
`pip install -e <the main checkout>` restores it.

The docs move in the same pull request: see "Maintaining this file" in [`CLAUDE.md`](CLAUDE.md).

## Client data never enters the repository

Nothing in the repository — code, tests, docs, commit messages,
branch names, issues, pull request text — may hold data of a real company or person: names,
addresses, IBANs, VAT or enterprise numbers, invoice numbers, amounts from real books, documents,
statements, filings, databases, `.env` files, `users.json`.

**Build synthetic data instead:**

| Need | Use |
|---|---|
| a company | "Exemple SRL", "Voorbeeld BV", "Test NV" |
| an enterprise / VAT number | `0123456749` / `BE0123456749` (passes the modulo-97 check) |
| a second one | `0987654394` |
| an IBAN | `BE68539007547034` (the public ISO example), or one computed in the test |
| a person | "Marie Exemple", "Jan Voorbeeld" |
| a document | generated by the test: the BNB tests write their XBRL with `bnb.write_xbrl`, a PDF can be built with `reportlab` |

A fixture is built for the purpose, by the test itself where it can be — never a real document
with the names changed. One that must be committed goes where
[`.github/privacy-allowlist.txt`](.github/privacy-allowlist.txt) admits it.

**The privacy guard** ([`.github/scripts/privacy_guard.py`](.github/scripts/privacy_guard.py), run
by you before every push and by `.github/workflows/privacy.yml` where Actions is enabled) reads
every commit of the pull request: its message, the names of its author and committer, and the
whole of each file it adds or changes, even one that a later commit deletes or moves. It fails on:

- a PDF, image, spreadsheet, CSV, database, XBRL/XML, e-mail, archive, `.env` or `users.json`, or
  any other binary file, outside the paths
  [`.github/privacy-allowlist.txt`](.github/privacy-allowlist.txt) admits;
- an IBAN, a Belgian enterprise/VAT number or a Belgian national register number (NISS), whose
  check digits are right, however it is spaced or cased — a synthetic one must be named in the
  allowlist;
- a credential: an Anthropic, GitHub, AWS/R2 or Turso token, a private key, a filled-in secret
  variable. gitleaks scans the commits for many more kinds.

When it flags something truly synthetic or public, add that exact value or path to the allowlist
with a comment. CI runs the guard, and reads the allowlist, as the base branch has them now: never
from your pull request, nor from the commit it started from. A pull request that changes the
allowlist fails until a code owner ([`.github/CODEOWNERS`](.github/CODEOWNERS)) has approved its
latest commit and re-run the check; if the allowlist has changed on the base branch since the
branch started, rebase first. Never allowlist real data — replace it.

If client data reached a commit anyway, deleting it in a new commit is not enough, since the guard
reads every commit: tell a maintainer, because the branch has to be rewritten before it is merged.

## Issues

Anyone may open one. Pick a template: **Bug** (komptine computes or does something wrong), **Gap**
(a capability the playbook needed and komptine lacks), **Accounting question** (a Belgian accounting
or tax rule to settle). Search the open issues first. An agent keeping someone's books drafts its
issue and posts it only on its user's yes (`AGENTS.md`). Describe the situation with synthetic data,
say what komptine does today and what it should do, and cite the legal basis when it is about
accounting or tax.

## From a fork

Anyone may propose a change to komptine from a fork: a person, or their agent. The maintainers
decide what merges, and may close a pull request that is not what komptine needs: the issue
comes first, and is the place to ask.

- **One issue, one pull request.** The issue exists first, with its synthetic reproduction; the
  pull request closes it and does nothing else.
- **Branch from komptine's current `master`**, in your fork (an agent names the branch
  `agent/<issue>-<slug>`), and open the pull request against `master`. CI runs the guard, and
  reads the allowlist, as the current `master` has them, wherever your branch starts from.
- **Commit under your GitHub noreply address**, as author and as committer. A commit keeps its
  addresses for good, so the privacy guard refuses any other one:

  ```bash
  git config user.email "<ID>+<login>@users.noreply.github.com"
  ```

  GitHub shows yours under Settings → Emails, once it keeps your e-mail addresses private.
  GitHub's own address is accepted as the committer of what you do on its website (a suggestion
  applied, a branch updated), never as the author. The address is the one GitHub gives your
  account, never one made up from a name, and the name in your commits is read like their
  message: no address and no identifier in it. AI-written commits end with the agent's
  `Co-Authored-By:` trailer.
- **Change nothing under `.github/`.** The checks, the workflows that run them and the allowlist
  are the maintainers', and the guard reports any commit that does not hold them as the `master`
  it builds on does, however the path is spelled. So update your branch by rebasing it on
  `master`, or by merging `master` as it is: a merge that keeps your side of `.github/` is
  reported. The settings an agent runs with (`.mcp.json`, `.claude.json`, `.claude/settings*`)
  are the maintainers' too. When the guard flags a value or a file of yours that is synthetic or
  public, say so in the pull request: a maintainer adds it to the allowlist, and no approval
  admits what a fork writes there.
- **Run the checks of « Before you push »**, with the guard reading your branch as a fork's, and
  say in the pull request what ran and with what result:

  ```bash
  python .github/scripts/privacy_guard.py --base upstream/master --from-fork
  ```

  (`upstream` being the remote of komptine's own repository.)
- **The docs move in the same pull request**, as for any change.
- **An agent keeping someone's books** proposes a fix only on its human's yes, from a clean
  clone of their fork and never from inside a company's workspace, with nothing of the company
  in it: no name, identifier, figure, date, document or story ([`AGENTS.md`](AGENTS.md)).
- **The licence of what you contribute.** komptine as a whole stays under AGPL-3.0-or-later.
  Outside code comes in under a permissive licence, which lets the maintainers keep choosing
  the terms komptine is distributed under. So the description of the pull request carries a
  statement from you, the person behind the account, in your own words and never posted by an
  agent on its own. Something like:

  > I wrote this contribution myself, with the tools of my choice, and I have the right to
  > submit it: no employer, client or other person holds rights in it. It contains no data of a
  > real company or person. I license it to everyone, free of charge, worldwide, irrevocably
  > and for the whole term of the rights, under the MIT No Attribution licence (SPDX `MIT-0`,
  > https://opensource.org/license/mit-0). This covers every commit I push to this pull
  > request.

  Without it, the pull request is closed and its issue stays open.

What happens next: no check runs on a pull request from a fork until a maintainer has read it
and approved the run, and the Claude review does not run on a fork
([Review and merge](#review-and-merge)).

## Review and merge

- Where GitHub Actions is enabled, the Claude review comments on every pull request from a branch
  of this repository that is not a draft, following [`REVIEW.md`](REVIEW.md) as it stands on the
  base branch: inline comments, and its summary in a comment of its own. It advises: fix what is
  blocking, or answer why it is not.
- **A pull request from a fork runs no workflow until a maintainer approves the run** (the
  repository holds every run of an outside contributor). The workflow files of such a run are the
  pull request's own, so the maintainer reads the diff first, and approves no run of a pull
  request that changes anything under `.github/` or an agent's settings (the guard reports it
  too, once it runs). An
  agent approves a run only when its maintainer tells it to. Before merging, the maintainer also
  finds in the description the licence statement of [From a fork](#from-a-fork).
- **A pull request from a fork is not reviewed automatically**: GitHub gives its workflows no secrets,
  so the review job is skipped and the check `review (not run on a fork)` says so. A maintainer reviews it against `REVIEW.md` by hand, or has Claude review it: after
  reading the diff, and only if it changes nothing under `.github/` (the workflows of a branch of
  this repository run with its secrets) nor an agent's settings (`.mcp.json`, `.claude.json`,
  `.claude/settings*`), the maintainer pushes it to a branch here and opens a pull request from
  that branch, which the review runs on:

  ```bash
  git fetch origin pull/<N>/head
  git push origin FETCH_HEAD:refs/heads/review/pr-<N>
  gh pr create --base <base of #N> --head review/pr-<N> --title "Review of #<N>" --body "Review of #<N>."
  ```

  The review lands on that pull request; close it and delete the branch once it is read. Its
  `client data` check fails on the contributor's address, since a branch of this repository
  takes the allowlist's identities alone: the pull request that merges is the fork's own. The
  review reads `.claude/`, `.mcp.json` and `CLAUDE.md` as the base branch has them, not as the
  pull request does: the review action replaces them before Claude Code starts, so a pull
  request's own hooks, servers or API address never meet the key
  ([`claude-review.yml`](.github/workflows/claude-review.yml) says where that was read).
- A maintainer's account other than the author's approves and merges, **by rebase**, on its owner's go: never by
  squash or a merge commit. Every commit of the pull request enters `master` with its message, which
  is why the privacy guard reads every commit a branch adds, messages included.

## Repository settings (admin)

- **Merges**: allow rebase merging only (Settings → General → Pull Requests).
- **Code owners**: [`.github/CODEOWNERS`](.github/CODEOWNERS) names the code owners of
  `.github/` — the checks, the workflows and the allowlist. The privacy guard already requires an
  owner's approval for a change to the allowlist; branch protection's "Require review from Code
  Owners" would require it for the rest of `.github/` too. While the file names a single owner, a
  change to the allowlist is opened from another account: GitHub lets nobody approve their own
  pull request.
- **Commit identities**: the allowlist's `identity:` lines name the noreply addresses of the
  accounts that may commit. Once it names one, the privacy guard refuses a commit whose author or
  committer is anyone else; with none, it does not check who commits. A pull request from a fork
  is read otherwise: any GitHub noreply address an account can have, and nothing changed under
  `.github/` nor in an agent's settings.
- **Workflow runs from forks** (Settings → Actions → General): approval required for every
  outside contributor's run, so that none starts before a maintainer has read the pull request;
  read-only workflow permissions; Actions may not approve pull requests.
- **Secret `ANTHROPIC_API_KEY`** (Settings → Secrets and variables → Actions): until it exists,
  the Claude review only says it is waiting for it. The optional **variable
  `CLAUDE_REVIEW_MODEL`** picks the model (`opus` by default; `sonnet` costs less).
- **Branch protection of `master`** — required checks, approvals, no direct pushes — is the
  admin's decision; the workflows run with or without it.
