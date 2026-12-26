"""The one shape every health check reports in: a list of Problem rows, each with a level, returned in titled sections.
A WARN row never fails the run, so a standalone clone that lacks local context still exits 0 (docs/SETUP.md), and a healthy run prints nothing."""

from __future__ import annotations

import shlex

from lib import local_config
from lib.repo_state import Problem

NO_ADVICE = "leave it until you have read it, since no safe change is known"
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


def included(problems: list[Problem]) -> list[Problem]:
    """The rows of a repo the owner included, the engine's own rows, and the rows that name no repo. A repo that is excluded or unlisted drops out of every output and exit status."""
    names = local_config.included_repos()
    return [p for p in problems if not p.repo or p.repo in names or p.repo == local_config.OC_ROOT.name]


def decisions(problems: list[Problem]) -> list[str]:
    """One line for each failure the owner must settle, with its fix or else NO_ADVICE. A warning, a pass or a skip is no decision."""
    return [line if ". Fix: " in line else f"{line}. Recommend: {NO_ADVICE}"
            for level, line in lines([p for p in included(problems) if p.level == "FAIL"]) if level == "FAIL"]


def summary(sections: list[Section]) -> int:
    """1 when an included repo or the machine has a failed row, else 0."""
    return int(any(p.level == "FAIL" for _, found in sections for p in included(found)))


def print_report(sections: list[Section]) -> int:
    """Print each decision the owner must settle and nothing else, so a healthy run prints nothing; 1 when a row failed."""
    for line in decisions([p for _, found in sections for p in found]):
        print(line)
    return summary(sections)
