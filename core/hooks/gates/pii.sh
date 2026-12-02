# Block commits containing personal identifiers: home folder paths and email addresses.
# A repo whose own files must hold a pattern, such as a gate that names the patterns it blocks, lists
# those files under "exempt" in docs/PII-GATE.json, each with a line in "reasons". A personal address from git
# history or user.email blocks even there, unless "publicAddresses" covers it, and so does a personal commit identity.
echo "[pre-commit] Gate {{N}}/{{TOTAL}}: PII scan..."
PII_EXEMPT="$(gate_list docs/PII-GATE.json exempt)"

# A test or mock file is scanned like any other, except that obvious placeholders may stay: example addresses,
# the SSH form of a GitHub remote and a handful of fake home folders. A real path or address in a fixture blocks.
strip_fixture_placeholders() {
  case "$1" in
    tests/*|*/tests/*|*.test.*|*_test.*|*__tests__*|*/mocks/*|*.mock.*|*_mock.*)
      sed -E 's#[A-Za-z0-9._%+-]+@(example\.(com|org|net|invalid|test)|anthropic\.com)#X#g; s#git@github\.com#X#g; s#/(Users|home)/(example|someone|me|x)([/"'"'"' ]|$)#X\3#g' ;;
    *) cat ;;
  esac
}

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
    lines="$(staged_content "$file" 2>/dev/null | grep -niF -f "$PII_KNOWN" | cut -d: -f1 | sed -n '1,3p' | tr '\n' ' ' || true)"   # numbers only: the line holds the address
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

# One shared search names the files to read. Removing a placeholder below can join its neighbours into a match,
# so the search also takes each placeholder: the address pattern covers all but the fixture home folders.
PII_SEARCH=(-e '/(Users|home)/(example|someone|me|x)([/"'\'' ]|$)')
for pattern in "${PII_PATTERNS[@]}"; do PII_SEARCH+=(-e "$pattern"); done
PII_CANDIDATES="$(search_snapshot -E "${PII_SEARCH[@]}")"

for pattern in "${PII_PATTERNS[@]}"; do
  if [ -n "$PII_CANDIDATES" ]; then
    while IFS= read -r file; do
      case "$file" in
        *.env.example|.gitignore|docs/PII-GATE.json|.githooks/*) continue ;;
      esac
      matches_glob "$file" "$PII_EXEMPT" && continue
      case "$PII_HELD" in *$'\n'"$file"$'\n'*) continue ;; esac
      # Strip known non-PII strings before matching. `git@github.com` is the SSH form npm
      # writes into package-lock.json for a git dependency, a protocol user on a public host,
      # so a lockfile with a git dependency stays committable.
      #
      # The strip works on the match, so anything else on the same line is still scanned.
      # Its class is positive and bounded to owner/repo, which is all a GitHub remote is,
      # so a separator after the repo name ends the strip. The `#<sha>` fragment is left in
      # place, since a tag name after it could hide an address. The left boundary stops a
      # longer word such as `notgit@github.com` from anchoring the exemption.
      if hits=$(staged_content "$file" 2>/dev/null | sed -E 's#(^|[^A-Za-z0-9._%+-])git\+ssh://git@github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+#\1#g; s#(^|[^A-Za-z0-9._%+-])git@github\.com:[A-Za-z0-9._-]+/[A-Za-z0-9._-]+#\1#g' | strip_fixture_placeholders "$file" | grep -nE -e "$pattern"); then
        printf '%s\n' "$hits" | cut -d: -f1 | sed "s|^|  $file:|"   # the line number only: the line holds the address
        echo "  BLOCKED: $file contains PII matching pattern: $pattern"
        VIOLATIONS=$((VIOLATIONS + 1))
      fi
    done <<< "$PII_CANDIDATES"
  fi
done

if [ $VIOLATIONS -gt 0 ]; then
  echo ""
  echo "=========================================="
  echo "COMMIT BLOCKED: $VIOLATIONS PII violation(s) found."
  echo "Use <workspace-root> placeholders for paths. Remove personal identifiers."
  echo "=========================================="
  exit 1
fi

echo "  Gate {{N}} passed."
