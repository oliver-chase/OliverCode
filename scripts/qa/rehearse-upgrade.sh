#!/usr/bin/env bash
# ─── Upgrade rehearsal ────────────────────────────────────────────────────
# Rehearses the update a main user runs: installs OliverCode from origin/main in a sandbox HOME with one repo in
# the fleet registry and one adopted repo (bootstrapped from main, outside privateRepos, no remote), moves that
# install's origin to REF (staging's head), then runs `olivercode update`, `health` and `sync-hooks` there. The update
# must print no unknown-command error and name the registry repo. Update must name the
# adopted repo with the command that syncs it (or as current) and change no file in it. A 2.0 fleet repo (the template's wording,
# no origin, one open queue item) beside the checkout must be moved to the backups folder with its item carried over. Each fix health prints for it
# runs and is committed in the sandbox, then health must pass. Every hook command in the sandbox's settings.json and
# every file in ~/.local/bin must still name a file that exists. On macOS, every launchd job scheduled before
# the update and after it must name a command the launcher still has. Nothing outside the sandbox is touched.
#
# Usage: bash scripts/qa/rehearse-upgrade.sh REPO REF   (REPO is a clone with origin/main fetched; REF is a commit that descends from it)
# Exit codes: 0 = the update works, 1 = a setup step or one or more checks failed (each prints its name and output).
set -u

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE OLIVERCODE_SCAN_TREE OLIVERCODE_HOME OLIVERCODE_LOCAL_CONFIG
[ $# -eq 2 ] || { echo "Usage: rehearse-upgrade.sh REPO REF" >&2; exit 1; }
REPO="$(cd "$1" && pwd)"; REF="$2"
ROOT="$(mktemp -d)"; H="$ROOT/home"; OC="$ROOT/OliverCode"; UP="$ROOT/up.git"
trap 'rm -rf "$ROOT"' EXIT
mkdir -p "$H"
export PATH="$H/.local/bin:$PATH"  # a new shell in the sandbox finds the install's olivercode first, never the real machine's
NEWER_PY="$(cd "$REPO" && python3 -c 'import sys; sys.path.insert(0, "scripts"); from lib.cli import newer_python; print(newer_python() or "")' 2>/dev/null)"
[ -n "$NEWER_PY" ] && export PATH="$(dirname "$NEWER_PY"):$PATH"  # health's python check reads the first python3 on PATH, so a current one goes first (#3622)
export GIT_AUTHOR_NAME=rehearsal-bot GIT_AUTHOR_EMAIL=rehearsal-bot@localhost GIT_COMMITTER_NAME=rehearsal-bot GIT_COMMITTER_EMAIL=rehearsal-bot@localhost  # commits in the sandbox need an identity; a bot author is skipped by the owner-identifier gate
case "$H" in "$ROOT"/*) ;; *) echo "ABORT: HOME $H is outside the sandbox"; exit 1 ;; esac

FAILURES=()
fail() { # $1 = step, $2 = its output — records a failed check and lets the run go on, so one run can find every check that fails
  FAILURES+=("$(printf 'Upgrade rehearsal failed at: %s\n%s' "$1" "$(printf '%s\n' "$2" | tail -n 40)")")
}
report() { # prints every recorded failure and exits 1; returns (does nothing) when none was recorded
  [ "${#FAILURES[@]}" -eq 0 ] && return
  printf '%s\n' "${FAILURES[@]}"; exit 1
}
stop() { # $1 = step, $2 = its output — a clone, install, bootstrap or sandbox setup step every later check needs; exit now
  fail "$1" "$2"; report
}
step() { # $1 = name, rest = a setup command run in the sandbox install with the sandbox HOME
  local name="$1" out; shift
  out="$(cd "$OC" && HOME="$H" "$@" 2>&1)" || stop "$name" "$out"
}
oc() { python3 scripts/olivercode "$@"; }
snapshot() { (cd "$1" && find . -type f ! -path ./.git/index -print0 | sort -z | xargs -0 shasum && git rev-parse HEAD); }  # every file the repo holds, its .git included but not the index

REAL_ORIGIN="$(git -C "$REPO" remote get-url origin 2>/dev/null)"
git init -q --bare "$UP" || stop "make the sandbox origin" ""
out="$(git -C "$UP" fetch -q "$REPO" refs/remotes/origin/main:refs/heads/main 2>&1)" || stop "put origin/main in the sandbox origin" "$out"
git -C "$UP" symbolic-ref HEAD refs/heads/main
out="$(git clone -q --no-hardlinks "$UP" "$OC" 2>&1)" || stop "clone main into the sandbox" "$out"  # copies objects: a local clone hardlinks them, and git rewriting one mid-clone fails it (#2276)
step "install from main" oc install
git init -q "$ROOT/rehearsal-repo" && mkdir -p "$H/.olivercode/fleet" || stop "make the registry repo" ""
printf '{"profiles": {"rehearsal-repo": {"path": "%s"}}}\n' "$ROOT/rehearsal-repo" > "$H/.olivercode/fleet/repo-profiles.json"
FLEET="$ROOT/olivercode-fleet"  # a 2.0 fleet repo: the template's own wording, no origin, one open owner-queue item
git init -q "$FLEET" || stop "make the 2.0 fleet repo" ""
printf '# x agent rules\n\nThis private repo holds one person'"'"'s OliverCode fleet: the registry.\n' > "$FLEET/CLAUDE.md"
printf '{"id": 1, "status": "open", "step": "rehearsal-carried-item", "decision": "release"}\n' > "$FLEET/owner-queue.jsonl"
# The adopted repo sits under the sandbox repo root (repoRoot defaults to OliverCode's parent) and has no remote, so no GitHub read happens.
ADOPTED="$ROOT/adopted-repo"
git init -q "$ADOPTED" || stop "make the adopted repo" ""
step "bootstrap the adopted repo from main" oc bootstrap "$ADOPTED"
out="$(git -C "$ADOPTED" add -A && git -C "$ADOPTED" commit -q -m "Adopt main's templates (#1729)" 2>&1)" || stop "commit the adopted repo's templates" "$out"
step "sync-hooks from main" oc sync-hooks
out="$(git -C "$UP" fetch -q "$REPO" "$REF:refs/heads/main" 2>&1)" || stop "put staging's head in the sandbox origin" "$out"
BEFORE="$(snapshot "$ADOPTED")" || stop "read the adopted repo" "$BEFORE"
mkdir -p "$ROOT/agents-before"
if [ "$(uname)" = "Darwin" ]; then
  cat > "$ROOT/seed-launchagents.py" <<'PY'
import plistlib
from pathlib import Path
import sys
sys.path.insert(0, "scripts")
from lib import launchd, cmd_ghreplay, maintain
agents_dir = Path.home() / "Library" / "LaunchAgents"
agents_dir.mkdir(parents=True, exist_ok=True)
for plist_func, label in [(cmd_ghreplay.plist, cmd_ghreplay.LABEL), (maintain.plist, maintain.LABEL)]:
  plist = plist_func()
  plist.setdefault("EnvironmentVariables", {}).setdefault("PATH", launchd.job_path())
  path = agents_dir / f"{label}.plist"
  path.write_bytes(plistlib.dumps(plist))
  print(f"Seeded {path.name}")
PY
  out="$(cd "$OC" && HOME="$H" python3 "$ROOT/seed-launchagents.py" 2>&1)" || stop "seed the sandbox LaunchAgents" "$out"
  cp "$H"/Library/LaunchAgents/*.plist "$ROOT/agents-before/" 2>/dev/null || stop "copy seeded LaunchAgents to agents-before" ""
else
  : # plist jobs only on macOS, so nothing to seed or check
fi
UPDATED="$(cd "$OC" && HOME="$H" oc update 2>&1)" || fail "olivercode update" "$UPDATED"
case "$UPDATED" in *"is not a valid command"*) fail "olivercode update printed an unknown-command error" "$UPDATED" ;; esac
case "$UPDATED" in *rehearsal-repo*) ;; *) fail "olivercode update neither synced nor named the registry repo" "$UPDATED" ;; esac
named="$(printf '%s\n' "$UPDATED" | grep -E '^ *\[(OK|NOT SYNCED)\] adopted-repo:')"
case "$named" in
  *"[NOT SYNCED] adopted-repo:"*"olivercode sync-hooks"*|*"[OK] adopted-repo:"*) ;;
  *) fail "olivercode update did not name the adopted repo with the command that syncs it" "$UPDATED" ;;
esac
[ ! -e "$FLEET" ] && [ -f "$(ls -d "$H"/.olivercode/backups/olivercode-fleet.* 2>/dev/null | head -n 1)/CLAUDE.md" ] || fail "olivercode update did not move the 2.0 fleet repo to the backups folder" "$UPDATED"
grep -q rehearsal-carried-item "$H/.olivercode/owner-queue.jsonl" 2>/dev/null || fail "olivercode update did not carry the fleet repo's open queue item over" "$UPDATED"
AFTER="$(snapshot "$ADOPTED")" || fail "read the adopted repo after update" "$AFTER"
[ "$BEFORE" = "$AFTER" ] || fail "olivercode update changed a file in the adopted repo" "$(diff <(printf '%s\n' "$BEFORE") <(printf '%s\n' "$AFTER"))"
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
out="$(cd "$OC" && HOME="$H" oc sync-hooks 2>&1)" || fail "olivercode sync-hooks" "$out"

cat > "$ROOT/check-upgrade.py" <<'PY'
import json, plistlib, shlex, sys, platform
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
if platform.system() == "Darwin":
  launcher_commands = {row.split()[1] for row, _ in cli.COMMANDS}
  agents_before = Path(sys.argv[1])
  if not list(agents_before.glob("*.plist")):
    bad.append("No launchd jobs were seeded in the sandbox LaunchAgents")
  for folder in (agents_before, home / "Library" / "LaunchAgents"):
    for plist in sorted(folder.glob("*.plist")):
      args = plistlib.loads(plist.read_bytes()).get("ProgramArguments", [])
      if len(args) > 2 and args[2] not in launcher_commands:
        bad.append(f"{plist.name} runs `olivercode {args[2]}`, which the launcher no longer has")
print("\n".join(dict.fromkeys(bad)))  # a job in both folders is named once
sys.exit(1 if bad else 0)
PY
out="$(cd "$OC" && HOME="$H" python3 "$ROOT/check-upgrade.py" "$ROOT/agents-before" 2>&1)" || fail "settings.json hooks and launchd jobs" "$out"
report  # exits 1 and prints every recorded failure, or returns here when all checks passed
msg="Upgrade rehearsal passed: update, health and sync-hooks exit 0, the registry repo is named, the 2.0 fleet repo is retired, the adopted repo is named by update, left unchanged and passes health after its fixes, every hook and command file exists"
[ "$(uname)" = "Darwin" ] && msg="$msg and every scheduled job's command is still there"
echo "$msg."
