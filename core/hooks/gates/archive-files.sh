# ARCHIVE-FILES-1. Backup and temporary archive files (.bak, .tmp, .swp, .swo, ~)
# should not be committed. These are typically editor artifacts or manual backups.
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


echo "  Gate {{N}} passed."
