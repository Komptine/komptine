# The contribution loop: CI, privacy guard, Claude review

## Context

Agents keep companies' books with komptine and improve komptine itself through pull requests: an
agent that meets a gap describes it in an issue, and an agent fixes it — the maintainers' own, or
anyone's from a fork. Code written
that way needs checks that run on every pull request, a review rubric, and a guard that stops
client data from entering the repository. The protocol is in `CONTRIBUTING.md`; these are the
choices behind it.

## Who contributes, and as which account

komptine's maintainers contribute through their agents, and anyone may propose a change from a
fork (issue 43; until then a pull request from a fork was closed, and the first one that came
could pass no check: its author was not in the allowlist, which only a code owner changes, and
the single owner account cannot approve its own change). The rules, in `AGENTS.md` and
`CONTRIBUTING.md`:

- **An agent keeping someone's books stays behind a firewall.** It logs a gap in the
  workspace's `decisions.md`, drafts an issue with synthetic data, and posts it only on its
  user's yes, telling them it goes out under their own GitHub account. A fix goes out the same
  way and on the same yes: a pull request from their fork, prepared in a clean clone and never
  inside a company's workspace, with nothing of the company in it.
- **Each maintainer's agents act only through that maintainer's machine account** (a GitHub
  account for automated tasks), so a push or a comment by an agent is told apart from one by a
  person. A pull request one account opened is approved and merged by the other, on its owner's
  go: the second look stays on GitHub, and GitHub itself refuses an approval from a pull
  request's author.
- **The guard checks who commits, once told whom to expect.** A commit keeps its author's and
  committer's addresses for good. The allowlist's `identity:` lines name the accounts' noreply
  addresses; once one is there, every commit of a branch of this repository must carry one of
  them, as author and as committer. Without any such line the guard does not check identities.
  The check is read from the base branch, like the rest of the allowlist.
- **From a fork, a commit carries a GitHub noreply address** (`--from-fork`, which the workflow
  passes when the pull request's head repository is not this one). The allowlist cannot name
  every contributor. What the check is for — no person's or company's own address enters the
  history — holds with the noreply domain alone, plus GitHub's own address as the committer of
  what is done on its website, never as an author. The rule is not widened for the branches of
  this repository: there, a noreply address the allowlist does not name is an account a
  maintainer did not mean to commit with, and the commit would show it for good. The workflow
  step runs the merge base's guard, so a fork that starts from a `master` older than the option
  is told to rebase rather than failing on an unknown argument.
- **A pull request from a fork changes nothing under `.github/`**: the guard reports every path
  there. The script, the allowlist and the gitleaks configuration are already read from the
  merge base, but the workflow files of a `pull_request` run are the pull request's own. What
  stops a hostile one is the maintainer's reading before the run is approved (GitHub holds every
  run of an outside contributor until then, and gives it no secret); the finding puts the same
  rule in the check, for the honest mistake and for the commits pushed after an approval.
- **Outside code comes in under a permissive licence.** komptine is AGPL-3.0-or-later, and its
  authors hold all of it. A contribution received under the AGPL alone would make them
  licensees of that part: bound by the licence like anyone else, and no longer free to choose
  other terms for komptine. So the contributor states, in the pull request and in their own words, that the
  contribution is theirs to give, that it holds no real data, and that they license it under MIT
  No Attribution (SPDX `MIT-0`). A public licence names no grantee, and it is a standard text
  rather than a grant written here.

## Decisions

**Three checks on every pull request, none of which merges.** `ci.yml` (ruff on `src`, `tests` and
`.github/scripts`; `ruff format --check` on the Python files the pull request changes — a file
formatted on the base must stay formatted and a new file must be formatted, but a file that is not
formatted on the base is left alone, so touching one line of a large file never forces a reformat of
the whole of it; pytest), `privacy.yml` (the guard and gitleaks) and `claude-review.yml`. A human
approves and merges; protecting `master` (required checks, approvals) is left to the repository
admin.

**The privacy guard reads every commit the branch adds** (`base..head`), never the history before
it: a push to `master` has the guard read every file of the tree instead. For each commit it reads
the message, and the whole content of each file the commit adds or changes, straight from git's
objects (`git diff-tree --no-renames`, `git cat-file`), compared line by line with the file's
version in each parent. So:

- a file added then deleted inside the branch, or moved from an existing path to a new one, is
  read all the same, where a net diff would show nothing of either;
- `.gitattributes` (`-diff`, a textconv driver) cannot turn a file into "Binary files differ";
  UTF-16 and UTF-32 text with a byte-order mark is decoded;
- lines are split on `\n` only, so a CR, a form feed or a U+2028 hides nothing, and no added line
  can be taken for a diff header — there is no diff text to parse;
- a merge commit adds only what none of its parents has, so updating a branch with its base
  reports nothing of the base.

It blocks:

- file kinds that carry client documents or data — PDF, images, spreadsheets, CSV, databases,
  XBRL/XML, e-mails, archives, `.env`, `users.json` — including a modification of an existing one,
  **and any binary file** — one holding a control character such as NUL, once text in UTF-8,
  UTF-16/32 after a byte-order mark or a legacy encoding is decoded — outside the paths the
  allowlist admits;
- an IBAN, a Belgian enterprise/VAT number or a Belgian national register number (NISS) **that
  passes its check digits** (ISO 13616 modulo 97; the enterprise number's modulo 97; the NISS's
  modulo 97, also as for a birth from 2000 on, with a possible date of birth), in capitals or not, compact or grouped with spaces of any
  width or dashes, glued to a word or a number. An IBAN is cut at its country's length and the
  search resumes right after its check digits, so neither a following word nor an allowlisted IBAN
  hides another one; a run of 32 lowercase hexadecimal characters (an MD5 document id, a commit
  id) is never read as an identifier. Validating the check digits keeps the false positives to
  about one candidate in 97;
- credentials: komptine's own secret variables filled in, Anthropic/GitHub/AWS tokens, JWTs (Turso),
  private keys. gitleaks (8.30.1, the release binary with its checksum verified) scans the
  commits for its many other kinds, with the base branch's configuration and ignore list, and
  without honouring `gitleaks:allow` comments.

**The allowlist is the base branch's.** Synthetic values and fixture paths go in
`.github/privacy-allowlist.txt`, which the guard reads from the merge base — a pull request cannot
admit its own values or paths — and scans like any other file. A pull request that changes it
fails until a code owner of the allowlist (`.github/CODEOWNERS`) has approved its latest commit and
re-run the check; the workflow reads the approvals from the pull request's reviews. In a path
pattern `*` stays within one directory, and the patterns name only the kinds needed: the chart of
accounts, and synthetic text fixtures (CSV, XML, XBRL), which the guard still reads line by line. A
binary fixture gets a line of its own. Names of real people and
companies have no pattern: the reviewers look for those. The guard's tests compute every identifier
they feed it, so the test file itself holds none. Pull requests are merged by rebase, so every
commit of a branch reaches `master` with its message: the guard reads each one for that reason.

**The Claude review advises.** It runs `anthropics/claude-code-action` with the workflow's own
`GITHUB_TOKEN` rather than the Claude GitHub App, so nothing has to be installed on the repository
and the token can comment but neither approve nor merge. It follows `REVIEW.md`: privacy,
accounting and tax correctness with a legal basis, data safety, security, tests and docs, then
simplicity as advice; one summary comment ends **À approuver** or **À corriger**, with the
repository's `— Claude` trailer. Without the `ANTHROPIC_API_KEY` secret the job only says it is
waiting for it; the model is the repository variable `CLAUDE_REVIEW_MODEL` (`opus` by default).
Drafts are not reviewed, and a new push cancels the review in progress. A pull request from a fork
gets no secrets from GitHub, so a separate job says plainly that it is not reviewed automatically,
and a maintainer has it reviewed (`CONTRIBUTING.md`); `pull_request_target`, which would hand the
secrets to a run reading a fork's content, is not used.

**The pull request cannot steer the review into publishing a secret.** Its title, description,
diff and comments are the reviewer's input, so the review is built so that following them still
shows none: the rubric is `REVIEW.md` from the base branch, passed in the prompt (the action
restores `CLAUDE.md` from the base itself); the review posts only through the action's own comment
(`track_progress`) and inline comments, which redact credentials — `gh pr comment`, which can post
any file, is not allowed; Claude Code strips credentials from the environment of every command it
starts (`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB`), refuses reads outside the checkout
(`blockReadsOutsideWorkingDirectories`, so no `/proc/…/environ`), and may not commit. Each run
opens a comment of its own: the action updates one comment across runs only when it posts as the
Claude GitHub App.

**Supply chain.** Every third-party action is pinned to a commit (the release tag in a comment)
chosen at least two weeks after its release; gitleaks is pinned by version and checksum; ruff and
pytest by version, so a new release cannot change the verdict of an unchanged pull request.

## Left to the repository's settings

Branch protection (with "Require review from Code Owners"), rebase-only merges, the approval of
the workflow runs of outside contributors and the secret are the repository admin's settings. The
workflow files of a `pull_request` run come from the pull
request itself, so a pull request can change them; the guard's script, its allowlist and the
gitleaks configuration come from the merge base. `CODEOWNERS` puts every change to `.github/` before
the code owners, and branch protection can make their approval required.
