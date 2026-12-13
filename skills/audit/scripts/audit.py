#!/usr/bin/env python3
"""The audit session's pointer: which of the four steps ran, held once, so no session tracks its own progress.

No command line. `findings.py LEDGER step NAME --session S` records a step, and `open_audit`, `missing` and
`close` are called directly by status_hint.py, early-stop-guard.py and findings.py. STEPS is the one order every
route runs (SKILL.md's procedure): map, read, file, report. `map` is the purpose, journeys, history and measures
`references/system.md` describes, and `read` includes verification. `report --full` records `report` itself and
closes the audit. `require` is what findings.py calls before it files or delivers the report, and `steps_line` is
the line the full report prints first. A session with no open audit is not gated.
Tests: python3 -m unittest test_audit
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts" / "lib"))
import failure_log  # noqa: E402
import saved_state  # noqa: E402

STEPS = ("map", "read", "file", "report")


class Refused(Exception):
    pass


def _path(session):
    safe = re.sub(r"[^\w-]", "", str(session))
    if not safe:
        raise Refused("no session id given. Fix: pass the chat's own session id")
    return failure_log.home() / "audits" / "sessions" / f"{safe}.json"


def load(session):
    return saved_state.read(_path(session))  # an unreadable session file is set aside


def _save(session, state):
    path = _path(session)
    with failure_log.locked(path):
        if not saved_state.write(path, state):
            raise Refused(f"{path} came from a newer version. Fix: update OliverCode, then retry")


def is_open(session):
    state = load(session)
    return bool(state) and not state.get("closed")


def open_audit(session):
    """Record the audit open for SESSION. Idempotent: an already-open session keeps its steps."""
    if not is_open(session):
        _save(session, {"steps": [], "closed": False})


def _done(session):  # SESSION's run steps, or None with no open audit, so every reader shares one open check
    return load(session).get("steps", []) if is_open(session) else None


def due(session):
    done = _done(session)
    return next((s for s in STEPS if s not in done), None) if done is not None else None


def missing(session):
    """The steps SESSION's audit still owes, oldest first. [] once closed (or never opened)."""
    done = _done(session)
    if done is None:
        return []
    return [s for s in STEPS if s not in done]


def mark(session, step):
    """Mark STEP done. Refused with no open audit, or when STEP is not the one due."""
    done = _done(session)
    if done is None:
        raise Refused(f"session {session!r} has no open audit. Fix: open one with one of the five trigger wordings first")
    next_step = due(session)
    if step != next_step:
        raise Refused(f"step {step!r} is out of order. Fix: run {next_step or 'nothing more, every step ran'} first")
    state = load(session)
    state["steps"].append(step)
    _save(session, state)


def require(session, through):
    """Refused unless every step up to and including THROUGH has run. Not gated with no open audit."""
    done = _done(session)
    if done is None:
        return
    left = [s for s in STEPS[:STEPS.index(through) + 1] if s not in done]
    if left:
        raise Refused(f"step {left[0]!r} has not run. Fix: do it, then run findings.py LEDGER step --session {session} --step {left[0]}")


def steps_line(session):
    """One line naming every step and its result, for the full report's first line."""
    done = load(session).get("steps", [])
    return "steps: " + ", ".join(f"{s} {'ok' if s in done else 'pending'}" for s in STEPS)


def close(session):
    state = load(session)
    if state:
        state["closed"] = True
        _save(session, state)

