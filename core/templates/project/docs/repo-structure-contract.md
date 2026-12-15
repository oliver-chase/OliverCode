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

1. `bash scripts/validate.sh`, which runs the pre-commit gates, the structure-contract and docs checks, then the repo's own tests: the first npm script named validate, check or test, else pytest, go, cargo, Maven, Gradle, rake, dotnet, phpunit, swift or `make test`, and the skill structure check when `skills/` exists. A pass is recorded with `olivercode validated record`, which the push gate checks. The structure-contract script checks script paths only; it does not check docs or tests
