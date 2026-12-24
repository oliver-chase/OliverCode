#!/usr/bin/env python3
"""The audit's steps, in the order SKILL.md's procedure runs them, and the chat's pointer to them.

No command line. `findings.py LEDGER step NAME --session S` records a step, and `open_audit`, `due`, `missing` and
`close` are called directly by status_hint.py, early-stop-guard.py and findings.py. STEPS is the session driver's
order, which the hooks nag from: map, read, file, report. `map` is the purpose, journeys, history and measures
`references/system.md` describes, and `read` includes verification. LEDGER_STEPS adds the outcome step, right
after `map`, the cut pass, and the plan step, right after the cut pass: the whole-target route alone runs all
three (`route_steps`). The plan step records itself only through `findings.py`'s `plan_record`, never the bare
`step` command, so it is never marked done with no plan behind it. The ledger holds the
steps that were recorded, and `require` checks them
before any filing or report, so a resumed chat with no open audit is gated too. `steps_line` is the line the full
report prints first.
Tests: python3 -m unittest test_audit
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts" / "lib"))
import failure_log  # noqa: E402
import saved_state  # noqa: E402

STEPS = ("map", "read", "file", "report")
LEDGER_STEPS = ("map", "outcome", "read", "cut", "plan", "file", "report")
ROUTES = ("whole", "skills", "docs", "changes", "plan", "security", "leftovers", "cut")
WHOLE_ONLY = ("outcome", "cut", "plan")  # ledger-only steps the whole-target route alone runs, the cut pass also on the cut route
CUT_ROUTE = ("cut", "file", "report")  # a size question: the cut pass, its filing and its report, nothing wider


def route_steps(route):
    """The steps ROUTE owes, in order: the outcome step, the cut pass and the plan step only on the whole-target route, the cut route holds the cut pass alone."""
    if route == "cut":
        return CUT_ROUTE
    return tuple(s for s in LEDGER_STEPS if s not in WHOLE_ONLY or route == "whole")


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


def require(done, before, route="whole"):
    """Refused unless every step of ROUTE before BEFORE is in DONE, the steps the ledger recorded."""
    order = route_steps(route)
    left = [s for s in order[:order.index(before)] if s not in done]
    if left:
        fix = ("run the cut pass (references/cut.md), then" if left[0] == "cut" else
               "run the plan step (the read-roles agent, findings.py LEDGER plan), then"
               if left[0] == "plan" else "do it, then")
        raise Refused(f"step {left[0]!r} has not run. Fix: {fix} run findings.py LEDGER step --step {left[0]} --session S")


def steps_line(done, route="whole"):
    """One line naming every step of ROUTE and its result, for the full report's first line."""
    return "steps: " + ", ".join(f"{s} {'ok' if s in done else 'pending'}" for s in route_steps(route))


def close(session):
    state = load(session)
    if state:
        state["closed"] = True
        _save(session, state)

