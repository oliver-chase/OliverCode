"""The size ceiling (#879, #882): `olivercode limits check` prints the tracked line count against the ceiling in docs/LIMITS.json. It exits 0 whatever the count, and 1 on bad usage or outside a git repository.

The ceiling is one number, the measured size the owner last accepted, and it warns and never blocks. Raising it is a hand edit of that number.
Test files, the ceiling file and the generated changelog are free.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from lib import gitfiles

LIMITS_FILE = "docs/LIMITS.json"
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__)/|(^|/)test_[^/]*$|[._](test|spec)\.\w+$")  # the landing check reads it too
USAGE = "Usage: olivercode limits check [--root DIR]"


def tracked_lines(root: Path) -> dict[str, int]:
    """Path to line count of every text file at HEAD, test files included. The limits file and the generated changelog are left out: they are not the weight."""
    counts: dict[str, int] = {}
    for row in gitfiles.out(root, "grep", "-I", "-c", "", "HEAD", timeout=120).splitlines():
        path, _, n = row[len("HEAD:"):].rpartition(":")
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
    counts, cap = tracked_lines(root), ceiling(root)
    tests = sum(n for path, n in counts.items() if TEST_FILE.search(path))
    total, test_line = sum(counts.values()) - tests, f"Test files hold {tests} lines, which are not in that count."
    if cap is None:
        return [f"The repo holds {total} tracked lines and {LIMITS_FILE} has no readable ceiling.", test_line]
    line = f"The repo holds {total} tracked lines against a ceiling of {cap}."
    if total > cap:
        line += f" It is {total - cap} over. This is a warning and blocks nothing: raise the number in {LIMITS_FILE} once the growth is accepted."
    return [line, test_line]


def command_limits(argv: list[str]) -> int:
    if argv[:1] != ["check"] or len(argv) not in (1, 3) or (len(argv) == 3 and argv[1] != "--root"):
        print(USAGE)
        return 1
    top = subprocess.run(["git", "-C", argv[2] if len(argv) == 3 else ".", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if top.returncode != 0:
        print("limits runs inside a git repository.")
        return 1
    print("\n".join(check(Path(top.stdout.strip()))))
    return 0
