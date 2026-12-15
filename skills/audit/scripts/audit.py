#!/usr/bin/env python3
"""The audit's own driver: the one step order, held once, so no session tracks or skips its own progress.

Usage (the session's own loop; `open_audit`, `missing` and `close` are called directly by
status_hint.py, early-stop-guard.py and check_report.py, so they carry no CLI command):
    audit.py SESSION next                  # the one step due, or "every step ran"
    audit.py SESSION done --step STEP      # mark STEP done; refused when STEP is out of order

SESSION's state is one private file, outside every repo. STEPS is the one order every route runs
(SKILL.md's procedure): scope, measures, read, verify, report, file, map, coverage. On the
whole-target route, `scope` is also the map step `references/system.md` describes: the purpose, the
one output the target exists to produce, each journey with its feature or file, and the history
read from the target's own git log, all recorded before any later step is offered, since `due` and
`mark` already refuse to move past a step that has not run. `require` is what findings.py calls
before it files or delivers the report, and `steps_line` is the line the full report prints first:
each step and its result, in order. A session with no open audit is not gated. Exit 1 on a
refusal, with the reason. Tests: python3 -m unittest test_audit
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts" / "lib"))
import failure_log  # noqa: E402

STEPS = ("scope", "measures", "read", "verify", "report", "file", "map", "coverage")


class Refused(Exception):
    pass


def _path(session):
    safe = re.sub(r"[^\w-]", "", str(session))
    if not safe:
        raise Refused("no session id given. Fix: pass the chat's own session id")
    return failure_log.home() / "audits" / "sessions" / f"{safe}.json"


def load(session):
    return failure_log.read_json(_path(session))


def _save(session, state):
    failure_log.write_private(_path(session), json.dumps(state))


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
    return [s for s in STEPS if s not in done] or \
        ['report --full, then check_report.py, until it prints "report: complete."']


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
        raise Refused(f"step {left[0]!r} has not run. Fix: run audit.py {session} next, "
                      f"do what it names, then audit.py {session} done --step {left[0]}")


def steps_line(session):
    """One line naming every step and its result, for the full report's first line."""
    done = load(session).get("steps", [])
    return "steps: " + ", ".join(f"{s} {'ok' if s in done else 'pending'}" for s in STEPS)


def close(session):
    state = load(session)
    if state:
        state["closed"] = True
        _save(session, state)


def main(argv):
    if len(argv) < 3:
        print(__doc__.strip())
        return 2
    session, cmd, rest = argv[1], argv[2], argv[3:]
    step = rest[rest.index("--step") + 1] if "--step" in rest else ""
    try:
        if cmd == "next":
            print(due(session) or "every step ran")
        elif cmd == "done":
            mark(session, step)
            print(f"{step} done")
        else:
            print(__doc__.strip())
            return 2
    except Refused as e:
        print(f"REFUSED: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
