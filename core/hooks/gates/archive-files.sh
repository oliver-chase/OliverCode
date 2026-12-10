# ARCHIVE-FILES-1. Backup and temporary archive files (.bak, .tmp, .swp, .swo, ~)
# should not be committed. These are typically editor artifacts or manual backups.
# The same gate holds added code to the lean baseline (CODE-STYLE-1).
echo "[pre-commit] Gate {{N}}/{{TOTAL}}: Archive files..."

ARCHIVE_VIOLATIONS=""
if [ -n "$STAGED_FILES" ]; then
  while IFS= read -r file; do
    [ -n "$file" ] || continue
    case "$file" in
      *.bak|*.tmp|*.swp|*.swo|*~) ARCHIVE_VIOLATIONS="${ARCHIVE_VIOLATIONS}${file}"$'\n' ;;
    esac
  done <<< "$STAGED_FILES"
fi

if [ -n "$ARCHIVE_VIOLATIONS" ]; then
  printf '%s' "$ARCHIVE_VIOLATIONS" | sed 's/^/  /'
  echo "  BLOCKED: $(printf '%s' "$ARCHIVE_VIOLATIONS" | tr '\n' ' ')archive or temporary file(s) cannot be committed."
  exit 1
fi


# CODE-STYLE-1. An added line holds the lean baseline in docs/LIMITS.json.
# Only added lines and touched functions are read, so code already in a file passes.
if [ "${OLIVERCODE_SCAN_TREE:-}" != 1 ] && [ -z "${OLIVERCODE_SCAN_BASE:-}" ]; then
  STYLE_CHECKS="$REPO_ROOT/scripts/lib/repo_checks.py"
  if [ ! -f "$REPO_ROOT/scripts/olivercode" ]; then
    STYLE_LINK="$(readlink "$HOME/.claude/CLAUDE.md" 2>/dev/null || true)"
    # An empty link means no installed framework, not the current directory: dirname "" is
    # "." and would send $STYLE_CHECKS to a path relative to wherever the hook runs from.
    STYLE_CHECKS="${STYLE_LINK:+$(dirname "$STYLE_LINK")/scripts/lib/repo_checks.py}"
  fi
  if command -v python3 >/dev/null 2>&1 && [ -f "$STYLE_CHECKS" ]; then
    GATE_NAME="Code style"
    python3 "$STYLE_CHECKS" style "$REPO_ROOT" || {
      echo "  BLOCKED: added code breaks the lean baseline. Fix each row, then stage it."
      exit 1
    }
  else
    echo "  Code style was not checked: it needs python3 and the installed framework."
  fi
fi

echo "  Gate {{N}} passed."
