"""The one shape every health check reports in: it prints its rows under a section title and returns their Tally.

A [WARN] row never fails the run, so a standalone clone that lacks local context still exits 0 (docs/SETUP.md). Warnings and
skipped checks are counted apart from passes, so the summary claims only what was verified.
"""

from __future__ import annotations

import shlex
from itertools import zip_longest
from typing import NamedTuple

from lib.storage import Problem


class Tally(NamedTuple):
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    warned: int = 0

    def __add__(self, other: tuple[int, ...]) -> Tally:
        return Tally(*map(sum, zip_longest(self, other, fillvalue=0)))

    def summary(self) -> str:
        """One line that never overstates what was checked."""
        notes = [f"{self.warned} warning{'s' if self.warned != 1 else ''} (see WARN above)"] if self.warned else []
        if self.skipped:
            notes.append(f"{self.skipped} skipped for missing context")
        if self.failed:
            return f"UNHEALTHY — {self.failed} failed, {self.passed} passed" + "".join(f", {note}" for note in notes)
        head = f"HEALTHY — {self.passed} {'check' if self.passed == 1 else 'checks'} passed"
        return f"{head}, {', '.join(notes)}; nothing failed" if notes else head


NOTHING, PASSED, FAILED, SKIPPED, WARNED = Tally(), Tally(passed=1), Tally(failed=1), Tally(skipped=1), Tally(warned=1)


def section(title: str) -> None:
    print(f"\n{title}:")


def _row(label: str, text: str, tally: Tally) -> Tally:
    print(f"  [{label}] {text}")
    return tally


def info(text: str) -> Tally:
    return _row("INFO", text, NOTHING)


def ok(text: str) -> Tally:
    return _row("OK", text, PASSED)


def warn(text: str) -> Tally:
    return _row("WARN", text, WARNED)


def fail(text: str) -> Tally:
    return _row("FAIL", text, FAILED)


_LEVELS = {"FAIL": FAILED, "WARN": WARNED, "OK": PASSED}  # INFO and EXCEPTION count nothing


def _generic(problem: Problem) -> str:
    """The fix with the repo's folder written as <repo>, so repos that need the same fix share a line."""
    return problem.fix.replace(shlex.quote(problem.path), "<repo>").replace(problem.path, "<repo>") if problem.path else problem.fix


def by_cause(problems: list[Problem]) -> Tally:
    """Print one line for each cause (level, requirement, text and fix), naming every repo it covers, and count each problem once."""
    causes: dict[tuple[str, str, str, str], list[Problem]] = {}
    for problem in problems:
        causes.setdefault((problem.level, problem.step, problem.text, _generic(problem)), []).append(problem)
    total = NOTHING
    for (level, step, text, fix), found in causes.items():
        repos = ", ".join(dict.fromkeys(p.repo for p in found if p.repo))
        shown = fix if len({p.fix for p in found}) > 1 else found[0].fix
        line = "".join((f"{repos}: " if repos else "", f"{step}: " if step else "", text, f". Fix: {shown}" if fix else ""))
        _row(level, line + (" (<repo> is each repo named)" if "<repo>" in shown else ""), NOTHING)
        for _ in found:
            total += _LEVELS.get(level, NOTHING)
    return total
