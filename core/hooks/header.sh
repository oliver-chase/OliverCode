#!/usr/bin/env bash
# Pre-commit hook: {{VARIANT}}. Block = no commit.
# Generated from a shared hook source, and `olivercode sync-hooks` replaces a hand edit made here.
# Change a gate at that source.
set -euo pipefail
# Every content gate reads bytes. In a UTF-8 locale grep skips a line that holds a byte that is not UTF-8,
# so a secret behind one would pass, and the C locale reads every byte.
export LC_ALL=C

HOOK_DIR="$(cd "$(dirname "$0")" && pwd)"
# Git sets GIT_DIR when it runs a hook in a linked worktree, and `git -C <dir>` then takes
# <dir> as the work tree, so every repo path would point inside .githooks. Git runs a hook
# from the work-tree root, so in that case the root comes from the current directory.
if [ -n "${GIT_DIR:-}" ]; then
  REPO_ROOT="$(git rev-parse --show-toplevel)"
else
  REPO_ROOT="$(git -C "$HOOK_DIR" rev-parse --show-toplevel)"
fi
# A commit checks only what it stages, so a clean commit says nothing about the rest of the tree.
# `validate.sh --tree` sets this to run every gate over every tracked file.
if [ -n "${OLIVERCODE_SCAN_BASE:-}" ]; then
  STAGED_FILES=$(git -C "$REPO_ROOT" -c core.quotepath=off diff --name-only --no-renames --diff-filter=ACMT "$OLIVERCODE_SCAN_BASE..HEAD")
  echo "  Pre-commit gates read the $(printf '%s' "$STAGED_FILES" | grep -c .) files changed since ${OLIVERCODE_SCAN_BASE:0:12}, a tree that passed."
elif [ "${OLIVERCODE_SCAN_TREE:-}" = 1 ]; then
  STAGED_FILES=$(git -C "$REPO_ROOT" -c core.quotepath=off ls-files)
else
  STAGED_FILES=$(git -C "$REPO_ROOT" -c core.quotepath=off diff --cached --name-only --no-renames --diff-filter=ACMT)
fi
cd "$REPO_ROOT"

# Git prints a name with an accent or an em dash quoted unless core.quotepath is off, and a gate that
# read the quoted name would never open the file. A gate also reads what the commit records, which is
# the staged content, because the working copy can hold something else by the time the commit lands.
# A path that is not in the index falls back to the working copy.
# Every staged file is written once into a snapshot folder, so the gates read plain files and never start
# one `git show` per file per gate.
OC_SNAPSHOT="$(mktemp -d "${TMPDIR:-/tmp}/oc-staged.XXXXXX")"
printf '%s\n' "$STAGED_FILES" | sed '/^$/d' \
  | git -C "$REPO_ROOT" checkout-index --prefix="$OC_SNAPSHOT/" --stdin >/dev/null 2>&1 || true
staged_content() {
  if [ -f "$OC_SNAPSHOT/$1" ] && [ ! -L "$OC_SNAPSHOT/$1" ]; then
    cat -- "$OC_SNAPSHOT/$1"
  else
    git -C "$REPO_ROOT" show ":$1" 2>/dev/null || cat -- "$1"
  fi
}
# TEXT_FILES is STAGED_FILES minus every binary file. A content gate reads every staged file, binary included,
# so a key or an address beside a NUL byte still blocks; TEXT_FILES only marks a file binary for a gate that
# reads it differently there, such as PII's stricter address shape. A file is binary when its first 8000 staged
# bytes hold a NUL, git's own test, and no .gitattributes entry changes that: a text file marked -diff or binary
# is still read. A link and a file with no plain copy in the snapshot count as text, because the commit records
# a link's target as its content. Without python3 every file counts as text.
TEXT_FILES=$(printf '%s\n' "$STAGED_FILES" | python3 -c 'import os, sys
root = os.fsencode(sys.argv[1])
for name in sys.stdin.buffer.read().split(b"\n"):
    path = os.path.join(root, name)
    try:
        binary = not os.path.islink(path) and b"\0" in open(path, "rb").read(8000)
    except OSError:
        binary = False
    if name and not binary:
        sys.stdout.buffer.write(name + b"\n")' "$OC_SNAPSHOT" 2>/dev/null) || TEXT_FILES="$STAGED_FILES"
# Every file the index holds, which the repo-local gate reads too.
INDEX_FILES=$(git -C "$REPO_ROOT" -c core.quotepath=off ls-files)
# search_snapshot GREP_ARGS... prints the staged files a gate has to read one by one, text or binary: each one
# where one search over the snapshot matches GREP_ARGS, and each one with no plain copy there. A failed search
# prints them all.
search_snapshot() {
  local file found="" unplain="" plain=()
  while IFS= read -r file; do
    [ -n "$file" ] || continue
    if [ -f "$OC_SNAPSHOT/$file" ] && [ ! -L "$OC_SNAPSHOT/$file" ]; then
      plain+=("./$file")   # grep reads a bare `-` as standard input
    else
      unplain="$unplain$file"$'\n'
    fi
  done <<< "$STAGED_FILES"
  if [ ${#plain[@]} -gt 0 ]; then
    # xargs returns one status for no match and for an error, so sh fails only on a grep status above 1.
    if ! found=$(cd "$OC_SNAPSHOT" && printf '%s\0' "${plain[@]}" | xargs -0 sh -c 'grep "$@"; [ $? -le 1 ]' sh -l "$@" --); then
      printf '%s\n' "$STAGED_FILES"
      return
    fi
  fi
  printf '%s' "$unplain"
  [ -z "$found" ] || printf '%s\n' "$found" | sed 's|^\./||'
}
# gate_list FILE KEY [REV] prints each string in the JSON array KEY of FILE as REV (default HEAD) holds it.
gate_list() {
  # It reads the config from a commit, because a commit that edits the config would otherwise exempt itself.
  git show "${3:-HEAD}:$1" 2>/dev/null | tr '\n' ' ' \
    | sed -n 's/.*"'"$2"'"[[:space:]]*:[[:space:]]*\[\([^]]*\)\].*/\1/p' \
    | grep -o '"[^"]*"' | sed 's/^"//; s/"$//' || true
}
# merged_exempt PATH FILE KEY succeeds when a merge in progress brings PATH unchanged from origin's default branch, whose newest commit lists it under KEY in FILE.
# A merge of that branch commits files that already passed there, which HEAD's lists cannot know. Anything else, as a second parent, an unpushed commit, an edited file or a withdrawn entry, fails and the gate reads HEAD alone.
merged_exempt() {
  local mh_file merged base staged theirs
  mh_file="$(git rev-parse --git-path MERGE_HEAD 2>/dev/null)" || return 1
  [ -f "$mh_file" ] && [ "$(grep -c . "$mh_file")" = 1 ] || return 1
  merged="$(cat "$mh_file")"
  base="$(git symbolic-ref -q --short refs/remotes/origin/HEAD 2>/dev/null)" || return 1
  git merge-base --is-ancestor "$merged" "$base" 2>/dev/null || return 1
  staged="$(git ls-files -s -- "$1" | awk '{print $1, $2, $3}')"
  theirs="$(git ls-tree "$merged" -- "$1" | awk '{print $1, $3, 0}')"
  [ -n "$staged" ] && [ "$staged" = "$theirs" ] || return 1
  matches_glob "$1" "$(gate_list "$2" "$3" "$base")"
}
# matches_glob PATH GLOBS succeeds when PATH matches one of the newline-separated GLOBS.
matches_glob() {
  local glob
  while IFS= read -r glob; do
    [ -n "$glob" ] || continue
    case "$1" in $glob) return 0 ;; esac
  done <<< "$2"
  return 1
}

# resolve_launcher prints the launcher: OLIVERCODE_LAUNCHER, else the first executable of `olivercode` on PATH, the path a passing validation recorded
# and the scripts/olivercode of the checkout ~/.claude/CLAUDE.md links to, which is where `olivercode land` runs from. A recorded path
# whose worktree is gone is skipped, so a plain push from a fleet-repo worktree resolves with no setup.
resolve_oc_root() { [ -n "${OLIVERCODE_ROOT:-}" ] && { printf '%s' "$OLIVERCODE_ROOT"; return; }; local l; l="$(readlink "$HOME/.claude/CLAUDE.md" 2>/dev/null || true)"; [ -n "$l" ] && dirname "$l"; return 0; }
# gh_limited ARGS runs `gh ARGS` through the launcher's rate limit, and straight through gh when no launcher is installed.
gh_limited() { if [ -n "$LAUNCHER" ]; then "$LAUNCHER" gh-limit run -- gh "$@"; else gh "$@"; fi; }
resolve_launcher() {
  local c oc
  [ -n "${OLIVERCODE_LAUNCHER:-}" ] && { printf '%s' "$OLIVERCODE_LAUNCHER"; return; }
  oc="$(resolve_oc_root)"
  [ -n "$oc" ] && oc="$oc/scripts/olivercode"
  for c in "$(command -v olivercode 2>/dev/null || true)" "$(cat "${OLIVERCODE_HOME:-$HOME/.olivercode}/launcher" 2>/dev/null || true)" "$oc"; do
    if [ -n "$c" ] && [ -x "$c" ]; then printf '%s' "$c"; return; fi
  done
}
LAUNCHER="$(resolve_launcher)"

VIOLATIONS=0
