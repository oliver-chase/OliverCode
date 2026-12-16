#!/usr/bin/env python3
"""Measures where a repo can shrink. It reads git and test files and edits nothing.

Usage:
    cut_measure.py [repo]
    cut_measure.py --map [repo]           # adds `module` rows: file, test lines, code lines, ratio (runs every test)
Prints tab-separated rows:
    test     file, lines, tests, repeated, text_only, doc_reading, longest
    commit   hash, net new tests (for each commit that changes a test file)
    burst    file, most commits in any 14 days (non-test files with ten or more)
repeated: lines of 25+ characters used again after their first use. text_only: tests whose only calls are self.assert* checks
and compare a string literal. doc_reading: tests that name a .md file. longest: lines of the longest test.
module: test lines that cover a module (from overlap.py --map, summed over test files) against its code lines.
Tests: python3 -m unittest test_cut_measure   (from this scripts/ folder)
"""

import ast
import collections, difflib
import re
import subprocess
import sys
from pathlib import Path

from _fleet import git, is_test, read, tracked

WINDOW, BURST, MIN_LINE, SIMILAR = 14 * 86400, 10, 25, 0.7


def measure(source):
    """(lines, tests, repeated, text_only, doc_reading, longest) of one Python test file's text."""
    lines = source.splitlines()
    counts = collections.Counter(s for s in (l.strip() for l in lines) if len(s) >= MIN_LINE)
    repeated = sum(n - 1 for n in counts.values())
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return len(lines), 0, repeated, 0, 0, 0
    tests = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")]
    text_only = doc = longest = 0
    for fn in tests:
        longest = max(longest, fn.end_lineno - fn.lineno + 1)
        calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
        strings = [n.value for n in ast.walk(fn) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        doc += any(".md" in s for s in strings)
        # text-only: every call in the test is a self.assert* check, so a call to a helper or module counts as running code
        text_only += bool(strings) and all(isinstance(c.func, ast.Attribute) and c.func.attr.startswith("assert") for c in calls)
    return len(lines), len(tests), repeated, text_only, doc, longest


def functions(source):
    """(name:line, normalised body lines) for each function in a Python file's source; [] when it does not parse."""
    try: tree = ast.parse(source)
    except SyntaxError: return []
    return [(f"{n.name}:{n.lineno}", [re.sub(r"\d+", "N", re.sub(r"\"[^\"]*\"|'[^']*'", "S", l.strip())) for l in source.splitlines()[n.lineno:n.end_lineno] if l.strip()]) for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def alike(x, y):
    """(percent alike, lines that differ, lines a merge saves) of two normalised bodies when they are 70% or more alike, else None."""
    if not x or not y or 2 * min(len(x), len(y)) < SIMILAR * (len(x) + len(y)): return None  # a length gap alone rules a pair out
    shared = sum(k.size for k in difflib.SequenceMatcher(None, x, y, autojunk=False).get_matching_blocks())
    if 2 * shared >= SIMILAR * (len(x) + len(y)): return round(200 * shared / (len(x) + len(y))), len(x) + len(y) - 2 * shared, shared


def commit_rows(repo):
    """(hash, net new test defs) for each commit that touches a test file, oldest first."""
    out = git(repo, "log", "--reverse", "-U0", "--format=%x00%h", "-p")
    net, file, rows = collections.OrderedDict(), "", None
    for line in out.splitlines():
        if line.startswith("\0"):
            rows = net.setdefault(line[1:], [False, 0])
        elif line.startswith("diff --git "):  # the b/ path, which a deleted file's +++ line (/dev/null) does not give
            file = line.rsplit(" b/", 1)[-1]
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


def module_rows(repo, files):
    """(file, test lines, code lines) per module the given test files cover, test lines summed over the files."""
    total = collections.defaultdict(lambda: [0, 0])
    for rel in files:
        # one process per file, so a test file's imports and patches never reach the next
        run = subprocess.run([sys.executable, str(Path(__file__).with_name("overlap.py")), "--map", str(repo / rel)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out = run.stdout
        if run.returncode:
            err = run.stderr.strip().splitlines()
            print("module", rel, "no result", err[-1] if err else f"exit {run.returncode}", sep="\t")
        for row in (l.split("\t") for l in out.splitlines() if l.startswith("module\t")):
            total[row[1]][0] += int(row[2])
            total[row[1]][1] = int(row[3])
    return sorted(((Path(f).relative_to(repo.resolve()), *n) for f, n in total.items()), key=lambda r: -r[1] / r[2])


def main(argv):
    argv = list(argv)
    flags = [a for a in argv if a in ("--map",)]
    argv = [a for a in argv if a not in flags]
    repo = Path(argv[1] if len(argv) > 1 else ".")
    tests = sorted(f for f in tracked(repo) if is_test(f) and f.endswith(".py"))
    for rel in tests:
        print("test", rel, *measure(read(repo, rel)), sep="\t")
    if "--map" in flags:
        for f, test_lines, code_lines in module_rows(repo, tests):
            print("module", f, test_lines, code_lines, f"{test_lines / code_lines:.2f}", sep="\t")
    for row in commit_rows(repo):
        print("commit", *row, sep="\t")
    for row in burst_rows(repo):
        print("burst", *row, sep="\t")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
