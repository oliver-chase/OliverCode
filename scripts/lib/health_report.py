"""The one shape every health check reports in: a list of Problem rows, each with a level, which the printer groups under section titles.

A WARN row never fails the run, so a standalone clone that lacks local context still exits 0 (docs/SETUP.md). Warnings and
skipped checks are counted apart from passes, so the summary claims only what was verified.
"""

from __future__ import annotations

import shlex
from collections import Counter

from lib.repo_state import Problem

Section = tuple[str, list[Problem]]  # a title and the rows its checks returned


def row(level: str, text: str) -> Problem:
    """A row with no repo or fix: FAIL, WARN, OK or INFO. SKIP prints as INFO and counts as skipped."""
    return Problem("", text, level=level)


def _generic(problem: Problem) -> str:
    """The fix with the repo's folder written as <repo>, so repos that need the same fix share a line."""
    return problem.fix.replace(shlex.quote(problem.path), "<repo>").replace(problem.path, "<repo>") if problem.path else problem.fix


def lines(problems: list[Problem]) -> list[tuple[str, str]]:
    """(level, line) for each cause (level, requirement, text and fix), naming every repo it covers."""
    causes: dict[tuple[str, str, str, str], list[Problem]] = {}
    for problem in problems:
        causes.setdefault((problem.level, problem.step, problem.text, _generic(problem)), []).append(problem)
    out = []
    for (level, step, text, fix), found in causes.items():
        repos = ", ".join(dict.fromkeys(p.repo for p in found if p.repo))
        shown = fix if len({p.fix for p in found}) > 1 else found[0].fix
        line = "".join((f"{repos}: " if repos else "", f"{step}: " if step else "", text, f". Fix: {shown}" if fix else ""))
        out.append((level, line + (" (<repo> is each repo named)" if "<repo>" in shown else "")))
    return out


def summary(sections: list[Section]) -> str:
    """One line that never overstates what was checked."""
    count = Counter(p.level for _, found in sections for p in found)
    passed, failed, skipped, warned = count["OK"], count["FAIL"], count["SKIP"], count["WARN"]
    notes = [f"{warned} warning{'s' if warned != 1 else ''} (see WARN above)"] if warned else []
    if skipped:
        notes.append(f"{skipped} skipped for missing context")
    if failed:
        return f"UNHEALTHY — {failed} failed, {passed} passed" + "".join(f", {note}" for note in notes)
    head = f"HEALTHY — {passed} {'check' if passed == 1 else 'checks'} passed"
    return f"{head}, {', '.join(notes)}; nothing failed" if notes else head


def print_report(sections: list[Section]) -> int:
    """Print each non-empty section with one line for each cause, then the summary; 1 when a row failed."""
    for title, found in sections:
        if found and title:
            print(f"\n{title}:")
        for level, line in lines(found):
            print(f"  [{'INFO' if level == 'SKIP' else level}] {line}")
    print(f"\n{'=' * 40}")
    print(summary(sections))
    return int(any(p.level == "FAIL" for _, found in sections for p in found))
