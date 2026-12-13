# Repo structure contract

Status: Active

## Canonical contract sources

1. `OliverCode/docs/RULES.md` ("Project structure")
2. `OliverCode/docs/CONTRACT.md`

## Required structure

1. Root docs:
- `README.md`
- `CLAUDE.md`
- `docs/repo-structure-contract.md`
2. Backlog: the GitHub Project named in `docs/backlog-config.json`, read and written by the `backlog` skill
- `docs/backlog-config.json` — the `backlog` skill's config for this repo's Project

## Branches

This repo works on `main`. If it needs a development or staging branch, name it here with
what moves through it.

## Enforcement

1. `bash scripts/validate.sh`, which also runs `npm run validate` when the repo has one. The structure-contract script checks script paths only; it does not check docs or tests
