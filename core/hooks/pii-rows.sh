# personal_rows and my_rows read tab-separated lines that start with an address and a name. The commit gate and the
# push hook are built with this one copy. Its safe pattern is SAFE_EMAIL in the audit's portability.py.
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
