#!/usr/bin/env bash
# validate.sh — Unified OliverCode validation entry point.
# Usage:
#   bash scripts/validate.sh                    — run every check
#   bash scripts/validate.sh --help             — list the options
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

PRECOMMIT="${REPO_ROOT}/.githooks/pre-commit"

# A headless build runs the tests that cover its change; the landing runs this script.
[[ "${OLIVERCODE_HEADLESS:-}" != 1 ]] || { python3 "${SCRIPT_DIR}/lib/smoke_runner.py" "$REPO_ROOT"; exit 1; }

run_precommit() {
  if [[ -x "$PRECOMMIT" ]]; then
    echo "=== validate: running pre-commit gates over the whole tree ==="
    # The hook reads staged files by default, so on a clean tree it would scan nothing.
    # A story branch whose merge base already passed reads only the files changed since it.
    local base
    base="$(python3 "${SCRIPT_DIR}/olivercode" validated scan-base 2>/dev/null)" || base=""
    OLIVERCODE_SCAN_TREE=1 OLIVERCODE_SCAN_BASE="$base" bash "$PRECOMMIT"
    echo "=== validate: pre-commit passed ==="
  else
    echo "=== validate: pre-commit hook not found at $PRECOMMIT ==="
    exit 1
  fi
}

run_build_hooks() {
  # The pre-commit, pre-push and commit-msg hooks are built from core/hooks/ and untracked
  # (HOOK-OUTPUTS-1), so they are built before the gates, checks and tests that read them.
  python3 "${SCRIPT_DIR}/build-hooks.py" || { echo "=== validate: hook build FAILED ==="; exit 1; }
}

run_docs_check() {
  # The docs match the code: launcher commands, the gates table and the skills index against README.md and docs/.
  echo "=== validate: checking docs against code ==="
  if ! python3 "${REPO_ROOT}/core/templates/project/scripts/docs_check.py" "${REPO_ROOT}"; then
    echo "=== validate: docs check FAILED ==="
    exit 1
  fi
}

run_limits_check() {
  # The size ceiling only warns (#879): the check prints the count and never fails the run.
  echo "=== validate: checking size limits ==="
  python3 "${SCRIPT_DIR}/olivercode" limits check || true
}

run_reference_check() {
  # Internal reference integrity (markdown links + backtick repo paths).
  echo "=== validate: checking internal references ==="
  if ! PYTHONPATH="${SCRIPT_DIR}" python3 -m lib.reference_check --quiet; then
    echo "=== validate: reference check FAILED ==="
    exit 1
  fi
  echo "=== validate: references passed ==="
}

run_engine_only_check() {
  echo "=== validate: checking for personal files ==="
  if ! (cd "$REPO_ROOT" && PYTHONPATH="${SCRIPT_DIR}" python3 -m lib.engine_only); then
    echo "=== validate: engine-only check FAILED ==="
    exit 1
  fi
}

run_bloat_check() {
  # Bloat in one repo (default: this one). A repo holds current state only, so a tracked
  # archive-style directory or a file that marks itself historical fails. A docs-to-code
  # ratio past the threshold only warns, because it is a signal and not a defect.
  # One Python pass over one `git ls-files` listing (scripts/lib/repo_checks.py).
  python3 "${SCRIPT_DIR}/lib/repo_checks.py" bloat "${1:-$REPO_ROOT}"
}

run_code_quality() {
  # Code quality in one repo (default: this one): Python syntax errors, hardcoded reads of
  # git's main branch, and imports that point up a layer (a repo with no docs/LAYERS.json skips that).
  local rc=0
  python3 "${SCRIPT_DIR}/lib/repo_checks.py" quality "${1:-$REPO_ROOT}" || rc=1
  python3 "${SCRIPT_DIR}/lib/layer_check.py" "${1:-$REPO_ROOT}" || rc=1
  return "$rc"
}

run_smoke_tests() {
  # Skipped when tests/ does not exist. Tests build their own fixtures, so they pass identically everywhere.
  [[ -d "${REPO_ROOT}/tests" ]] || return 0
  # A local run of a low-risk change runs only the tests naming what it changed. CI runs them all.
  local picked=full
  if [[ -z "${CI:-}${OLIVERCODE_FULL_SUITE:-}" ]]; then
    picked="$(python3 "${SCRIPT_DIR}/olivercode" validated touching 2>/dev/null)" || picked=full
  fi
  if [[ "$picked" == none ]]; then
    echo "=== validate: no test names this change, so none runs ==="
    return 0
  fi
  [[ "$picked" != full ]] || picked=""
  echo "=== validate: running smoke tests ==="
  # Each test module runs in its own process, several at a time (scripts/lib/smoke_runner.py), with failures replayed in full.
  # shellcheck disable=SC2086
  python3 "${SCRIPT_DIR}/lib/smoke_runner.py" "$REPO_ROOT" $picked || exit 1
  echo "=== validate: smoke tests passed ==="
}

print_help() {
  echo "Usage: bash scripts/validate.sh [OPTIONS]"
  echo ""
  echo "Options:"
  echo "  (no args)              Run all gates, checks and tests in parallel"
  echo "                         OLIVERCODE_VALIDATE_TIMEOUT (a time budget in seconds),"
  echo "                         OLIVERCODE_VALIDATE_GATES and OLIVERCODE_VALIDATE_JOBS"
  echo "                         control parallelism (GATES default: core count)"
  echo "  --tree                 Same as no args (gates scan entire tree)"
  echo "  --gate NAME            Run one gate alone: ${GATES[*]}"
  echo "  --check-repo <dir>     Run the bloat and code quality checks on another checkout"
  echo "  --help                 Show this help"
}

# The gates that share no state, in the order their output is replayed. Each is `bash validate.sh --gate NAME`.
GATES=(precommit bloat quality refs personal docs limits smoke)

run_gate() {
  case "$1" in
    precommit) run_precommit ;;
    bloat) run_bloat_check || exit 1 ;;
    quality) run_code_quality || exit 1 ;;
    refs) run_reference_check ;;
    personal) run_engine_only_check ;;
    docs) run_docs_check ;;
    limits) run_limits_check ;;
    smoke) run_smoke_tests ;;
    *) echo "validate: no gate named '$1'" >&2; exit 2 ;;
  esac
}

run_gates() {
  # The gates run inside this run's one slot, at most one per core at once, each writing to its own file. A line prints as each
  # gate starts and finishes, and the output replays in order, so the log reads as one sequential run and any failing gate fails
  # the run. A run past its time budget stops and names the gate still running (scripts/lib/validate_gates.py).
  local args=() gate
  for gate in "${GATES[@]}"; do
    args+=("${gate}=$(printf '%q ' bash "${SCRIPT_DIR}/validate.sh" --gate "$gate")")
  done
  python3 "${SCRIPT_DIR}/lib/validate_gates.py" "${args[@]}"
}

main() {
  local mode="${1:-all}" dir=""
  # --check-repo may be relative to the shell's repo, so it is resolved before the cd; everything else runs in this checkout.
  [[ "$mode" == "--check-repo" && -d "${2:-}" ]] && dir="$(cd "$2" && pwd)"
  cd "$REPO_ROOT" || exit 1

  case "$mode" in
    --help|-h)
      print_help
      ;;
    --gate)
      run_gate "${2:-}"
      ;;
    --check-repo)
      # The downstream governance gate: bloat and code quality for another checkout.
      if [[ -z "$dir" ]]; then
        echo "Usage: bash scripts/validate.sh --check-repo <dir>"
        exit 1
      fi
      local rc=0
      run_code_quality "$dir" || rc=1
      run_bloat_check "$dir" || rc=1
      exit "$rc"
      ;;
    all|--tree)
      # The tree is snapshotted before the gates start, so an edit made during the run is never stamped as validated.
      local tree
      tree="$(python3 "${SCRIPT_DIR}/olivercode" validated snapshot)" || exit 1
      run_build_hooks
      run_gates
      python3 "${SCRIPT_DIR}/olivercode" validated record "$tree"
      ;;
    *)
      echo "Unknown option: $mode" >&2
      echo "Usage: bash scripts/validate.sh [--help | --tree | --gate NAME | --check-repo <dir>]" >&2
      exit 2
      ;;
  esac
}

main "$@"
