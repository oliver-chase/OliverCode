#!/usr/bin/env python3
"""Reads this branch's unpushed work for bloat to clean before a commit. It refuses nothing.

Usage: change_check.py [repo]
Prints tab-separated rows: change (net lines), repeated, comment, duplicate and still called.
"""

import collections
import itertools
import re
import sys
from pathlib import Path

from _fleet import git, is_test, read, tracked

MIN_LINE = 25
CODE = (".py", ".js", ".mjs", ".ts", ".tsx", ".sh", ".swift", ".rs", ".go", ".java", ".kt", ".rb", ".cs", ".php")
DEF = re.compile(r"^(?:export\s+)?(?:async\s+)?(?:def|function)\s+(_?[A-Za-z]\w+)", re.M)  # an underscore name counts, a dunder does not


def change_rows(repo):
    """Rows on what this branch's unpushed work adds: net lines in code and tests, added lines
    already written elsewhere, and added comment blocks of more than two lines."""
    edge = git(repo, "rev-list", "--boundary", "HEAD", "--not", "--remotes").split()
    base = next((h[1:] for h in edge if h.startswith("-")), "HEAD")
    added, net, name = collections.defaultdict(list), {"code": 0, "tests": 0}, ""
    new = git(repo, "ls-files", "--others", "--exclude-standard").splitlines()
    diff = git(repo, "diff", "-U0", "--no-renames", base).splitlines()
    for line in diff:
        if line.startswith("diff --git "):
            name = line.rsplit(" b/", 1)[-1]
        elif line[:1] in "+-" and not line.startswith(("+++", "---")) and name.endswith(CODE):
            net["tests" if is_test(name) else "code"] += 1 if line[0] == "+" else -1
            added[name].append(line[1:].strip() if line[0] == "+" else "")
        elif line.startswith("@@") and name.endswith(CODE):
            added[name].append("")
    for rel in (f for f in new if f.endswith(CODE)):
        added[rel] = [l.strip() for l in read(repo, rel).splitlines()]
        net["tests" if is_test(rel) else "code"] += len(added[rel])
    every = [f for f in [*tracked(repo), *new] if f.endswith(CODE)]
    seen = collections.Counter(l.strip() for f in every for l in read(repo, f).splitlines())
    rows = [("change", kind, f"{n:+d}") for kind, n in net.items()]
    for rel, lines in added.items():
        rows += [("repeated", rel, l) for l in lines if len(l) >= MIN_LINE and seen[l] > 1][:10]
        for note, block in itertools.groupby(lines, lambda l: l.startswith(("#", "//"))):
            if note and (size := len(list(block))) > 2:
                rows.append(("comment", rel, f"{size} lines"))
    return rows + def_rows(repo, diff, new, every)


def def_rows(repo, diff, new, every):
    """A function the change adds whose name another file already defines, and one it removes
    that is still called."""
    text = {f: read(repo, f) for f in every}
    homes = collections.defaultdict(set)
    for f, source in text.items():
        for name in DEF.findall(source):
            homes[name].add(f)
    made = set(DEF.findall("\n".join(l[1:] for l in diff if l.startswith("+"))))
    made |= {name for f in new for name in DEF.findall(text.get(f, ""))}
    gone = set(DEF.findall("\n".join(l[1:] for l in diff if l.startswith("-")))) - set(homes)
    rows = [("duplicate", name, *sorted(homes[name])) for name in sorted(made - {"main"})
            if len([f for f in homes[name] if not is_test(f)]) > 1]
    for name in sorted(gone):
        call = re.compile(rf"\b{name}\(")
        if callers := sorted(f for f, source in text.items() if call.search(source)):
            rows.append(("still called", name, *callers))
    return rows


if __name__ == "__main__":
    for row in change_rows(Path(sys.argv[1] if len(sys.argv) > 1 else ".")):
        print(*row, sep="\t")
