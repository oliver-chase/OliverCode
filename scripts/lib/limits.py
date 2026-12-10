"""The size ceiling (#879, #882): `olivercode limits check` prints the tracked line count against the ceiling in docs/LIMITS.json. It exits 0 whatever the count, and 1 on bad usage or outside a git repository.

The ceiling is one number, the measured size the owner last accepted, and it warns and never
blocks on its own. A landed story moves it: up by the net lines its `Adds:` line allowed, down to
the measured size on a cut, never below that size. A hand edit still works.
Test files, the ceiling file and the generated changelog are free.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from lib import failure_log, gitfiles

LIMITS_FILE = "docs/LIMITS.json"
TEST_FILE = re.compile(r"(^|/)(tests?|__tests__)/|(^|/)test_[^/]*$|[._](test|spec)\.\w+$")  # the landing check reads it too
USAGE = "Usage: olivercode limits check [--root DIR]"
ADDS = re.compile(r"^\W*Adds:\s*about\s+([\d,]+)\s+lines?\b", re.I | re.M)
LONG_FUNCTION = re.compile(
    r"^\W*Long function:\s*([\w.]+)\s*,\s*about\s+([\d,]+)\s+lines?\s*,\s*because\s+(\S.*)",
    re.I | re.M)


def line_totals(root: Path) -> tuple[int, int]:
    """The text lines at HEAD outside test files, then the test lines: the count limits check prints and promote's size gate measures (#2472).
    The limits file and the generated changelog are left out: they are not the weight."""
    counts: dict[str, int] = {}
    for row in gitfiles.out(root, "grep", "-I", "-c", "", "HEAD", timeout=120).splitlines():
        path, _, n = row[len("HEAD:"):].rpartition(":")
        if n.isdigit() and path not in (LIMITS_FILE, "CHANGELOG.md"):
            counts[path] = int(n)
    tests = sum(n for path, n in counts.items() if TEST_FILE.search(path))
    return sum(counts.values()) - tests, tests


def read_limits(root: Path) -> dict:
    """The JSON object in docs/LIMITS.json, or {} when the file is missing, unreadable or not an object."""
    return failure_log.read_json(root / LIMITS_FILE)


def net_lines(root: Path, since: str) -> int:
    """The lines HEAD adds since `since`, less those it removes, outside test files and the files
    line_totals leaves out."""
    diff = gitfiles.out(root, "diff", "--no-renames", "--numstat", since, "HEAD", timeout=60)
    rows = (line.split("\t") for line in diff.splitlines())
    return sum(int(a) - int(d) for a, d, p in rows
               if a.isdigit() and d.isdigit() and p not in (LIMITS_FILE, "CHANGELOG.md")
               and not TEST_FILE.search(p))


def size_refusal(root: Path, since: str, body: str) -> str:
    """The refusal of a story whose net lines pass its `Adds: about N lines` line, or grow at all
    without one, in a repo with a ceiling. Else ""."""
    if not isinstance(read_limits(root).get("limit"), int):
        return ""
    net, declared = net_lines(root, since), ADDS.search(body or "")
    budget = int(declared[1].replace(",", "")) if declared else 0
    if net <= budget:
        return ""
    over = (f"{net - budget} over its `Adds: about {budget} lines`" if declared
            else "its story has no `Adds: about N lines` line")
    return (f"Refused: this commit adds {net} net line(s) outside tests and {over}, "
            "so nothing landed.")


def follow_ceiling(root: Path, since: str, body: str) -> None:
    """Amend HEAD so the ceiling follows it: up by the net lines it adds, else to the measured
    size, and never below that size. The story's `Long function:` lines are recorded beside it for
    the style gate and the audit. A HEAD with no commit beyond `since` is left alone, since an
    amend would rewrite the base's own commit."""
    data = read_limits(root)
    cap = data.get("limit")
    if not isinstance(cap, int) or not gitfiles.out(root, "rev-list", f"{since}..HEAD").strip():
        return
    net, total = net_lines(root, since), line_totals(root)[0]
    goal = max(total, cap + net) if net > 0 else total
    long = {name: {"lines": int(n.replace(",", "")), "because": why.strip()}
            for name, n, why in LONG_FUNCTION.findall(body or "")}
    if goal == cap and not long:
        return
    data["limit"] = goal
    if long:
        data["longFunctions"] = {**data.get("longFunctions", {}), **long}
    (root / LIMITS_FILE).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    if gitfiles.out(root, "status", "--porcelain", "--", LIMITS_FILE).strip():
        gitfiles.out(root, "commit", "-q", "--amend", "--no-edit", "--", LIMITS_FILE, check=True)


def check(root: Path) -> list[str]:
    """The lines to print: the count against the ceiling, with a warning when it is over, then the test line total. Nothing here fails a commit or a land."""
    (total, tests), cap = line_totals(root), read_limits(root).get("limit")
    cap = cap if isinstance(cap, int) else None  # the ceiling: None when the file is missing or has no number
    test_line = f"Test files hold {tests} lines, which are not in that count."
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
