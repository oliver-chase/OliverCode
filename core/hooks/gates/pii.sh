# Block commits containing personal identifiers: home folder paths and email addresses.
# A repo whose own files must hold a pattern, such as a gate that names the patterns it blocks, lists
# those files under "exempt" in docs/PII-GATE.json. A personal address from git
# history or user.email blocks even there, unless "publicAddresses" covers it, and so does a personal commit identity.
echo "[pre-commit] Gate {{N}}/{{TOTAL}}: PII scan..."
PII_EXEMPT="$(gate_list docs/PII-GATE.json exempt)"

# A test or mock file is scanned like any other, except that obvious placeholders may stay: example addresses,
# the SSH form of a GitHub remote and a handful of fake home folders. A real path or address in a fixture blocks.
strip_fixture_placeholders() {
  case "$1" in
    tests/*|*/tests/*|*.test.*|*_test.*|*__tests__*|*/mocks/*|*.mock.*|*_mock.*)
      sed -E 's#[A-Za-z0-9._%+-]+@(example\.(com|org|net|invalid)|anthropic\.com)#X#g; s#[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+test([^A-Za-z0-9.-]|$)#X\2#g; s#git@github\.com#X#g; s#/(Users|home)/(example|someone|me|x)([/"'"'"' ]|$)#X\3#g' ;;
    *) cat ;;
  esac
}

{{PII_ROWS}}
PII_PUBLIC="$(gate_list docs/PII-GATE.json publicAddresses)"

# A tree scan commits nothing, so it reads no commit identity.
if [ "${OLIVERCODE_SCAN_TREE:-}" != 1 ]; then
  # ident_row ROLE prints the personal address and the name git would record for ROLE, or nothing.
  ident_row() {
    local ident mail
    ident="$(git var "GIT_$1_IDENT" 2>/dev/null || true)"
    mail="${ident##*<}"
    printf '%s\t%s\n' "${mail%%>*}" "${ident% <*}" | personal_rows "$PII_PUBLIC"
  }
  PII_REFUSED=""
  [ -z "$(ident_row COMMITTER)" ] || PII_REFUSED="committer"
  [ -z "$(ident_row AUTHOR | my_rows)" ] || PII_REFUSED="${PII_REFUSED:+$PII_REFUSED and }author"
  if [ -n "$PII_REFUSED" ]; then
    echo "  BLOCKED: personal $PII_REFUSED address on a commit in a public repo."
    echo "  Fix: git config user.email <your GitHub noreply address>. An amend keeps the old author, so add --reset-author."
    echo "  An address published on purpose goes under \"publicAddresses\" in docs/PII-GATE.json, committed first under a noreply address."
    VIOLATIONS=$((VIOLATIONS + 1))
  fi
fi

# Publishing a file publishes the address in it, so no exemption or skipped path covers a personal address that
# history or user.email holds. The list sits where no staged path can, and leaves with the snapshot.
mkdir -p "$OC_SNAPSHOT/.git"
PII_KNOWN="$OC_SNAPSHOT/.git/personal-addresses"
{ git log --all --format='%ae%n%ce' 2>/dev/null || true; git config user.email || true; } \
  | personal_rows "$PII_PUBLIC" | sort -u > "$PII_KNOWN"
PII_HELD=$'\n'   # the files that hold one; the patterns below skip them, so no matching line prints the address
if [ -s "$PII_KNOWN" ]; then
  while IFS= read -r file; do
    case "$file" in ''|docs/PII-GATE.json) continue ;; esac
    # grep reads to the end, so staged_content never gets SIGPIPE, which pipefail would read as no match.
    # -a: a file that holds a NUL byte is read as text too, so a known address beside one still blocks.
    lines="$(staged_content "$file" 2>/dev/null | grep -aniF -f "$PII_KNOWN" | cut -d: -f1 | sed -n '1,3p' | tr '\n' ' ' || true)"   # numbers only: the line holds the address
    [ -n "$lines" ] || continue
    echo "  BLOCKED: $file:${lines% } holds a personal address from git history or user.email."
    PII_HELD="$PII_HELD$file"$'\n'
    VIOLATIONS=$((VIOLATIONS + 1))
  done <<< "$(search_snapshot -iF -f "$PII_KNOWN")"
  if [ "$PII_HELD" != $'\n' ]; then
    echo "  Fix: remove the address. One published on purpose goes under \"publicAddresses\" in docs/PII-GATE.json, committed first under a noreply address."
  fi
fi

PII_PATTERNS=(
  '(^|[^[:alnum:]._/-])/Users/[A-Za-z0-9._-]+([/"'\'' ]|$)'                   # macOS home directory paths, with or without a trailing slash
  '(^|[^[:alnum:]._/-])/home/[A-Za-z0-9._-]+([/"'\'' ]|$)'                    # Linux home directory paths
  '[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}'  # Email addresses (any domain)
)
# A binary file's random bytes occasionally spell the loose address shape above, so there the local part
# must run 3 or more characters and the domain end in one from a common list, which a random byte run rarely does.
PII_EMAIL_BINARY='[a-zA-Z0-9._%+-]{3,}@[a-zA-Z0-9.-]+\.(com|org|net|edu|gov|io|co|info|biz|me|app|dev|ai)([^A-Za-z0-9]|$)'

# One shared search names the files to read. Removing a placeholder below can join its neighbours into a match,
# so the search also takes each placeholder: the address pattern covers all but the fixture home folders.
PII_SEARCH=(-e '/(Users|home)/(example|someone|me|x)([/"'\'' ]|$)')
for pattern in "${PII_PATTERNS[@]}"; do PII_SEARCH+=(-e "$pattern"); done
PII_CANDIDATES="$(search_snapshot -E "${PII_SEARCH[@]}")"

if [ -n "$PII_CANDIDATES" ]; then
  while IFS= read -r file; do
    case "$file" in
      *.env.example|.gitignore|docs/PII-GATE.json|.githooks/pre-commit|.githooks/pre-push|.githooks/commit-msg) continue ;;
    esac
    matches_glob "$file" "$PII_EXEMPT" && continue
    case "$PII_HELD" in *$'\n'"$file"$'\n'*) continue ;; esac
    merged_exempt "$file" docs/PII-GATE.json exempt && continue
    # Strip known non-PII strings before matching. `git@github.com` is the SSH form npm
    # writes into package-lock.json for a git dependency, a protocol user on a public host,
    # so a lockfile with a git dependency stays committable.
    #
    # The strip works on the match, so anything else on the same line is still scanned.
    # Its class is positive and bounded to owner/repo, which is all a GitHub remote is,
    # so a separator after the repo name ends the strip. The `#<sha>` fragment is left in
    # place, since a tag name after it could hide an address. The left boundary stops a
    # longer word such as `notgit@github.com` from anchoring the exemption.
    # A shell variable drops a NUL byte, so the file is read once into a temp file instead, and each pattern searches that.
    pii_tmp=$(mktemp "${TMPDIR:-/tmp}/oc-pii-scan.XXXXXX")
    staged_content "$file" 2>/dev/null | sed -E 's#(^|[^A-Za-z0-9._%+-])git\+ssh://git@github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+#\1#g; s#(^|[^A-Za-z0-9._%+-])git@github\.com:[A-Za-z0-9._-]+/[A-Za-z0-9._-]+#\1#g' | strip_fixture_placeholders "$file" > "$pii_tmp" 2>/dev/null || true
    # A binary file gets the stricter address shape in place of the loose one; its home-path patterns are unchanged.
    case $'\n'"$TEXT_FILES"$'\n' in
      *$'\n'"$file"$'\n'*) file_patterns=("${PII_PATTERNS[@]}") ;;
      *) file_patterns=("${PII_PATTERNS[@]:0:2}" "$PII_EMAIL_BINARY") ;;
    esac
    for pattern in "${file_patterns[@]}"; do
      # -a: a file that holds a NUL byte is read as text too, so an address beside one still blocks.
      if hits=$(grep -anE -e "$pattern" < "$pii_tmp"); then
        printf '%s\n' "$hits" | cut -d: -f1 | sed "s|^|  $file:|"   # the line number only: the line holds the address
        echo "  BLOCKED: $file contains PII matching pattern: $pattern"
        VIOLATIONS=$((VIOLATIONS + 1))
      fi
    done
    rm -f "$pii_tmp"
  done <<< "$PII_CANDIDATES"
fi

if [ $VIOLATIONS -gt 0 ]; then
  echo ""
  echo "=========================================="
  echo "COMMIT BLOCKED: $VIOLATIONS PII violation(s) found."
  echo "Use <workspace-root> placeholders for paths. Remove personal identifiers."
  echo "=========================================="
  exit 1
fi

echo "  Gate {{N}} passed."
