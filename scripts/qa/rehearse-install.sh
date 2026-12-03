#!/usr/bin/env bash
# ─── Install Rehearsal ────────────────────────────────────────────────────
# Runs every documented setup case against a copy of this repo, each in a sandbox with its
# own HOME, and runs the real `olivercode install`, `sync-hooks`, `health`, `update` and
# `uninstall` there. It never touches the real ~/.claude: every command runs with HOME set to
# a folder under the sandbox, and the script stops if that folder is anywhere else.
#
# Cases (S3, S4 and S7 were removed with the fleet registry in #1286): S1 a brand-new machine, S2 an existing ~/.claude, S5 discover, S6 bootstrap, S8 the full backout, S8b backout after
# the checkout moved, S9 idempotency, S10 update, S11 the probe in a no-commit repo, S12 zero-config basics, S13 a fork's first commit.
# The unset clears every variable that points the code at a home or config, so this machine's settings never reach a case.
# Every claim is a sentence in README.md or docs/SETUP.md, so a failure means the code or that sentence is wrong.
#
# Usage:
#   bash scripts/qa/rehearse-install.sh            # copy the working tree's tracked files
#   bash scripts/qa/rehearse-install.sh --clone    # clone this repo's HEAD instead
#
# The secret probe is scripts/qa/probe-secret-gate.sh, which counts a block as proof only when the
# commit output carries the Gate 1 line, so a commit that failed for any other reason never reads as one.
# Exit codes: 0 = every case holds, 1 = at least one documented claim is false.
set -u

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE OLIVERCODE_SCAN_TREE OLIVERCODE_HOME OLIVERCODE_LOCAL_CONFIG OLIVERCODE_FLEET_REGISTRY

MODE="worktree"
while [ $# -gt 0 ]; do
  case "$1" in
    --clone) MODE="clone"; shift ;;
    *) echo "rehearse-install.sh: unknown argument: $1" >&2; exit 1 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/../.." && pwd)"
ROOT="$(mktemp -d)"
PASS=0; FAIL=0; FAILED_NAMES=""
trap 'rm -rf "$ROOT"' EXIT

say()  { printf '%s\n' "$*"; }
ok()   { PASS=$((PASS+1)); say "  [OK]   $1"; }
bad()  { FAIL=$((FAIL+1)); FAILED_NAMES="$FAILED_NAMES $2"; say "  [FAIL] $1"; }

# A fresh copy of the checkout as a committed git repo, matching a real clone.
mk_oc() { # $1 = dest
  local dest="$1"
  if [ "$MODE" = "clone" ]; then
    git clone -q "$REPO" "$dest" || { say "FAIL: clone failed"; exit 1; }
    # The clone's origin is a local path. Point it at the source's real origin URL, in the clone only
    # and without fetching, so health and validate.sh see the identity a real clone has.
    local origin_url
    origin_url="$(git -C "$REPO" remote get-url origin 2>/dev/null)" \
      && git -C "$dest" remote set-url origin "$origin_url"
    # A real clone's origin/HEAD names the default branch, not the branch the source has checked out.
    git -C "$dest" remote set-head origin main >/dev/null 2>&1
    return
  fi
  mkdir -p "$dest"
  (cd "$REPO" && git ls-files -z | while IFS= read -r -d '' f; do
    mkdir -p "$dest/$(dirname "$f")"
    cp -R "$REPO/$f" "$dest/$f" 2>/dev/null   # -R: .claude/skills/* is a symlink to a directory
  done)
  chmod +x "$dest/scripts/olivercode" "$dest"/scripts/*.sh "$dest"/scripts/qa/*.sh "$dest"/.githooks/* 2>/dev/null
  git -C "$dest" init -q .
  # The source's origin URL, as in clone mode: the engine tests need a checkout that has the identity a real clone has.
  local origin_url
  origin_url="$(git -C "$REPO" remote get-url origin 2>/dev/null)" && git -C "$dest" remote add origin "$origin_url"
  git -C "$dest" add -A >/dev/null 2>&1
  # The identity has no "@": an email literal would trip the PII gate. It is under five characters, as the leak scan
  # takes a longer author name for an owner and finds it in this very script.
  git -C "$dest" -c user.email=rh -c user.name=rh commit -q -m base --no-verify >/dev/null 2>&1
}

mk_repo() { # $1 = dest, $2 = optional rules filename
  mkdir -p "$1/scripts"
  printf '#!/usr/bin/env bash\necho ok\n' > "$1/scripts/validate.sh"
  chmod +x "$1/scripts/validate.sh"
  [ -n "${2:-}" ] && printf '# rules\n' > "$1/$2"
  git -C "$1" init -q .
  git -C "$1" add -A >/dev/null 2>&1
  git -C "$1" -c user.email=rehearsal -c user.name=rehearsal commit -q -m init --no-verify >/dev/null 2>&1
}

register() { # $1 = oc dir, $2.. = names of repos under $WS that olivercode.local.json lists in privateRepos
  local oc="$1"; shift
  HOME="$H" python3 - "$oc/olivercode.local.json" "$WS" "$@" <<'PY'
import json, sys
p, ws = sys.argv[1:3]
json.dump({"privateRepos": {name: f"{ws}/{name}" for name in sys.argv[3:]}}, open(p, "w"))
PY
}

# Returns 0 only when scripts/qa/probe-secret-gate.sh sees the secret blocked at Gate 1. The probe
# is the one home of that check; this runs it with the sandbox HOME and a throwaway git identity.
probe_blocked() { # $1 = repo dir
  ( cd "$1" && HOME="$H" GIT_AUTHOR_NAME=rehearsal GIT_AUTHOR_EMAIL=rehearsal \
      GIT_COMMITTER_NAME=rehearsal GIT_COMMITTER_EMAIL=rehearsal \
      bash "$SCRIPT_DIR/probe-secret-gate.sh" ) >/dev/null 2>&1
}

new_case() { # $1 = case id
  H="$ROOT/$1/home"; WS="$ROOT/$1/ws"
  mkdir -p "$H" "$WS"
  case "$H" in "$ROOT"/*) ;; *) say "ABORT: HOME $H is outside the sandbox"; exit 1 ;; esac
}

oc_in() { (cd "$1" && HOME="$H" python3 scripts/olivercode "${@:2}"); }  # $1 = the checkout to run in
oc() { oc_in "$WS/OliverCode" "$@"; }

# ------------------------------------------------ S1 fresh machine, real install
say "--- S1: brand-new machine, sibling layout, the real install ---"
new_case s1
mk_oc "$WS/OliverCode"; mk_repo "$WS/app-a"; mk_repo "$WS/app-b"
touch "$WS/app-a/QUALITY_BASELINE.md" "$WS/app-b/QUALITY_BASELINE.md"  # health checks adopted repos only
oc install >/dev/null 2>&1 && ok "install on virgin HOME" s1 || bad "install on virgin HOME" s1
[ -L "$H/.claude/CLAUDE.md" ] && ok "CLAUDE.md symlinked" s1 || bad "CLAUDE.md symlinked" s1
OCR="$(dirname "$(readlink "$H/.claude/CLAUDE.md" 2>/dev/null)" 2>/dev/null)"
[ -f "$OCR/docs/RULES.md" ] && [ -L "$H/.claude/VOICE.md" ] \
  && ok "\$OC resolves from a virgin HOME" s1 || bad "\$OC resolves from a virgin HOME" s1
ADOPT="$H/.claude/skills/olivercode-adoption/SKILL.md"
[ -f "$WS/OliverCode/.claude/skills/olivercode-adoption/SKILL.md" ] && grep -q "^name: olivercode-adoption" "$WS/OliverCode/.claude/skills/olivercode-adoption/SKILL.md" \
  && ok "adoption skill resolves in a fresh clone, before any setup" s1 || bad "adoption skill resolves in a fresh clone, before any setup" s1
[ -e "$ADOPT" ] && ok "adoption skill linked into ~/.claude/skills" s1 || bad "adoption skill linked into ~/.claude/skills" s1
register "$WS/OliverCode" app-a app-b
oc sync-hooks 2>&1 | grep -q "app-a: private-variant hook synced" && ok "sync-hooks reaches the private repos" s1 || bad "sync-hooks reaches the private repos" s1
probe_blocked "$WS/app-a" && ok "secret blocked in app-a (Gate 1 line seen)" s1 || bad "secret blocked in app-a" s1
probe_blocked "$WS/app-b" && ok "secret blocked in app-b (Gate 1 line seen)" s1 || bad "secret blocked in app-b" s1
out1="$(oc health 2>&1)"
echo "$out1" | grep -q "Repo standards" && ! echo "$out1" | grep -q ": hooks:" \
  && ok "health finds no hooks gap after sync-hooks" s1 || bad "health finds no hooks gap after sync-hooks" s1
git -C "$WS/app-b" config --unset core.hooksPath
oc health 2>&1 | grep -q "\[FAIL\] app-b: hooks:" && ok "health names the private repo whose hooks stopped" s1 || bad "health names the private repo whose hooks stopped" s1

# ------------------------------------------------- S2 existing ~/.claude preserved
say "--- S2: existing ~/.claude (real rules + vendor skill + foreign symlink) ---"
new_case s2
mk_oc "$WS/OliverCode"
mkdir -p "$H/.claude/skills/vendor-skill" "$H/elsewhere/other-skill"
printf 'my precious rules\n' > "$H/.claude/CLAUDE.md"
printf 'vendor content\n' > "$H/.claude/skills/vendor-skill/SKILL.md"
ln -s "$H/elsewhere/other-skill" "$H/.claude/skills/other-skill"
oc install >/dev/null 2>&1
grep -q "my precious rules" "$H/.claude/CLAUDE.md.pre-olivercode" 2>/dev/null \
  && ok "old rules backed up verbatim" s2 || bad "old rules backed up verbatim" s2
[ -L "$H/.claude/CLAUDE.md" ] && ok "new symlink in place" s2 || bad "new symlink in place" s2
[ -f "$H/.claude/skills/vendor-skill/SKILL.md" ] && grep -q vendor "$H/.claude/skills/vendor-skill/SKILL.md" \
  && ok "vendor real dir untouched" s2 || bad "vendor real dir untouched" s2
[ -L "$H/.claude/skills/other-skill" ] && [ "$(readlink "$H/.claude/skills/other-skill")" = "$H/elsewhere/other-skill" ] \
  && ok "foreign symlink untouched" s2 || bad "foreign symlink untouched" s2

# --------------------------------------------------------------- S5 discover
say "--- S5: discover on a messy existing setup ---"
new_case s5
mk_oc "$WS/OliverCode"
mk_repo "$WS/r1" AGENTS.md; mk_repo "$WS/r2" .cursorrules; mk_repo "$WS/r3" CLAUDE.md; mk_repo "$WS/r4"
out5="$( oc_in "$WS/OliverCode" discover --root "$WS" 2>&1 )"
echo "$out5" | grep -q "AGENTS.md"     && ok "discover flags AGENTS.md" s5     || bad "discover flags AGENTS.md" s5
echo "$out5" | grep -q ".cursorrules"  && ok "discover flags .cursorrules" s5  || bad "discover flags .cursorrules" s5
echo "$out5" | grep -qi "hooksPath"    && ok "discover reports hook state" s5  || bad "discover reports hook state" s5

# --------------------------------------------------------------- S6 bootstrap
say "--- S6: bootstrap a repo (dry-run, real, presence vs strict, idempotent) ---"
new_case s6
mk_oc "$WS/OliverCode"; mk_repo "$WS/newrepo"
printf 'hand-written\n' > "$WS/newrepo/CLAUDE.md"
before6="$(find "$WS/newrepo" -type f -not -path '*/.git/*' | sort | xargs cat | cksum)"
oc_in "$WS/OliverCode" bootstrap "$WS/newrepo" --dry-run >/dev/null 2>&1
after6="$(find "$WS/newrepo" -type f -not -path '*/.git/*' | sort | xargs cat | cksum)"
[ "$before6" = "$after6" ] && ok "dry-run writes nothing" s6 || bad "dry-run writes nothing" s6
oc_in "$WS/OliverCode" bootstrap "$WS/newrepo" >/dev/null 2>&1
grep -q "hand-written" "$WS/newrepo/CLAUDE.md" && ok "presence file not clobbered" s6 || bad "presence file not clobbered" s6
[ -x "$WS/newrepo/.githooks/pre-commit" ] && ok "hooks stamped executable" s6 || bad "hooks stamped executable" s6
run1="$( oc_in "$WS/OliverCode" bootstrap "$WS/newrepo" 2>&1 )"
run2="$( oc_in "$WS/OliverCode" bootstrap "$WS/newrepo" 2>&1 )"
[ "$run1" = "$run2" ] && ok "bootstrap idempotent (same report twice)" s6 || bad "bootstrap idempotent (same report twice)" s6

# --------------------------------------------------------------- S8 backout
say "--- S8: the documented backout removes everything ---"
new_case s8
mk_oc "$WS/OliverCode"; mk_repo "$WS/app"
mkdir -p "$H/.claude/skills/vendor-skill" "$H/elsewhere/other-skill"
printf 'original rules\n' > "$H/.claude/CLAUDE.md"
ln -s "$H/elsewhere/other-skill" "$H/.claude/skills/other-skill"
cat > "$H/.claude/settings.json" <<'JSON'
{"model": "opus", "hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "~/mine.sh"}]}]}}
JSON
oc install >/dev/null 2>&1
register "$WS/OliverCode" app
oc sync-hooks >/dev/null 2>&1
probe_blocked "$WS/app" || bad "precondition: hooks active before backout" s8
grep -q "scripts/hooks/" "$H/.claude/settings.json" || bad "precondition: install wrote its settings.json hooks" s8
[ -L "$H/.claude/VOICE.md" ] || bad "precondition: install linked VOICE.md" s8
oc uninstall >/dev/null 2>&1 && ok "uninstall exits 0" s8 || bad "uninstall exits 0" s8
git -C "$WS/app" config --unset core.hooksPath
grep -q "original rules" "$H/.claude/CLAUDE.md" && [ ! -L "$H/.claude/CLAUDE.md" ] \
  && ok "backout restores original rules" s8 || bad "backout restores original rules" s8
[ ! -e "$H/.claude/VOICE.md" ] && [ ! -L "$H/.claude/VOICE.md" ] \
  && ok "backout removes the VOICE.md link" s8 || bad "backout removes the VOICE.md link" s8
n_links="$(find "$H/.claude" -type l -lname "*/OliverCode/*" 2>/dev/null | wc -l | tr -d ' ')"
[ "$n_links" = "0" ] && ok "backout leaves no link into OliverCode" s8 || bad "backout leaves no link into OliverCode ($n_links left)" s8
grep -q "scripts/hooks/" "$H/.claude/settings.json" \
  && bad "backout leaves OliverCode hook entries in settings.json" s8 || ok "backout removes the settings.json hook entries" s8
python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d=={"model":"opus","hooks":{"PreToolUse":[{"matcher":"Edit","hooks":[{"type":"command","command":"~/mine.sh"}]}]}}' \
  "$H/.claude/settings.json" 2>/dev/null \
  && ok "backout keeps the owner's own settings and hook" s8 || bad "backout keeps the owner's own settings and hook" s8
[ -d "$H/.claude/skills/vendor-skill" ] && [ "$(readlink "$H/.claude/skills/other-skill")" = "$H/elsewhere/other-skill" ] \
  && ok "backout keeps the owner's skill folder and foreign link" s8 || bad "backout keeps the owner's skill folder and foreign link" s8
oc uninstall >/dev/null 2>&1 && ok "uninstall twice exits 0" s8 || bad "uninstall twice exits 0" s8
# With hooksPath unset the secret commits again: the commit must SUCCEED for the gates to be gone.
( cd "$WS/app" && printf 'KEY="sk-%s"\n' "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" > leak-probe.txt && git add leak-probe.txt \
  && HOME="$H" git -c user.email=rehearsal -c user.name=rehearsal commit -qm probe >/dev/null 2>&1 ) \
  && ok "backout: hooks genuinely gone (secret commits again)" s8 || bad "backout: hooks still firing after unset" s8

say "--- S8b: backout after the checkout moved leaves nothing behind ---"
new_case s8b
mk_oc "$WS/OliverCode"
oc_in "$WS/OliverCode" install >/dev/null 2>&1
mv "$WS/OliverCode" "$WS/Moved"
oc_in "$WS/Moved" uninstall >/dev/null 2>&1 \
  && ok "uninstall from the moved checkout exits 0" s8b || bad "uninstall from the moved checkout exits 0" s8b
n_left="$(find "$H/.claude" -type l 2>/dev/null | wc -l | tr -d ' ')"
[ "$n_left" = "0" ] && ok "no dangling link left after a move" s8b || bad "no dangling link left after a move ($n_left left)" s8b
[ ! -e "$H/.claude/settings.json" ] && ok "settings.json that held only OliverCode's hooks is gone" s8b \
  || bad "settings.json that held only OliverCode's hooks is gone" s8b
n_files="$(find "$H/.claude" -type f 2>/dev/null | wc -l | tr -d ' ')"
[ "$n_files" = "0" ] && ok "no file of OliverCode's left in ~/.claude, install record included" s8b \
  || bad "no file of OliverCode's left in ~/.claude ($n_files left)" s8b

# --------------------------------------------------------------- S9 idempotency
say "--- S9: every command safe to run twice ---"
new_case s9
mk_oc "$WS/OliverCode"; mk_repo "$WS/app"
oc install >/dev/null 2>&1 && oc install >/dev/null 2>&1 && ok "install x2" s9 || bad "install x2" s9
register "$WS/OliverCode" app
oc sync-hooks >/dev/null 2>&1 && oc sync-hooks >/dev/null 2>&1 && ok "sync-hooks x2" s9 || bad "sync-hooks x2" s9
probe_blocked "$WS/app" && ok "still enforcing after re-runs" s9 || bad "still enforcing after re-runs" s9

# --------------------------------------------------------------- S10 update
say "--- S10: update pulls the tracking branch and re-syncs ---"
new_case s10
mk_oc "$WS/origin"
git -C "$WS/origin" branch -m main 2>/dev/null
mk_repo "$WS/app"
git clone -q "$WS/origin" "$WS/OliverCode"
# No chmod here: the clone takes each file's mode from the commit, and a chmod would dirty the tracked files.
register "$WS/OliverCode" app  # olivercode.local.json is gitignored, so the clone stays clean for update
git -C "$WS/OliverCode" diff --quiet || bad "precondition: update clone has no changed tracked file" s10
( cd "$WS/origin" && printf '\n# upstream change\n' >> README.md \
  && git add README.md && git -c user.email=rehearsal -c user.name=rehearsal commit -q -m upstream --no-verify )
oc_in "$WS/OliverCode" update >/dev/null 2>&1
grep -q "upstream change" "$WS/OliverCode/README.md" && ok "update pulled upstream commit" s10 || bad "update pulled upstream commit" s10
[ -x "$WS/app/.githooks/pre-commit" ] && ok "update re-synced the private repos' hooks" s10 || bad "update re-synced the private repos' hooks" s10

# ------------------------------------------------- S11 probe in a no-commit repo
say "--- S11: the probe script works in a repo with no commits ---"
new_case s11
mk_oc "$WS/OliverCode"
mkdir -p "$WS/fresh" && git -C "$WS/fresh" init -q .
register "$WS/OliverCode" fresh
oc sync-hooks >/dev/null 2>&1
( cd "$WS/fresh" && HOME="$H" bash "$WS/OliverCode/scripts/qa/probe-secret-gate.sh" ) >/dev/null 2>&1 \
  && ok "probe-secret-gate.sh passes and cleans up with no HEAD" s11 \
  || bad "probe-secret-gate.sh passes and cleans up with no HEAD" s11
[ ! -e "$WS/fresh/leak-probe.txt" ] && ok "probe leaves no file behind" s11 || bad "probe leaves no file behind" s11
# A commit that fails for another reason must read as inconclusive, never as proof.
mkdir -p "$WS/ungated" && git -C "$WS/ungated" init -q . && git -C "$WS/ungated" config user.useConfigOnly true
( cd "$WS/ungated" && HOME="$H" bash "$WS/OliverCode/scripts/qa/probe-secret-gate.sh" ) >/dev/null 2>&1 \
  && bad "probe counted a non-Gate-1 failure as proof" s11 || ok "probe rejects a commit that failed outside Gate 1" s11

# --------------------------------------------------------------- S12 zero-config
say "--- S12: zero-config clone basics ---"
new_case s12
mk_oc "$WS/OliverCode"
for cmd in "--help" "health" "place"; do
  oc_in "$WS/OliverCode" $cmd >/dev/null 2>&1 \
    && ok "olivercode $cmd" s12 || bad "olivercode $cmd" s12
done
for gate in docs refs; do  # CI runs validate.sh --tree (every gate and the smoke tests) before this script, so only the docs and references gates run here
  (cd "$WS/OliverCode" && HOME="$H" bash scripts/validate.sh --gate "$gate") >/dev/null 2>&1 \
    && ok "validate.sh --gate $gate on a clean copy" s12 || bad "validate.sh --gate $gate on a clean copy" s12
done

# ----------------------------------------------------------- S13 a fork's first commit
say "--- S13: a fork carrying the owner's backlog config makes its first commit ---"
new_case s13
mk_oc "$WS/OliverCode"
git -C "$WS/OliverCode" remote remove origin >/dev/null 2>&1
git -C "$WS/OliverCode" remote add origin https://github.com/someone-else/their-fork.git
HOOKS="$(cd "$WS/OliverCode" && python3 -c 'import sys; sys.path.insert(0, "scripts"); from pathlib import Path; from lib import repo_gates; print(repo_gates.hook_templates(Path(".")))')"
printf 'Fix the first thing (#1)\n' > "$WS/msg.txt"
FORK_OUT="$(cd "$WS/OliverCode" && HOME="$H" bash "$HOOKS/commit-msg" "$WS/msg.txt" 2>&1)"; FORK_CODE=$?
[ "$FORK_CODE" -eq 0 ] && ! printf '%s' "$FORK_OUT" | grep -q "no such story" \
  && ok "the commit-msg gate does not block a fork on the owner's story numbers" s13 || bad "the commit-msg gate does not block a fork on the owner's story numbers" s13
printf '%s' "$FORK_OUT" | grep -q "backlog-setup --apply" \
  && ok "the gate's note names backlog-setup" s13 || bad "the gate's note names backlog-setup" s13

say ""
say "================ REHEARSAL: $PASS passed, $FAIL failed ================"
[ -n "$FAILED_NAMES" ] && say "failing cases:$FAILED_NAMES"
[ "$FAIL" -eq 0 ]
