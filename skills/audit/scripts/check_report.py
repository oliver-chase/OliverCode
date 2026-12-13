#!/usr/bin/env python3
"""Check an audit report against the report rules in SKILL.md. Exit 1 and list every gap.

Usage: <report> | check_report.py - [--repo DIR] [--route plan|docs|changes|security] [--session S]
The report arrives on stdin. A plan, docs or changes audit is small, so with --route a findings list is enough.
A security audit reports the standard headings, so --route security runs the full check but does not require
the map and history or target design sections, which only the whole-target route's own report needs. With
--repo, a whole-repo report also fails while the audit ledger lists any file as pending. A file path fails the
check, since the report is one message in the thread and never a file. With --session, a complete report also
closes S's open audit, so audit.py's driver and the Stop hook see it is done.
"""
import re
import subprocess
import sys
from pathlib import Path

import audit
import audit_ledger

HEADINGS = ["what it is", "map and history", "goal", "size today", "findings", "target design",
            "cuts and simplifications", "outcomes", "added to the board", "read and unknown",
            "coverage", "engine parts to cut or merge"]
# A target design module row's label: exactly one of these, "merge into" taking a name after it.
LABEL = re.compile(r"\b(keep|delete|merge into)\b", re.I)
REMOVED_OPEN = re.compile(r"^\s*(?:\*\*removed\*\*|removed:)", re.I)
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


def _design_rows(section):
    """(header_index, [(row_index, cells)]) for the target design's module table, the header row dropped."""
    idx = [i for i, l in enumerate(section) if l.lstrip().startswith("|") and not SEPARATOR.match(l.strip())]
    if not idx:
        return None, []
    rows = [(i, [c.strip() for c in section[i].strip("| ").split("|")]) for i in idx[1:]]
    return idx[0], rows


def design_problems(section):
    """The target design section: every module row carries exactly one label (keep, merge into NAME, or delete),
    and a Removed block opens the section (before the module table) naming each delete or merge: what it is, the
    evidence it is unused or duplicated, who or what loses it, and what replaces it."""
    header, rows = _design_rows(section)
    removed_at = next((i for i, l in enumerate(section) if REMOVED_OPEN.match(l)), None)
    removed_text = "\n".join(section[removed_at:header] if removed_at is not None and header is not None
                             else section[removed_at:] if removed_at is not None else [])
    problems, gone = [], []
    for i, cells in rows:
        name = cells[0] if cells else section[i][:60]
        labels = LABEL.findall(" ".join(cells))
        if len(labels) != 1:
            problems.append(f"module with no single label: {name[:60]}. Fix: mark it keep, "
                            "\"merge into NAME\" or delete, exactly one")
        elif labels[0].lower() != "keep":
            gone.append(name)
    if gone and removed_at is None:
        problems.append("the target design has a delete or merge but opens with no Removed block. Fix: start the "
                        "design with a \"Removed\" block naming each one, its evidence, who loses it and what replaces it")
    elif gone:
        if header is not None and removed_at > header:
            problems.append("the Removed block does not open the design. Fix: move it before the module table")
        for name in gone:
            if not re.search(re.escape(name), removed_text, re.I):
                problems.append(f"delete or merge with no Removed entry: {name[:60]}. Fix: name it in the Removed "
                                "block with its evidence, who loses it and what replaces it")
    return problems


def merge_candidates(section):
    """The module names the target design marks "merge into", for the cuts table cross-check."""
    _, rows = _design_rows(section)
    return [cells[0] if cells else "" for i, cells in rows
            if any(re.match(r"merge into\b", c, re.I) for c in cells)]


TRIM_SHARE = 10  # percent, the waste size of a P1 in SKILL.md: a ceiling below it is a trim, not a rewrite
# shortcut: a flagged test area is a file of 300+ lines where a fifth of the lines repeat; tune once audits show the cut
AREA_LINES, AREA_REPEAT = 300, 5


class MeasureFailed(Exception):
    pass


def oversized_tests(repo):
    """Test files the size measure flags: cut_measure.py's lines and repeated-line count."""
    done = subprocess.run([sys.executable, str(Path(__file__).with_name("cut_measure.py")), str(repo)],
                          capture_output=True, text=True)
    if done.returncode:
        raise MeasureFailed(f"cut_measure.py failed on {repo} ({done.returncode}): {done.stderr.strip()[-200:]}")
    rows = (l.split("\t") for l in done.stdout.splitlines() if l.startswith("test\t"))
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
    try:
        areas = oversized_tests(repo) if repo else []
    except MeasureFailed as err:
        return problems + [f"{err}. Fix: run cut_measure.py on the repo and repair the error"]
    for path in areas:
        if not any(named(path, l) and (ISSUE.search(l) or re.search("tests stay", l, re.I)) for l in cuts.splitlines()):
            problems.append(f"test area {path} is flagged by the size measure and no row names it. "
                            "Fix: name its rewrite story #number, or \"tests stay\" and why")
    return problems


def check(text, repo=None, optional=()):
    """`optional` names headings a route does not require (the security route's map and history, target design:
    it uses the standard headings but skips the two the whole-target route alone needs)."""
    problems = []
    order, parts = sections(text)
    found = [next((o for o in order if o.startswith(h)), None) for h in HEADINGS]
    by_heading = dict(zip(HEADINGS, found))

    def sec(name):
        return parts.get(by_heading.get(name) or "", [])

    for h, f in zip(HEADINGS, found):
        if f is None and h not in optional:
            problems.append(f"missing section: {h}. Fix: add a heading named \"{h}\"")
    present = [order.index(f) for f in found if f is not None]
    if present != sorted(present):
        problems.append("sections are out of order. Fix: use the order in SKILL.md, "
                        "with Engine parts to cut or merge last")
    if found[-1] is not None and order[-1] != found[-1]:
        problems.append(f"{HEADINGS[-1]} is not the last section")
    problems.extend(check_lenses(sec("findings")))
    for key in ("findings", "cuts and simplifications", "coverage", "engine parts to cut or merge"):
        for row in rows_without_issue(sec(key)):
            problems.append(f"row with no issue number: {row[:90]}. "
                            "Fix: cite its #number, or write \"Dropped:\" and why no story holds it")
    problems.extend(why_problems(sec("added to the board")))
    cov = sec("coverage")
    if by_heading.get("coverage") and not any(ISSUE.search(l) or re.search("dropped:|unproven", l, re.I) for l in cov):
        problems.append("coverage lists nothing. Fix: list each finding's issue or its Dropped: reason")
    cuts_text = "\n".join(sec("cuts and simplifications"))
    problems.extend(cut_problems(cuts_text, repo))
    last = "\n".join(sec("read and unknown"))
    unknown_rx = r"\bunknown\b|\bnot (checked|run|verified|done|tested)\b|\bnothing unverified\b"
    if by_heading.get("read and unknown") and not re.search(unknown_rx, last, re.I):
        problems.append("read and unknown says nothing about what was not checked. "
                        "Fix: state it, or \"nothing unverified\" with what was run")
    design_section = sec("target design")
    problems.extend(design_problems(design_section))
    if by_heading.get("target design"):
        for name in merge_candidates(design_section):
            if name and name.lower() not in cuts_text.lower():
                problems.append(f"merge candidate {name} named in the target design is missing from Cuts and "
                                f"simplifications. Fix: add its row there with the lines it saves and its story")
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
# the security route reports the standard headings, so it runs the full check, just without the two the
# whole-target route alone needs (map and history, target design)
MAP_OPTIONAL_ROUTES = ("security",)


def main(argv):
    repo, route, session = None, None, None
    if "--session" in argv:
        i = argv.index("--session")
        session, argv = argv[i + 1] if i + 1 < len(argv) else "", argv[:i] + argv[i + 2:]
    if "--route" in argv:
        i = argv.index("--route")
        route, argv = argv[i + 1] if i + 1 < len(argv) else "", argv[:i] + argv[i + 2:]
        if route not in SMALL_ROUTES + MAP_OPTIONAL_ROUTES:
            print(f"REPORT: unknown route {route!r}. Fix: use plan, docs, changes or security, or leave --route off for the full report")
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
    if route in SMALL_ROUTES:  # a small route's report is a findings list: at least one line
        problems = [] if text.strip() else ["the report is empty. Fix: list each finding with its file:line and fix, or write \"Checked, nothing found\" with what was checked"]
    elif route in MAP_OPTIONAL_ROUTES:
        problems = check(text, repo, optional=("map and history", "target design")) + (unread(repo, text) if repo else [])
    else:
        problems = check(text, repo) + (unread(repo, text) if repo else [])
    for p in problems:
        print("REPORT: " + p)
    if not problems:
        print("report: complete.")
        if session:
            audit.close(session)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
