#!/usr/bin/env bash
# validate.sh: this repo's canonical validation. Run `bash scripts/validate.sh` before every commit.
# It runs the checks the repo has and skips the rest. With no test runner found it exits 1 until you list your test commands under tests.commands in .olivercode/policy.json (or set kind to "skills" or "files").
# Add your tests, linters and type checks where marked below.
# A bootstrapped repo keeps its own copy of this file (the manifest ships it as a presence file), so a repo bootstrapped before this version
# does not get these checks until its copy is repaired by hand or by the story that files the repair.
set -euo pipefail

# The OliverCode launcher, the way core/templates/project/pre-push finds it; empty when none resolves.
launcher="$(command -v olivercode 2>/dev/null)" || launcher="$(cat "${OLIVERCODE_HOME:-${HOME:-}/.olivercode}/launcher" 2>/dev/null)" || launcher=""
[[ -n "$launcher" ]] && launcher="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$launcher")"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
# The tree is snapshotted before the checks start, so an edit made during the run is never stamped as validated.
tree=""
if [[ -n "$launcher" ]]; then tree="$(python3 "$launcher" validated snapshot 2>/dev/null)" || tree=""; fi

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

# The repo's own tests.commands from .olivercode/policy.json, else the test runner by stack file; kind "skills" or "files" passes with none run.
run_check() { echo "=== validate: $* ==="; "$@"; }
need() { command -v "$1" >/dev/null 2>&1 || { echo "=== validate: $1 is not installed, so this repo's tests cannot run ==="; exit 1; }; }
# The npm init placeholder test script ("no test specified") is not a test, so it never counts.
npm_script() { python3 -c "import json,sys; s=json.load(open('package.json')).get('scripts',{}); sys.exit(0 if '$1' in s and not ('$1' == 'test' and 'no test specified' in str(s['$1'])) else 1)" 2>/dev/null; }
# This repo's declared kind, then each tests.commands line with the CMD: marker the loop below strips.
kind=""
tests_commands=()
if [[ -f .olivercode/policy.json ]]; then
  first=1
  while IFS= read -r line; do
    if [[ $first -eq 1 ]]; then kind="$line"; first=0
    else tests_commands+=("${line#CMD:}"); fi
  done < <(python3 -c "
import json
try:
    d = json.load(open('.olivercode/policy.json'))
except Exception:
    d = {}
print(d.get('kind') or '')
for c in (d.get('tests') or {}).get('commands') or []:
    print('CMD:' + c)
")
fi
if [[ ${#tests_commands[@]} -gt 0 ]]; then
  for cmd in "${tests_commands[@]}"; do run_check bash -c "$cmd"; done
elif [[ -f package.json ]] && npm_script validate; then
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
elif [[ -f pom.xml ]]; then
  need mvn; run_check mvn -q test
elif [[ -f build.gradle || -f build.gradle.kts ]]; then
  if [[ -x ./gradlew ]]; then run_check ./gradlew test; else need gradle; run_check gradle test; fi
elif [[ -f Gemfile ]] && grep -qs rake Gemfile Gemfile.lock Rakefile; then
  need bundle; run_check bundle exec rake
elif [[ -f Rakefile ]]; then
  need rake; run_check rake
elif [[ -f global.json ]] || compgen -G '*.sln' >/dev/null || compgen -G '*.csproj' >/dev/null; then
  need dotnet; run_check dotnet test
elif [[ -f composer.json ]] && grep -qs phpunit composer.json; then
  if [[ -x vendor/bin/phpunit ]]; then run_check vendor/bin/phpunit; else need phpunit; run_check phpunit; fi
elif [[ -f Package.swift ]]; then
  need swift; run_check swift test
elif grep -qs '^test:' Makefile; then
  need make; run_check make test
elif [[ "$kind" == "skills" || "$kind" == "files" ]]; then
  echo "=== validate: no test runner was found, so no tests ran ==="
else
  echo "=== validate: no test runner was found for this repo. This is a gap in OliverCode. Local fix: list this repo's test commands under tests.commands in .olivercode/policy.json. Run \`olivercode gap\` to send a request to fix it for good. ==="
  exit 1
fi

# A repo with skills/ gets OliverCode's skill structure check (dangling references, description length, portability).
if [[ -d skills && -n "$launcher" ]]; then
  checker="$(dirname "$launcher")/../skills/audit/scripts/check_skill_structure.py"
  if [[ -f "$checker" ]]; then run_check python3 "$checker" --baseline "$REPO_ROOT/skills"; fi
fi

# Add this repo's own extra checks here, for example: ruff, tsc.

# The pass is recorded for the tree snapshotted above, which the push gate checks before a push to main.
if [[ -n "$launcher" && -n "$tree" ]]; then
  python3 "$launcher" validated record "$tree"
else
  echo "=== validate: olivercode is not installed, so this pass is not recorded and the push gate will refuse the push ==="
fi

echo "=== validate: passed ==="
