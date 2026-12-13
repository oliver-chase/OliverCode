#!/usr/bin/env bash
# validate.sh: this repo's canonical validation. Run `bash scripts/validate.sh` before every commit.
# It runs the checks the repo has and skips the rest, so a new repo passes until you add your own.
# Add your tests, linters and type checks where marked below.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

# bash runs the hook whether or not its executable bit survived a copy, so the gates never skip silently.
if [[ -f .githooks/pre-commit ]]; then
  echo "=== validate: pre-commit gates ==="
  OLIVERCODE_SCAN_TREE=1 bash .githooks/pre-commit
fi

if [[ -f scripts/check-structure-contract.mjs ]] && command -v node >/dev/null 2>&1; then
  echo "=== validate: structure contract ==="
  node scripts/check-structure-contract.mjs
fi

# The docs check names a document the README does not link, with the fix. It reports and never fails validation: bootstrap adds a file to docs/ that an existing README does not link.
if [[ -f scripts/docs_check.py ]]; then
  echo "=== validate: docs check ==="
  python3 scripts/docs_check.py || echo "docs check: fix the lines above"
fi

# The repo's own tests: the first npm script named validate, check or test, else pytest, go test, cargo test or make test, whichever the repo has.
# A repo whose test runner is missing fails here instead of passing with no test run (shortcut: detection by stack file, not by lockfile).
run_check() { echo "=== validate: $* ==="; "$@"; }
need() { command -v "$1" >/dev/null 2>&1 || { echo "=== validate: $1 is not installed, so this repo's tests cannot run ==="; exit 1; }; }
# The npm init placeholder test script ("no test specified") is not a test, so it never counts.
npm_script() { python3 -c "import json,sys; s=json.load(open('package.json')).get('scripts',{}); sys.exit(0 if '$1' in s and not ('$1' == 'test' and 'no test specified' in str(s['$1'])) else 1)" 2>/dev/null; }
if [[ -f package.json ]] && npm_script validate; then
  need npm; run_check npm run -s validate
elif [[ -f package.json ]] && npm_script check; then
  need npm; run_check npm run -s check
elif [[ -f package.json ]] && npm_script test; then
  need npm; run_check npm test --silent
elif [[ -f pytest.ini || -f conftest.py || -f tox.ini ]] || grep -qs pytest pyproject.toml setup.cfg requirements.txt requirements-dev.txt; then
  need pytest; run_check pytest -q
elif [[ -f go.mod ]]; then
  need go; run_check go test ./...
elif [[ -f Cargo.toml ]]; then
  need cargo; run_check cargo test
elif grep -qs '^test:' Makefile; then
  need make; run_check make test
else
  echo "=== validate: no test runner was found, so no tests ran ==="
fi

# Add this repo's own extra checks here, for example: ruff, tsc.

echo "=== validate: passed ==="
