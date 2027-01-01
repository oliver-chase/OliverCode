#!/usr/bin/env bash
# Pre-push hook. Block = no push.
# Generated from a shared hook source, and `olivercode sync-hooks` replaces a hand edit made here.
# The secret patterns below are the same list the pre-commit secrets gate uses.
# Gate 0 refuses a push to any branch but the default. Gate 1 refuses a history rewrite of an existing remote ref. Gate 2 scans every commit
# the push sends for secrets, in its patch and in its message, including a secret added and removed inside the range. Gate 3 refuses a commit whose subject starts with WIP. Gate 4, beside the
# public pre-commit hook only, refuses an unpublished commit that carries your personal address. Gate 5 refuses a
# push to the default branch (or main or master) whose tree has no passing validation on record (olivercode validated).
set -euo pipefail
# In a UTF-8 locale grep skips a line that holds a byte that is not UTF-8, so a secret behind one would pass.
export LC_ALL=C

HOOK_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"

ZERO_SHA="0000000000000000000000000000000000000000"
{{RESOLVE_LAUNCHER}}LAUNCHER="$(resolve_launcher)"
REMOTE="${1:-}"   # git passes the remote's name, or the URL when the push names one
PUSH_INPUT="$(awk -v z="$ZERO_SHA" '$2 != z')"   # a deleted ref (local sha all zeros) is the clean-up Gate 0 wants, so no gate reads it
VIOLATIONS=0

{{SECRET_PATTERNS}}
{{GATE_LIST}}
# push_range LOCAL_SHA REMOTE_SHA sets RANGE to the commits the push adds.
push_range() {
  if [ "$2" != "$ZERO_SHA" ] && git cat-file -e "$2^{commit}" 2>/dev/null; then
    RANGE=("$2..$1")
  else
    # A new ref, or a remote commit this clone lacks: every commit this remote's
    # tracking refs lack. A push to a bare URL matches none, so it is the whole history.
    RANGE=("$1" --not --remotes="$REMOTE")
  fi
}
DEFAULT_BRANCH="$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's|^origin/||' || true)"
DEFAULT_SHAS=""
echo "[pre-push] Gate 0/5: only the default branch is pushed..."
while read -r local_ref local_sha remote_ref remote_sha; do
  [ -z "$local_ref" ] && continue
  case "$remote_ref" in refs/heads/*) ;; *) continue ;; esac
  case "$remote_ref" in refs/heads/main|refs/heads/master|"refs/heads/${DEFAULT_BRANCH:-main}") DEFAULT_SHAS="$DEFAULT_SHAS $local_sha"; continue ;; esac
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
  # --cc shows the lines a merge commit itself adds, which plain -p leaves out. --no-color, --no-ext-diff and --text keep
  # a color.ui, diff driver or -diff setting from changing the text the patterns read.
  LOG=(git log -p --cc --no-color --no-ext-diff --text --format=)
  push_range "$local_sha" "$remote_sha"
  if ! PATCHES="$("${LOG[@]}" "${RANGE[@]}" -- 2>/dev/null)" || ! MESSAGES="$(git log --no-color --format='commit %h%n%B' "${RANGE[@]}" -- 2>/dev/null)"; then
    echo "  BLOCKED: git log could not read the commits of $remote_ref (${RANGE[*]})."
    VIOLATIONS=$((VIOLATIONS + 1))
    continue
  fi
  [ -z "$PATCHES$MESSAGES" ] && continue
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
    HIT="$(printf '%s\n' "$MESSAGES" | grep -nE -e "$pattern" | secret_filter "$pattern" || true)"
    if [ -n "$HIT" ]; then
      # Print the commit, never the line: it holds the secret.
      printf '%s\n' "$MESSAGES" | awk -v want="$(printf '%s\n' "$HIT" | cut -d: -f1 | sed -n '1,3p' | tr '\n' ' ')" '
        BEGIN { n = split(want, a, " "); for (i = 1; i <= n; i++) hit[a[i]] = 1 }
        /^commit [0-9a-f]+$/ { commit = $2; next }
        NR in hit { print "  commit " commit " message" }'
      echo "  BLOCKED: $remote_ref push range holds a commit message that matches secret pattern: $pattern"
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
  push_range "$local_sha" "$remote_sha"
  SUBJECTS="$(git log --format='%h %s' "${RANGE[@]}" -- 2>/dev/null || true)"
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
{{PII_ROWS}}
  # The publicAddresses list as each pushed commit holds it.
  PUBLIC_ADDRESSES="$(while read -r local_ref local_sha remote_ref remote_sha; do
      [ -z "$local_ref" ] && continue
      gate_list docs/PII-GATE.json publicAddresses "$local_sha"
    done <<< "$PUSH_INPUT")"
  # Every remote's tracking refs count, because a commit any remote holds is already published.
  HITS="$(while read -r local_ref local_sha remote_ref remote_sha; do
      [ -z "$local_ref" ] && continue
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
if [ -z "$DEFAULT_SHAS" ]; then
  echo "  Gate 5 not needed (no push to the default branch)."
elif [ ! -x "$LAUNCHER" ] && [ -z "${OLIVERCODE_LAUNCHER:-}" ] && [ ! -e "$HOME/.claude/.olivercode-install.json" ]; then
  # No olivercode on this computer: the repo's own scripts/validate.sh speaks for the pushed commit.
  for sha in $DEFAULT_SHAS; do
    if [ "$sha" != "$(git rev-parse HEAD)" ] || [ -n "$(git status --porcelain)" ]; then
      echo "  BLOCKED: with no olivercode here, Gate 5 runs scripts/validate.sh, which needs a clean checkout at the commit pushed ($sha)."
      echo "  Fix: commit or stash your changes and check out the commit you push."
      VIOLATIONS=$((VIOLATIONS + 1))
    elif [ ! -f scripts/validate.sh ]; then
      echo "  BLOCKED: no olivercode here and the repo has no scripts/validate.sh to check the commit with."
      echo "  Fix: add scripts/validate.sh, or install olivercode and run olivercode bootstrap."
      VIOLATIONS=$((VIOLATIONS + 1))
    elif ! bash scripts/validate.sh </dev/null; then
      echo "  BLOCKED: scripts/validate.sh failed on $sha. The failed check is named above."
      VIOLATIONS=$((VIOLATIONS + 1))
    fi
    [ $VIOLATIONS -gt 0 ] && break
  done
  if [ $VIOLATIONS -gt 0 ]; then
    echo "PUSH BLOCKED: scripts/validate.sh does not pass for the commit pushed to the default branch."
    exit 1
  fi
  echo "  Gate 5 passed (scripts/validate.sh, no olivercode)."
elif [ ! -x "$LAUNCHER" ]; then
  echo "  BLOCKED: no olivercode launcher resolves, so Gate 5 cannot check for a passing validation."
  echo "  Fix: ln -sf <path to your olivercode checkout>/scripts/olivercode /usr/local/bin/olivercode"
  echo "  or: export OLIVERCODE_LAUNCHER=<path to your olivercode checkout>/scripts/olivercode"
  echo "PUSH BLOCKED: the launcher is missing."
  exit 1
else
  for sha in $DEFAULT_SHAS; do
    "$LAUNCHER" validated check "$sha" || VIOLATIONS=$((VIOLATIONS + 1))
  done
  if [ $VIOLATIONS -gt 0 ]; then
    echo "PUSH BLOCKED: no passing validation on record for the tree pushed to the default branch."
    exit 1
  fi
  echo "  Gate 5 passed."
fi
echo "[pre-push] All gates passed."
exit 0
