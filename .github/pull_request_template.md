## What and why

<!-- One subject. Link the issue: "Closes #123". If this builds on another pull request, name it. -->

<!-- A defect fix also answers, a sentence or two each ("none" is an answer; CONTRIBUTING.md, « Fixing a defect »):
Rule: the accounting rule the defect broke, in one sentence that must always hold.
Root cause: why it did not hold.
Fix: where the rule is enforced now, and for which ways in (CLI, API, dashboard, matching, imports, year end).
Examined: the other workflows and calculations looked at, and what was found.
Existing databases: open, closed, deposited and filed years; an installation that skipped releases; missing history.
Limits: what is not covered, and the issue that follows it up. -->

## How it was checked

<!-- Tests added or changed, commands run, anything verified by hand (on synthetic data).
For a defect fix: the case that failed, the cases tried to break the fix and which fail on master,
and the tests run with the open pull requests on the same rule merged in. -->

## Checklist

- [ ] No client data anywhere: synthetic fixtures only — no real names, IBANs, VAT/enterprise numbers, amounts, documents ([`CONTRIBUTING.md`](../CONTRIBUTING.md))
- [ ] Tests cover the change; `ruff check` and `pytest` pass
- [ ] A defect is fixed at the rule it breaks, for every way in and every existing database: the description answers [« Fixing a defect »](../CONTRIBUTING.md#fixing-a-defect)
- [ ] Money stays `Decimal`; writes go through komptine's writers; a schema change has its migration (no hard-coded ids)
- [ ] Any new accounting or tax rule cites its legal basis
- [ ] Docs updated in this pull request: `CLAUDE.md` index line, `design/*.md`, `design/api-surface.md` + `GET /guide` for an endpoint, the playbook if the agent workflow changes
- [ ] I will not merge this myself: a maintainer's account other than mine approves and merges it
- [ ] From a fork only: my commits carry my GitHub noreply address, nothing under `.github/` changes, and the licence statement of [`CONTRIBUTING.md`](../CONTRIBUTING.md#from-a-fork) is in this description, in my own words
