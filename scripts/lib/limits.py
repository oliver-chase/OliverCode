"""The size ceiling (#879, #882): `olivercode limits check` prints the tracked line count against the ceiling in docs/LIMITS.json and exits 0 always.

The ceiling is one number, the measured size the owner last accepted, and it warns and never blocks. Raising it is a hand edit of that number.
Test files, the ceiling file and the generated changelog are free.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from lib import gitfiles

LIMITS_FILE = "docs/LIMITS.json"
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__)/|(^|/)test_[^/]*$|[._](test|spec)\.\w+$")  # the landing check reads it too


def tracked_lines(root: Path, ref: str) -> dict[str, int]:
    """Path to line count of every text file at ref, test files included. The limits file and the generated changelog are left out: they are not the weight."""
    counts: dict[str, int] = {}
    for row in gitfiles.out(root, "grep", "-I", "-c", "", ref, timeout=120).splitlines():
        path, _, n = row[len(ref) + 1:].rpartition(":")
        if n.isdigit() and path not in (LIMITS_FILE, "CHANGELOG.md"):
            counts[path] = int(n)
    return counts


def read_limits(root: Path) -> dict:
    """The JSON object in docs/LIMITS.json, or {} when the file is missing, unreadable or not an object."""
    try:
        data = json.loads((root / LIMITS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def ceiling(root: Path) -> int | None:
    """The number in docs/LIMITS.json, or None when the file is missing or unreadable."""
    cap = read_limits(root).get("limit")
    return cap if isinstance(cap, int) else None


def check(root: Path) -> list[str]:
    """The lines to print: the count against the ceiling, with a warning when it is over, then the test line total. Nothing here fails a commit or a land."""
    counts, cap = tracked_lines(root, "HEAD"), ceiling(root)
    tests = sum(n for path, n in counts.items() if TEST_FILE.search(path))
    total, test_line = sum(counts.values()) - tests, f"Test files hold {tests} lines, which are not in that count."
    if cap is None:
        return [f"The repo holds {total} tracked lines and {LIMITS_FILE} has no readable ceiling.", test_line]
    line = f"The repo holds {total} tracked lines against a ceiling of {cap}."
    if total > cap:
        line += f" It is {total - cap} over. This is a warning and blocks nothing: raise the number in {LIMITS_FILE} once the growth is accepted."
    return [line, test_line]
