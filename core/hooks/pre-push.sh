#!/usr/bin/env bash
# Pre-push hook. Block = no push.
# Generated from a shared hook source, and `olivercode sync-hooks` replaces a hand edit made here.
# The secret patterns below are the same list the pre-commit secrets gate uses.
# Gate 0 refuses a push to any branch but the default. Gate 1 refuses a history rewrite of an existing remote ref. Gate 2 scans every commit
# the push sends for secrets, including a secret added and removed inside the range. Gate 3 refuses a commit whose subject starts with WIP. Gate 4, beside the
# public pre-commit hook only, refuses an unpublished commit that carries your personal address. Gate 5 refuses a
# push to the default branch (or main or master) whose tree has no passing full validation on record (olivercode validated).
set -euo pipefail

HOOK_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"

ZERO_SHA="0000000000000000000000000000000000000000"
# The launcher: OLIVERCODE_LAUNCHER, else the first executable of `olivercode` on PATH, the path a passing validation recorded
# and the scripts/olivercode of the checkout ~/.claude/CLAUDE.md links to, which is where `olivercode land` runs from. A recorded path
# whose worktree is gone is skipped, so a plain push from a fleet-repo worktree resolves with no setup.
resolve_launcher() {
  local c oc
  [ -n "${OLIVERCODE_LAUNCHER:-}" ] && { printf '%s' "$OLIVERCODE_LAUNCHER"; return; }
  oc="$(dirname "$(readlink "$HOME/.claude/CLAUDE.md" 2>/dev/null)" 2>/dev/null || true)"
  for c in "$(command -v olivercode 2>/dev/null || true)" "$(cat "${OLIVERCODE_HOME:-$HOME/.olivercode}/launcher" 2>/dev/null || true)" "$oc/scripts/olivercode"; do
    if [ -n "$c" ] && [ -x "$c" ]; then printf '%s' "$c"; return; fi
  done
}
LAUNCHER="$(resolve_launcher)"
REMOTE="${1:-}"   # git passes the remote's name, or the URL when the push names one
PUSH_INPUT="$(cat)"
VIOLATIONS=0

{{SECRET_PATTERNS}}
DEFAULT_BRANCH="$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's|^origin/||' || true)"
echo "[pre-push] Gate 0/5: only the default branch is pushed..."
while read -r local_ref local_sha remote_ref remote_sha; do
  [ -z "$local_ref" ] && continue
  [ "$local_sha" = "$ZERO_SHA" ] && continue    # deleting a ref is the clean-up this gate wants
  case "$remote_ref" in refs/heads/*) ;; *) continue ;; esac
  case "$remote_ref" in refs/heads/main|refs/heads/master|"refs/heads/${DEFAULT_BRANCH:-main}") continue ;; esac
  if [ "${ALLOW_BRANCH_PUSH:-}" = "1" ]; then
    echo "  ALLOW_BRANCH_PUSH=1 used: $remote_ref pushed on purpose."
    continue
  fi
  echo "  BLOCKED: $remote_ref is not the default branch. Work never waits on a remote branch."
  echo "  Decide now, without asking the owner: (1) fix it and land it on ${DEFAULT_BRANCH:-main}, (2) discard it with its reason on the story, or (3) save it with olivercode wip."
  echo "  A repo that needs this ref on purpose: ALLOW_BRANCH_PUSH=1 git push ..."
  VIOLATIONS=$((VIOLATIONS + 1))
done <<< "$PUSH_INPUT"
if [ $VIOLATIONS -gt 0 ]; then
  echo "PUSH BLOCKED: $VIOLATIONS push(es) to a branch besides the default."
  exit 1
fi

echo "[pre-push] Gate 1/5: force-push / history-rewrite check..."
while read -r local_ref local_sha remote_ref remote_sha; do
  [ -z "$local_ref" ] && continue
  [ "$local_sha" = "$ZERO_SHA" ] && continue    # deleting a ref -- nothing to check
  [ "$remote_sha" = "$ZERO_SHA" ] && continue   # new ref -- nothing to rewrite
  git cat-file -e "$remote_sha^{commit}" 2>/dev/null || continue   # a remote commit this clone lacks: git reports the non-fast-forward itself, and gate 2 still scans
  if ! git merge-base --is-ancestor "$remote_sha" "$local_sha" 2>/dev/null; then
    if [ "${ALLOW_FORCE_PUSH:-}" != "1" ]; then
      echo "  BLOCKED: $remote_ref would be force-pushed (history rewrite) -- $remote_sha is not an ancestor of $local_sha."
      echo "  If this is deliberate: ALLOW_FORCE_PUSH=1 git push ..."
      VIOLATIONS=$((VIOLATIONS + 1))
    fi
  fi
done <<< "$PUSH_INPUT"

if [ $VIOLATIONS -gt 0 ]; then
  echo "PUSH BLOCKED: $VIOLATIONS force-push/history-rewrite issue(s)."
  exit 1
fi
echo "  Gate 1 passed."

echo "[pre-push] Gate 2/5: Secret scan on every commit being pushed..."
while read -r local_ref local_sha remote_ref remote_sha; do
  [ -z "$local_ref" ] && continue
  [ "$local_sha" = "$ZERO_SHA" ] && continue
  # --cc shows the lines a merge commit itself adds, which plain -p leaves out. --no-color, --no-ext-diff and --text keep
  # a color.ui, diff driver or -diff setting from changing the text the patterns read.
  LOG=(git log -p --cc --no-color --no-ext-diff --text --format=)
  if [ "$remote_sha" != "$ZERO_SHA" ] && git cat-file -e "$remote_sha^{commit}" 2>/dev/null; then
    RANGE=("$remote_sha..$local_sha")
  else
    # A new ref, or a remote commit this clone lacks: scan every commit this remote's
    # tracking refs lack. A push to a bare URL matches none, so it scans the whole history.
    RANGE=("$local_sha" --not --remotes="$REMOTE")
  fi
  if ! PATCHES="$("${LOG[@]}" "${RANGE[@]}" -- 2>/dev/null)"; then
    echo "  BLOCKED: git log could not read the commits of $remote_ref (${RANGE[*]})."
    VIOLATIONS=$((VIOLATIONS + 1))
    continue
  fi
  [ -z "$PATCHES" ] && continue
  for pattern in "${SECRET_PATTERNS[@]}"; do
    HIT="$(printf '%s\n' "$PATCHES" | grep -nE -e "$pattern" | grep -E '^[0-9]+:\+' | secret_filter "$pattern" || true)"
    if [ -n "$HIT" ]; then
      # Print each match's file and line number, never the line: it holds the secret.
      printf '%s\n' "$PATCHES" | awk -v want="$(printf '%s\n' "$HIT" | cut -d: -f1 | sed -n '1,3p' | tr '\n' ' ')" '
        BEGIN { n = split(want, a, " "); for (i = 1; i <= n; i++) hit[a[i]] = 1 }
        /^diff / { head = 1; next }
        head && /^\+\+\+ / { file = substr($0, 7); next }
        /^@@/ { head = 0; match($0, / \+[0-9]+/); line = substr($0, RSTART + 2, RLENGTH - 2) + 0; width = substr($0, 1, 3) == "@@@" ? 2 : 1; next }
        !head && !/^\\/ && substr($0, 1, width) !~ /-/ { if (NR in hit) print "  " file ":" line; line++ }'
      echo "  BLOCKED: $remote_ref push range matches secret pattern: $pattern"
      VIOLATIONS=$((VIOLATIONS + 1))
    fi
  done
done <<< "$PUSH_INPUT"

if [ $VIOLATIONS -gt 0 ]; then
  echo "PUSH BLOCKED: $VIOLATIONS potential secret leak(s) in the push range."
  exit 1
fi
echo "  Gate 2 passed."
echo "[pre-push] Gate 3/5: no commit whose subject starts with WIP..."
while read -r local_ref local_sha remote_ref remote_sha; do
  [ -z "$local_ref" ] && continue
  [ "$local_sha" = "$ZERO_SHA" ] && continue
  if [ "$remote_sha" != "$ZERO_SHA" ] && git cat-file -e "$remote_sha^{commit}" 2>/dev/null; then
    SUBJECTS="$(git log --format='%h %s' "$remote_sha..$local_sha" -- 2>/dev/null || true)"
  else
    SUBJECTS="$(git log --format='%h %s' "$local_sha" --not --remotes="$REMOTE" -- 2>/dev/null || true)"
  fi
  HIT="$(printf '%s\n' "$SUBJECTS" | grep -E '^[0-9a-f]+ [Ww][Ii][Pp]([^A-Za-z0-9]|$)' || true)"
  if [ -n "$HIT" ]; then
    printf '%s\n' "$HIT" | sed -n '1,3p' | sed 's/^/  BLOCKED: WIP commit /'
    VIOLATIONS=$((VIOLATIONS + 1))
  fi
done <<< "$PUSH_INPUT"
if [ $VIOLATIONS -gt 0 ]; then
  echo "PUSH BLOCKED: $VIOLATIONS push(es) hold a commit whose subject starts with WIP. Validate the work and reword the commit, or save it with olivercode wip."
  exit 1
fi
echo "  Gate 3 passed."
echo "[pre-push] Gate 4/5: no unpublished commit of a public repo carries your personal address..."
if ! grep -qF 'Pre-commit hook: public repos' "$HOOK_DIR/pre-commit" 2>/dev/null; then
  echo "  Gate 4 not needed (no public pre-commit hook beside this one)."
else
  # personal_rows and my_rows read tab-separated lines that start with an address and a name. the other hook holds the
  # same two functions, and its safe pattern is SAFE_EMAIL in the audit's portability.py.
  # personal_rows PUBLIC keeps each personal address: its domain has a dot, the safe pattern misses it and no
  # PUBLIC entry, an address or an @domain, covers it.
  personal_rows() {
    PUBLIC="$1" SAFE='noreply|no-reply|@example\.|\.invalid$|\.test$|@localhost|@users\.noreply\.github\.com' awk -F'\t' '
      BEGIN { n = split(tolower(ENVIRON["PUBLIC"]), entry, "\n"); for (i = 1; i <= n; i++) published[entry[i]] = 1 }
      { address = tolower($1); domain = address; sub(/^.*@/, "@", domain) }
      domain ~ /^@.*\./ && address !~ ENVIRON["SAFE"] && !(address in published) && !(domain in published)'
  }
  # my_rows keeps each line whose address is user.email or whose name is user.name. Git trims punctuation from the
  # ends of a name it records, so both names are compared without it.
  my_rows() {
    MAIL="$(git config user.email || true)" NAME="$(git config user.name || true)" awk -F'\t' '
      function bare(s) { gsub(/^[ .,:;"\047\\]+|[ .,:;"\047\\]+$/, "", s); return tolower(s) }
      tolower($1) == tolower(ENVIRON["MAIL"]) || (bare($2) != "" && bare($2) == bare(ENVIRON["NAME"]))'
  }
  # The publicAddresses list as HEAD holds it, read as the pre-commit hook's gate_list reads it.
  PUBLIC_ADDRESSES="$(git show HEAD:docs/PII-GATE.json 2>/dev/null | tr '\n' ' ' \
    | sed -n 's/.*"publicAddresses"[[:space:]]*:[[:space:]]*\[\([^]]*\)\].*/\1/p' \
    | grep -o '"[^"]*"' | sed 's/^"//; s/"$//' || true)"
  # Every remote's tracking refs count, because a commit any remote holds is already published.
  HITS="$(while read -r local_ref local_sha remote_ref remote_sha; do
      [ -z "$local_ref" ] && continue
      [ "$local_sha" = "$ZERO_SHA" ] && continue
      held=""   # the commit the remote has for this ref, when this clone holds it
      if [ "$remote_sha" != "$ZERO_SHA" ] && git cat-file -e "$remote_sha^{commit}" 2>/dev/null; then held="$remote_sha"; fi
      git log --format='%ae%x09%an%x09%h%x09author%n%ce%x09%cn%x09%h%x09committer' "$local_sha" --not --remotes $held -- 2>/dev/null || true
    done <<< "$PUSH_INPUT" | personal_rows "$PUBLIC_ADDRESSES" | my_rows \
    | awk -F'\t' '{ print "  BLOCKED: commit " $3 " carries your personal " $4 " address." }' | sort -u)"
  if [ -n "$HITS" ]; then
    printf '%s\n' "$HITS"
    echo "  Fix: git config user.email <your GitHub noreply address>, then give the unpushed commits that identity:"
    echo "  git commit --amend --no-edit sets the committer, --reset-author also sets the author, and git rebase -i -r reaches an earlier commit."
    echo "  An address published on purpose goes under \"publicAddresses\" in docs/PII-GATE.json, committed first under a noreply address."
    echo "PUSH BLOCKED: a personal address would be published."
    exit 1
  fi
  echo "  Gate 4 passed."
fi
echo "[pre-push] Gate 5/5: passing validation on record for a push to the default branch..."
PUSH_DEFAULT_REFS=0
while read -r local_ref local_sha remote_ref remote_sha; do
  [ -z "$local_ref" ] && continue
  [ "$local_sha" = "$ZERO_SHA" ] && continue
  case "$remote_ref" in refs/heads/main|refs/heads/master|"refs/heads/${DEFAULT_BRANCH:-main}") PUSH_DEFAULT_REFS=$((PUSH_DEFAULT_REFS + 1)) ;; esac
done <<< "$PUSH_INPUT"
if [ "$PUSH_DEFAULT_REFS" -eq 0 ]; then
  echo "  Gate 5 not needed (no push to the default branch)."
elif [ ! -x "$LAUNCHER" ]; then
  echo "  BLOCKED: no olivercode launcher resolves, so Gate 5 cannot check for a passing validation."
  echo "  Fix: ln -sf <path to your olivercode checkout>/scripts/olivercode /usr/local/bin/olivercode"
  echo "  or: export OLIVERCODE_LAUNCHER=<path to your olivercode checkout>/scripts/olivercode"
  echo "PUSH BLOCKED: the launcher is missing."
  exit 1
else
  while read -r local_ref local_sha remote_ref remote_sha; do
    [ -z "$local_ref" ] && continue
    [ "$local_sha" = "$ZERO_SHA" ] && continue
    case "$remote_ref" in refs/heads/main|refs/heads/master|"refs/heads/${DEFAULT_BRANCH:-main}") ;; *) continue ;; esac
    "$LAUNCHER" validated check "$local_sha" || VIOLATIONS=$((VIOLATIONS + 1))
  done <<< "$PUSH_INPUT"
  if [ $VIOLATIONS -gt 0 ]; then
    echo "PUSH BLOCKED: no passing full validation on record for the tree pushed to the default branch."
    exit 1
  fi
  echo "  Gate 5 passed."
fi
echo "[pre-push] All gates passed."
exit 0
