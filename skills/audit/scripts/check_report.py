#!/usr/bin/env python3
"""Check an audit report against the report rules in SKILL.md. Exit 1 and list every gap.

Usage: <report> | check_report.py - [--repo DIR] [--route plan|docs|changes]
The report arrives on stdin. A plan, docs or changes audit is small, so with --route a findings list is enough. With --repo, a whole-repo report also fails while the audit ledger lists any file as pending. A file path fails the check, since the report is one message in the thread and never a file.
"""
import re
import subprocess
import sys
from pathlib import Path

import audit_ledger

HEADINGS = ["what it is", "goal", "size today", "findings", "cuts and simplifications",
            "outcomes", "added to the board", "read and unknown", "coverage", "engine parts to cut or merge"]
LENSES = {
    "autonomy and user flow": r"autonomy|user flow",
    "self-containment": r"self-contain",
    "accuracy": r"accura",
    "one home per concept": r"one home",
    "over-engineering and unused parts": r"over-engineer|unused",
    "cost in use": r"cost in use|cost to",
    "voice": r"voice",
    "design": r"design",
    "documentation coverage": r"documentation|doc coverage",
    "functionality gaps": r"gap",
    "portability and sharing": r"portab|sharing|shareable",
    "test necessity": r"test necessity",
    "leftovers": r"leftover|old version",
    "script candidates": r"script candidate",
}
ISSUE = re.compile(r"#\d+")
SEPARATOR = re.compile(r"^\|?[\s:|-]+\|[\s:|-]*$")
# A lens a script measures is clean only with the run behind it: the command and its row count. Any other lens is clean
# only with the fresh reader's batch id, so a clean lens always names what looked at it.
SCRIPT_LENSES = ("over-engineering and unused parts", "test necessity")
RUN = re.compile(r"\b(?:sweep|cut_measure)\.py\b.*?\b\d+ rows?\b")
BATCH = re.compile(r"\bbatch \d+\b")


def sections(text):
    parts, name = {}, None
    order = []
    for line in text.splitlines():
        m = re.match(r"^#{1,2}\s+(?:\d+\.\s*)?(.+?)\.?\s*$", line)
        if m:
            name = m.group(1).strip().lower()
            order.append(name)
            parts[name] = []
        elif name is not None:
            parts[name].append(line)
    return order, parts


def status(line):
    """A table row's second cell when it starts with Checked, else nothing; any other line whole."""
    cells = line.strip("| ").split("|")
    if not line.lstrip().startswith("|"):
        return line
    return cells[1] if len(cells) > 1 and cells[1].strip().startswith("Checked") else ""


def lead(line):
    """The first cell of a table row, or the first 80 characters of any other line."""
    return line.strip("| ").split("|")[0] if line.lstrip().startswith("|") else line[:80]


def rows_without_issue(lines):
    bad = []
    for i, line in enumerate(lines):
        s = line.strip()
        is_row = s.startswith("|") or re.match(r"^[-*] ", s)
        if not is_row or SEPARATOR.match(s):
            continue
        if i + 1 < len(lines) and SEPARATOR.match(lines[i + 1].strip()):
            continue  # a table header
        if ISSUE.search(s) or re.search("nothing found|unproven|dropped:", s, re.I):
            continue
        bad.append(s)
    return bad


def why_problems(lines):
    """Stories in the first table of the board section that have no Why cell, or an empty one."""
    rows = [l.strip() for l in lines if l.strip().startswith("|")]
    if len(rows) < 2 or not SEPARATOR.match(rows[1]):
        return []
    cells = lambda r: [c.strip() for c in r.strip("|").split("|")]
    head = [c.lower() for c in cells(rows[0])]
    col = head.index("why") if "why" in head else None
    out = []
    for row in rows[2:]:
        c = cells(row)
        story = next((x for x in c if ISSUE.search(x)), c[0])
        if col is None:
            out.append(f"board table has no Why column, so story {story[:40]} has no Why. Fix: add a Why column with the finding in one sentence")
        elif col >= len(c) or not c[col]:
            out.append(f"story {story[:40]} has an empty Why. Fix: write the finding in one sentence")
    return out


def check_lenses(section):
    """Check that every lens is mentioned in findings and has proper documentation."""
    problems = []
    body = "\n".join(lead(l) for l in section if l.lstrip().startswith("|") or "Checked" in l[:80])
    for lens, rx in LENSES.items():
        if not re.search(rx, body, re.I):
            problems.append(f"findings never mention the lens: {lens}. Fix: add a row, or \"Checked, nothing found\" with what was checked")
        clean = [l for l in section if "nothing found" in status(l).lower() and re.search(rx, lead(l), re.I)]
        if lens in SCRIPT_LENSES:
            if clean and not all(RUN.search(l) for l in clean):
                problems.append(f"clean lens has no script run: {lens}. Fix: name the sweep.py or cut_measure.py command and its row count for that lens")
        elif clean and not all(BATCH.search(l) for l in clean):
            problems.append(f"clean lens has no reader batch: {lens}. Fix: name the fresh reader's batch id, such as batch 1, for that lens")
        opener = next((i for i, l in enumerate(section) if l.strip() and not l.lstrip().startswith(("|", "#")) and re.search(rx, l[:80], re.I)), None)
        row = next((i for i, l in enumerate(section) if l.lstrip().startswith("|") and re.search(rx, l.strip("| ").split("|")[0], re.I)), None)
        if opener is None or (row is not None and row < opener):
            problems.append(f"lens has no opening sentence: {lens}. Fix: write one or two plain sentences before its table on what its findings mean for the owner and what to do next")
    return problems


TRIM_SHARE = 10  # percent, the waste size of a P1 in SKILL.md: a ceiling below it is a trim, not a rewrite
# shortcut: a flagged test area is a file of 300+ lines where a fifth of the lines repeat; tune once audits show the cut
AREA_LINES, AREA_REPEAT = 300, 5


def oversized_tests(repo):
    """Test files the size measure flags: cut_measure.py's lines and repeated-line count."""
    out = subprocess.run([sys.executable, str(Path(__file__).with_name("cut_measure.py")), str(repo)],
                         capture_output=True, text=True).stdout
    rows = (l.split("\t") for l in out.splitlines() if l.startswith("test\t"))
    return [r[1] for r in rows if int(r[2]) >= AREA_LINES and int(r[4]) * AREA_REPEAT >= int(r[2])]


def cut_problems(cuts, repo=None):
    """The Cuts section holds a story or a reason for a trim-only ceiling and for each oversized test area."""
    problems = []
    pct = re.findall(r"(\d+(?:\.\d+)?)\s*%", cuts)
    if not pct:
        problems.append("cuts state no ceiling in percent. Fix: end the section with the measured ceiling in lines and percent")
    elif float(pct[-1]) < TRIM_SHARE and not any(
            re.search("larger change", l, re.I) and (ISSUE.search(l) or re.search("none filed", l, re.I))
            for l in cuts.splitlines()):
        problems.append(f"cuts come to {pct[-1]}% of the repo and name no larger change. "
                        "Fix: add a line \"Larger change:\" with its #number, or \"none filed\" and why")
    for path in oversized_tests(repo) if repo else []:
        if not any(named(path, l) and (ISSUE.search(l) or re.search("tests stay", l, re.I)) for l in cuts.splitlines()):
            problems.append(f"test area {path} is flagged by the size measure and no row names it. "
                            "Fix: name its rewrite story #number, or \"tests stay\" and why")
    return problems


def check(text, repo=None):
    problems = []
    order, parts = sections(text)
    found = [next((o for o in order if o.startswith(h)), None) for h in HEADINGS]
    for h, f in zip(HEADINGS, found):
        if f is None:
            problems.append(f"missing section: {h}. Fix: add a heading named \"{h}\"")
    present = [order.index(f) for f in found if f is not None]
    if present != sorted(present):
        problems.append("sections are out of order. Fix: use the order in SKILL.md, "
                        "with Engine parts to cut or merge last")
    if found[-1] is not None and order[-1] != found[-1]:
        problems.append(f"{HEADINGS[-1]} is not the last section")
    section = parts.get(found[3] or "", [])
    problems.extend(check_lenses(section))
    for key in (found[3], found[4], found[8], found[9]):
        for row in rows_without_issue(parts.get(key or "", [])):
            problems.append(f"row with no issue number: {row[:90]}. "
                            "Fix: cite its #number, or write \"Dropped:\" and why no story holds it")
    problems.extend(why_problems(parts.get(found[6] or "", [])))
    cov = parts.get(found[8] or "", [])
    if found[8] and not any(ISSUE.search(l) or re.search("dropped:|unproven", l, re.I) for l in cov):
        problems.append("coverage lists nothing. Fix: list each finding's issue or its Dropped: reason")
    problems.extend(cut_problems("\n".join(parts.get(found[4] or "", [])), repo))
    last = "\n".join(parts.get(found[7] or "", []))
    unknown_rx = r"\bunknown\b|\bnot (checked|run|verified|done|tested)\b|\bnothing unverified\b"
    if found[7] and not re.search(unknown_rx, last, re.I):
        problems.append("read and unknown says nothing about what was not checked. "
                        "Fix: state it, or \"nothing unverified\" with what was run")
    return problems


def named(path, text):
    """True when text names path as a whole file path, so "ab.py" does not name "b.py" and "src/b.py" does not name "b.py"."""
    return re.search(r"(?<![\w/-])" + re.escape(path) + r"(?![\w/-]|\.\w)", text) is not None


def unread(repo, text=""):
    """The coverage gate: a whole-repo report goes out only once the ledger lists nothing as pending, or, for an audit
    that stopped, once it lists every unread file as deferred and claims no full coverage."""
    rows = audit_ledger.pending(repo)
    if not rows:
        return []
    if re.search(r"\bdeferred\b", text, re.I) and all(named(p, text) for p in rows) \
            and not re.search(r"full coverage|every file (was |were )?read|all files (were )?read", text, re.I):
        return []
    lines = sum(audit_ledger.line_count(repo, p) for p in rows)
    uncovered = [p for p in rows if not named(p, text)] or rows
    return [f"{len(rows)} files ({lines} lines) in {repo} are still unread, not covered: {', '.join(uncovered)}. Fix: run the next reader wave from `audit_ledger.py --batches 3000`, mark each batch, and report when --pending lists nothing. A stopped audit instead lists each unread file as deferred and claims no full coverage"]


SMALL_ROUTES = ("plan", "docs", "changes")


def main(argv):
    repo, route = None, None
    if "--route" in argv:
        i = argv.index("--route")
        route, argv = argv[i + 1] if i + 1 < len(argv) else "", argv[:i] + argv[i + 2:]
        if route not in SMALL_ROUTES:
            print(f"REPORT: unknown route {route!r}. Fix: use plan, docs or changes, or leave --route off for the full report")
            return 2
    if "--repo" in argv:
        i = argv.index("--repo")
        if i + 1 >= len(argv):
            print(__doc__.strip())
            return 2
        repo, argv = argv[i + 1], argv[:i] + argv[i + 2:]
    if len(argv) != 2:
        print(__doc__.strip())
        return 2
    if argv[1] != "-":
        print("REPORT: the report was delivered as a file. Fix: pipe it on stdin with `check_report.py -` and print it as one message in the thread")
        return 1
    text = sys.stdin.read()
    if route:  # a small route's report is a findings list: at least one line
        problems = [] if text.strip() else ["the report is empty. Fix: list each finding with its file:line and fix, or write \"Checked, nothing found\" with what was checked"]
    else:
        problems = check(text, repo) + (unread(repo, text) if repo else [])
    for p in problems:
        print("REPORT: " + p)
    if not problems:
        print("report: complete.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
