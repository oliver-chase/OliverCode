# GATE-LOCAL-1. A repo adds its own blocking checks in two ways, and sync-hooks never overwrites either.
# docs/SUITE-CHECKS.json lists each check as {"name", "files": [globs], "command"}; a check runs on the
# staged files that match its globs, with those files as its arguments, and a non-zero exit blocks the commit
# (SUITE-CHECKS-1). The unit tests read the same file, so the commit gate and the tests run one list.
# Unlike the content gates, which read the staged bytes, a repo-local check sees the working copy.
if [ -f "$REPO_ROOT/docs/SUITE-CHECKS.json" ] && ! command -v python3 >/dev/null 2>&1; then
  echo "  BLOCKED: python3 is needed to run docs/SUITE-CHECKS.json and was not found."
  exit 1
fi
if [ -f "$REPO_ROOT/docs/SUITE-CHECKS.json" ]; then
  echo "[pre-commit] Suite checks..."
  # A BLOCKED line a python print writes bypasses the echo override that records a failure's
  # reason, so the output is captured here and replayed through echo instead of printed directly.
  SUITE_OUTPUT="$(STAGED_FILES="$STAGED_FILES" python3 -c '
import fnmatch, json, os, shlex, subprocess, sys
root = sys.argv[1]
try:
    checks = json.load(open(os.path.join(root, "docs", "SUITE-CHECKS.json")))["checks"]
except (OSError, ValueError, KeyError) as exc:
    print("  BLOCKED: docs/SUITE-CHECKS.json cannot be read (%s)." % type(exc).__name__)
    sys.exit(1)
staged = [f for f in os.environ.get("STAGED_FILES", "").splitlines() if f]
failed = 0
for check in checks:
    hit = [f for f in staged if any(fnmatch.fnmatch(f, g) for g in check.get("files", []))]
    if not hit:
        continue
    done = subprocess.run(check["command"] + " " + " ".join(shlex.quote(f) for f in hit), shell=True, cwd=root, capture_output=True, text=True)
    if done.returncode:
        failed += 1
        print("  BLOCKED: suite check %s failed on %d staged file(s)." % (check.get("name", check["command"]), len(hit)))
        print("\n".join("  " + l for l in (done.stdout + done.stderr).strip().splitlines()[-20:]))
sys.exit(1 if failed else 0)
' "$REPO_ROOT")" || SUITE_RC=$?
  : "${SUITE_RC:=0}"
  [ -z "$SUITE_OUTPUT" ] || echo "$SUITE_OUTPUT"
  [ "$SUITE_RC" -eq 0 ] || exit 1
fi
# PORTABILITY-1. Each skill that holds a staged file is scanned as the index holds it, and so is code that
# a commit adds and that names the framework or imports from lib (needs-olivercode and runs-olivercode rows).
# The framework's own checkout runs its own scan, and any other repo the installed audit skill's.
SCAN=""
case $'\n'"$INDEX_FILES"$'\n'"$STAGED_FILES"$'\n' in
  *$'\n'SKILL.md$'\n'* | */SKILL.md$'\n'*) SCAN=1 ;;
esac
if [ -z "$SCAN" ] && [ ! -f "$REPO_ROOT/scripts/olivercode" ] \
   && git -C "$REPO_ROOT" diff --cached -U0 --no-color 2>/dev/null | grep -qiE '^\+[^+].*(olivercode|(from|import)[[:space:]]+lib\b)'; then
  SCAN=1
fi
if [ -n "$SCAN" ]; then
  PORTABILITY="$HOME/.claude/skills/audit/scripts/portability.py"
  [ ! -f "$REPO_ROOT/scripts/olivercode" ] || PORTABILITY="$REPO_ROOT/skills/audit/scripts/portability.py"
  # A copy from before --staged would scan the whole repo and its history, so it counts as not installed.
  if command -v python3 >/dev/null 2>&1 && grep -qs -e '--staged' "$PORTABILITY"; then
    echo "[pre-commit] Portability..."
    printf '%s\n' "$STAGED_FILES" | python3 "$PORTABILITY" --staged "$REPO_ROOT" \
      || { echo "  BLOCKED: the portability check failed. Apply the fix each row names, then stage it."; exit 1; }
  else
    echo "[pre-commit] Portability was not checked: it needs python3 and a current audit skill."
  fi
fi
# A repo's own executable .githooks/pre-commit.local. The file is not part
# of this template, so sync-hooks never overwrites it. It gets the staged file list on
# stdin and blocks the commit by exiting non-zero.
if [ -x "$HOOK_DIR/pre-commit.local" ]; then
  echo "[pre-commit] Repo-local gates..."
  printf '%s\n' "$STAGED_FILES" | "$HOOK_DIR/pre-commit.local" || exit 1
fi
