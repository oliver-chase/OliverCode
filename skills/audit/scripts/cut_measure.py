#!/usr/bin/env python3
"""Measures where a repo can shrink. It reads git and test files and edits nothing.

Usage: cut_measure.py [repo]
Prints tab-separated rows:
    test     file, lines, tests, repeated, text_only, doc_reading, longest
    commit   hash, net new tests (for each commit that changes a test file)
    burst    file, most commits in any 14 days (non-test files with ten or more)
repeated: lines of 25+ characters used again after their first use. text_only: tests that call nothing imported
and compare a string literal. doc_reading: tests that name a .md file. longest: lines of the longest test.
Tests: python3 -m unittest test_sweep   (from this scripts/ folder)
"""

import ast
import collections
import re
import sys
from pathlib import Path

from _fleet import git, is_test, read, tracked

WINDOW, BURST, MIN_LINE = 14 * 86400, 10, 25


def measure(source):
    """(lines, tests, repeated, text_only, doc_reading, longest) of one Python test file's text."""
    lines = source.splitlines()
    counts = collections.Counter(s for s in (l.strip() for l in lines) if len(s) >= MIN_LINE)
    repeated = sum(n - 1 for n in counts.values())
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return len(lines), 0, repeated, 0, 0, 0
    imported = {(a.asname or a.name).split(".")[0] for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    tests = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")]
    text_only = doc = longest = 0
    for fn in tests:
        longest = max(longest, fn.end_lineno - fn.lineno + 1)
        names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
        strings = [n.value for n in ast.walk(fn) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        doc += any(".md" in s for s in strings)
        # shortcut: any imported name counts as a call into a module, so a test using only unittest or pathlib reads as text-only; upgrade when that over-flags
        text_only += not names & imported and bool(strings)
    return len(lines), len(tests), repeated, text_only, doc, longest


def commit_rows(repo):
    """(hash, net new test defs) for each commit that touches a test file, oldest first."""
    out = git(repo, "log", "--reverse", "-U0", "--format=%x00%h", "-p")
    net, file, rows = collections.OrderedDict(), "", None
    for line in out.splitlines():
        if line.startswith("\0"):
            rows = net.setdefault(line[1:], [False, 0])
        elif line.startswith("+++ "):
            file = line[6:]
        elif rows is not None and is_test(file) and re.match(r"[+-]\s*(async\s+)?def test", line):
            rows[0] = True
            rows[1] += 1 if line[0] == "+" else -1
    return [(h, n) for h, (hit, n) in net.items() if hit]


def burst_rows(repo):
    """(file, most commits in any 14 days) for each non-test file with ten or more."""
    times = collections.defaultdict(list)
    stamp = 0
    for line in git(repo, "log", "--name-only", "--format=@%ct").splitlines():
        if line.startswith("@"):
            stamp = int(line[1:])
        elif line and not is_test(line):
            times[line].append(stamp)
    rows = []
    for file, ts in times.items():
        ts.sort()
        best = max(sum(1 for t in ts if start <= t < start + WINDOW) for start in ts)
        if best >= BURST:
            rows.append((file, best))
    return sorted(rows, key=lambda r: -r[1])


def main(argv):
    repo = Path(argv[1] if len(argv) > 1 else ".")
    for rel in sorted(f for f in tracked(repo) if is_test(f) and f.endswith(".py")):
        print("test", rel, *measure(read(repo, rel)), sep="\t")
    for row in commit_rows(repo):
        print("commit", *row, sep="\t")
    for row in burst_rows(repo):
        print("burst", *row, sep="\t")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
