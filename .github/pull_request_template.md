## What and why

<!-- One subject. Link the issue: "Closes #123". If this builds on another pull request, name it. -->

## How it was checked

<!-- Tests added or changed, commands run, anything verified by hand (on synthetic data). -->

## Checklist

- [ ] No client data anywhere: synthetic fixtures only — no real names, IBANs, VAT/enterprise numbers, amounts, documents ([`CONTRIBUTING.md`](../CONTRIBUTING.md))
- [ ] Tests cover the change; `ruff check` and `pytest` pass
- [ ] Money stays `Decimal`; writes go through komptine's writers; a schema change has its migration (no hard-coded ids)
- [ ] Any new accounting or tax rule cites its legal basis
- [ ] Docs updated in this pull request: `CLAUDE.md` index line, `design/*.md`, `design/api-surface.md` + `GET /guide` for an endpoint, the playbook if the agent workflow changes
- [ ] I will not merge this myself: the other maintainer's account approves and merges it
