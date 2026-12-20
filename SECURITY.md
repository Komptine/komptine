# Security policy

komptine holds a company's books (its bank statements, invoices and filings) and decides who may
read and change them. Report a flaw in it privately, so that it can be fixed before anyone
exploits it.

## How to report

Use GitHub's private vulnerability reporting: open this repository's **Security** tab and choose
**Report a vulnerability**. The report stays private between you and the maintainers, who answer
you there.

Never describe a vulnerability in a public issue, a pull request or a discussion. If the
**Report a vulnerability** button is missing, open an issue that only asks the maintainers for a
private channel, with no detail of the problem.

## Scope

**In scope: the code in this repository.** That means komptine's command line, REST API and web
dashboard, its importers, and its GitHub workflows. For instance:

- signing in without valid credentials, or still using a session, a login link or an API token
  after it was revoked;
- an account doing more than its role allows, such as a `fiscaliste` or `lecteur`
  account that reads or changes what it should not;
- SQL or a shell command built from user input, or a script that runs in another user's
  dashboard;
- a crafted file (a bank statement, an invoice, an XBRL or UBL file) that makes komptine run code,
  read a file outside its own folders, or exhaust the machine;
- a secret written to a log, a page or an export.

**Out of scope: a deployment's own configuration.** Its server, reverse proxy and TLS,
environment file and keys, users file, database and storage credentials, and backups are its
operator's: report a weakness there to whoever runs that deployment. A flaw in a dependency goes
to that project; the way komptine uses a dependency is in scope.

## Supported version

The default branch. komptine has no releases: a fix lands on the default branch, and each
deployment updates to it. Check that the flaw is still there on its latest commit.

## What to include

- What an attacker can read, change or run, and what they need first: an account and its role,
  access to the server, a file that someone imports.
- The steps to reproduce, with synthetic data only. Never include a real company's or person's
  documents, figures or credentials ([`CONTRIBUTING.md`](CONTRIBUTING.md) lists synthetic
  values).
- The commit you tested, and how komptine ran: local mode (`komptine setup`) or a server, and the
  settings involved.
- A fix, if you have one.

## What to expect

The maintainers answer on a best-effort basis, with no guaranteed response time. Keep the
details private until a fix is on the default branch.
