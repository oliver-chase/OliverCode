#!/usr/bin/env bash
# ─── Upgrade Rehearsal ────────────────────────────────────────────────────
# Rehearses the update a main user runs: installs OliverCode from origin/main in a sandbox HOME with one repo in
# the fleet registry and one adopted repo (bootstrapped from main, outside privateRepos, no remote), moves that
# install's origin to REF (staging's head), then runs `olivercode update`, `health` and `sync-hooks` there. The update
# must print no unknown-command error, name each removed command once and name the registry repo. Update must name the
# adopted repo with the command that syncs it (or as current) and change no file in it. Each fix health prints for it
# runs and is committed in the sandbox, then health must pass. Every hook command in the sandbox's settings.json and
# every file in ~/.local/bin must still name a file that exists, and every launchd job the install scheduled must name
# a command the launcher still has. Nothing outside the sandbox is touched.
#
# Usage: bash scripts/qa/rehearse-upgrade.sh REPO REF   (REPO is a clone with origin/main fetched; REF is a commit that descends from it)
# Exit codes: 0 = the update works, 1 = a step failed (its name and output are printed).
set -u

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE OLIVERCODE_SCAN_TREE OLIVERCODE_HOME OLIVERCODE_LOCAL_CONFIG OLIVERCODE_FLEET_REGISTRY
[ $# -eq 2 ] || { echo "Usage: rehearse-upgrade.sh REPO REF" >&2; exit 1; }
REPO="$(cd "$1" && pwd)"; REF="$2"
ROOT="$(mktemp -d)"; H="$ROOT/home"; OC="$ROOT/OliverCode"; UP="$ROOT/up.git"
trap 'rm -rf "$ROOT"' EXIT
mkdir -p "$H"
export PATH="$H/.local/bin:$PATH"  # a new shell in the sandbox finds the install's olivercode first, never the real machine's
export GIT_AUTHOR_NAME=rehearsal-bot GIT_AUTHOR_EMAIL=rehearsal-bot@localhost GIT_COMMITTER_NAME=rehearsal-bot GIT_COMMITTER_EMAIL=rehearsal-bot@localhost  # commits in the sandbox need an identity; a bot author is skipped by the owner-identifier gate
case "$H" in "$ROOT"/*) ;; *) echo "ABORT: HOME $H is outside the sandbox"; exit 1 ;; esac

fail() { # $1 = step, $2 = its output
  printf 'Upgrade rehearsal failed at: %s\n%s\n' "$1" "$(printf '%s\n' "$2" | tail -n 40)"; exit 1
}
step() { # $1 = name, rest = command run in the sandbox install with the sandbox HOME
  local name="$1" out; shift
  out="$(cd "$OC" && HOME="$H" "$@" 2>&1)" || fail "$name" "$out"
}
oc() { python3 scripts/olivercode "$@"; }
commands() { cd "$OC" && python3 -c 'import sys; sys.path.insert(0, "scripts"); from lib import cli; print("\n".join(sorted({r.split()[1] for r, _ in cli.COMMANDS})))'; }
snapshot() { (cd "$1" && find . -type f ! -path ./.git/index -print0 | sort -z | xargs -0 shasum && git rev-parse HEAD); }  # every file the repo holds, its .git included but not the index

REAL_ORIGIN="$(git -C "$REPO" remote get-url origin 2>/dev/null)"
git init -q --bare "$UP" || fail "make the sandbox origin" ""
out="$(git -C "$UP" fetch -q "$REPO" refs/remotes/origin/main:refs/heads/main 2>&1)" || fail "put origin/main in the sandbox origin" "$out"
git -C "$UP" symbolic-ref HEAD refs/heads/main
out="$(git clone -q "$UP" "$OC" 2>&1)" || fail "clone main into the sandbox" "$out"
step "install from main" oc install
OLD_COMMANDS="$(commands)" || fail "list main's commands" "$OLD_COMMANDS"
git init -q "$ROOT/rehearsal-repo" && mkdir -p "$H/.olivercode/fleet" || fail "make the registry repo" ""
printf '{"profiles": {"rehearsal-repo": {"path": "%s"}}}\n' "$ROOT/rehearsal-repo" > "$H/.olivercode/fleet/repo-profiles.json"
# The adopted repo sits under the sandbox repo root (repoRoot defaults to OliverCode's parent) and has no remote, so no GitHub read happens.
ADOPTED="$ROOT/adopted-repo"
git init -q "$ADOPTED" || fail "make the adopted repo" ""
step "bootstrap the adopted repo from main" oc bootstrap "$ADOPTED"
mkdir -p "$ADOPTED/tests" && : > "$ADOPTED/tests/test_adopted.py"  # a tracked test file, so the tests check passes; its fix is a person's step, not a command
out="$(git -C "$ADOPTED" add -A && git -C "$ADOPTED" commit -q -m "Adopt main's templates (#1729)" 2>&1)" || fail "commit the adopted repo's templates" "$out"
step "sync-hooks from main" oc sync-hooks
out="$(git -C "$UP" fetch -q "$REPO" "$REF:refs/heads/main" 2>&1)" || fail "put staging's head in the sandbox origin" "$out"
BEFORE="$(snapshot "$ADOPTED")" || fail "read the adopted repo" "$BEFORE"
UPDATED="$(cd "$OC" && HOME="$H" oc update 2>&1)" || fail "olivercode update" "$UPDATED"
case "$UPDATED" in *"is not a valid command"*) fail "olivercode update printed an unknown-command error" "$UPDATED" ;; esac
case "$UPDATED" in *rehearsal-repo*) ;; *) fail "olivercode update neither synced nor named the registry repo" "$UPDATED" ;; esac
named="$(printf '%s\n' "$UPDATED" | grep -E '^ *\[(OK|NOT SYNCED)\] adopted-repo:')"
case "$named" in
  *"[NOT SYNCED] adopted-repo:"*"olivercode sync-hooks"*|*"[OK] adopted-repo:"*) ;;
  *) fail "olivercode update did not name the adopted repo with the command that syncs it" "$UPDATED" ;;
esac
AFTER="$(snapshot "$ADOPTED")" || fail "read the adopted repo after update" "$AFTER"
[ "$BEFORE" = "$AFTER" ] || fail "olivercode update changed a file in the adopted repo" "$(diff <(printf '%s\n' "$BEFORE") <(printf '%s\n' "$AFTER"))"
NEW_COMMANDS="$(commands)" || fail "list staging's commands" "$NEW_COMMANDS"
for name in $(comm -23 <(printf '%s\n' "$OLD_COMMANDS") <(printf '%s\n' "$NEW_COMMANDS")); do
  times="$(printf '%s\n' "$UPDATED" | grep -c "olivercode $name: ")"
  [ "$times" = 1 ] || fail "olivercode update named the removed command $name $times times, not once with its replacement" "$UPDATED"
done
# update has pulled; the install now has the identity of a real clone, which health reads.
[ -n "$REAL_ORIGIN" ] && git -C "$OC" remote set-url origin "$REAL_ORIGIN"
HEALTH="$(cd "$OC" && HOME="$H" oc health 2>&1)"  # read first: the fixes it names for the adopted repo run next, then health must pass
FIXES="$(printf '%s\n' "$HEALTH" | sed -nE 's/^ *\[FAIL\] adopted-repo: .*Fix: //p' | awk '!seen[$0]++')"  # a WARN names a skipped check, not a repair
while IFS= read -r fix; do
  [ -n "$fix" ] || continue
  fix="${fix//--story N/--story 1729}"  # the placeholder becomes a real bare story number, as the user would type it (#1820)
  out="$(cd "$OC" && HOME="$H" bash -c "$fix" 2>&1)" || fail "a fix health names for the adopted repo: $fix" "$out"
done <<< "$FIXES"
if [ -n "$(git -C "$ADOPTED" status --porcelain)" ]; then
  out="$(git -C "$ADOPTED" add -A && git -C "$ADOPTED" commit -q -m "The fixes health names for the adopted repo (#1729)" 2>&1)" || fail "commit the fixes in the adopted repo" "$out"
fi
out="$(cd "$OC" && HOME="$H" oc health 2>&1)" || fail "olivercode health" "$(printf '%s\n' "$out" | grep -F '[FAIL]' || printf '%s\n' "$out")"
step "olivercode sync-hooks" oc sync-hooks

out="$(cd "$OC" && HOME="$H" python3 - <<'PY' 2>&1
import json, plistlib, shlex, sys
from pathlib import Path
sys.path.insert(0, "scripts")
from lib import cli
home, bad = Path.home(), []
settings = home / ".claude" / "settings.json"
for event, groups in (json.loads(settings.read_text()).get("hooks", {}) if settings.exists() else {}).items():
    for group in groups:
        for hook in group.get("hooks", []):
            for token in shlex.split(hook.get("command", "")):
                if token.startswith("/") and not Path(token).exists():
                    bad.append(f"{event} hook names {token}, which does not exist")
for entry in sorted((home / ".local" / "bin").glob("*")):
    if not entry.exists():
        bad.append(f"{entry} is a link to a file that does not exist")
    elif not entry.is_symlink():
        for token in shlex.split(entry.read_text(errors="ignore"), comments=True):
            if token.startswith(str(Path.cwd())) and not Path(token).exists():
                bad.append(f"{entry} runs {token}, which does not exist")
launcher_commands = {row.split()[1] for row, _ in cli.COMMANDS}
for plist in sorted((home / "Library" / "LaunchAgents").glob("*.plist")):
    args = plistlib.loads(plist.read_bytes()).get("ProgramArguments", [])
    if len(args) > 2 and args[2] not in launcher_commands:
        bad.append(f"{plist.name} runs `olivercode {args[2]}`, which the launcher no longer has")
print("\n".join(bad))
sys.exit(1 if bad else 0)
PY
)" || fail "settings.json hooks and launchd jobs" "$out"
echo "Upgrade rehearsal passed: update, health and sync-hooks exit 0, removed commands and the registry repo are named, the adopted repo is named by update, left unchanged and passes health after its fixes, every hook and command file exists and every scheduled job's command is still there."
