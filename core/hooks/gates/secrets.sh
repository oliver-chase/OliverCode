# Block commits containing API keys, tokens, JWTs, private keys.
echo "[pre-commit] Gate {{N}}/{{TOTAL}}: Secret scan..."

{{SECRET_PATTERNS}}
# One shared search for any pattern rules out every file that matches none, and only the rest reach the
# per-pattern loop below. A file matches the union exactly when it matches at least one pattern.
SECRET_GREP_ARGS=()
for pattern in "${SECRET_PATTERNS[@]}"; do SECRET_GREP_ARGS+=(-e "$pattern"); done
SECRET_CANDIDATES="$(search_snapshot -E "${SECRET_GREP_ARGS[@]}")"
if [ -n "$SECRET_CANDIDATES" ]; then
  secret_tmp=$(mktemp "${TMPDIR:-/tmp}/oc-secret-scan.XXXXXX")
  while IFS= read -r file; do
    [ -n "$file" ] || continue
    # No path is exempt: a fake key in a test file still reaches the remote. secret_filter
    # (the shared secret patterns above) names what a line may carry to pass. The staged copy is read once
    # into a file and every pattern scans that file.
    staged_content "$file" > "$secret_tmp" 2>/dev/null
    for pattern in "${SECRET_PATTERNS[@]}"; do
      # Captured, never piped into `grep -q` or `head`: an early exit there sends SIGPIPE
      # upstream, pipefail turns it into 141, and a large file with a secret passed.
      # -a: a file that holds a NUL byte is read as text too, so a key beside one still blocks.
      # `read`, inside secret_filter, drops a line at its first NUL byte, so one is turned into a space first.
      hits=$(grep -anE -e "$pattern" < "$secret_tmp" | tr '\0' ' ' | secret_filter "$pattern" || true)
      if [ -n "$hits" ]; then
        printf '%s\n' "$hits" | cut -d: -f1 | sed -n '1,3p' | sed "s|^|  $file:|"   # the line number only: the line holds the secret
        echo "  BLOCKED: $file matches secret pattern: $pattern"
        VIOLATIONS=$((VIOLATIONS + 1))
      fi
    done
  done <<< "$SECRET_CANDIDATES"
  rm -f "$secret_tmp"
fi

if [ $VIOLATIONS -gt 0 ]; then
  echo ""
  echo "=========================================="
  echo "COMMIT BLOCKED: $VIOLATIONS potential secret leak(s) found."
  echo "Remove the value from the staged file, or replace it with a placeholder."
  echo "=========================================="
  exit 1
fi

echo "  Gate {{N}} passed."
