#!/usr/bin/env python3
"""The audit's steps, in the order SKILL.md's procedure runs them, the chat's pointer to them, and the one command that reads the files.
STEPS is the hooks' nag order and LEDGER_STEPS the full order, which `require` checks before any filing or report.
    audit.py run TARGET --session S [--story N] [--route whole]   # read every pending file in waves, save each finding in the ledger, then mark the files read
A chat and a drain both call `run`. Exit 1 names the session that holds an open audit. Tests: python3 -m unittest test_audit
"""
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts" / "lib"))
sys.path.insert(1, str(Path(__file__).resolve().parents[3] / "scripts"))
import audit_ledger  # noqa: E402
import failure_log  # noqa: E402
import load_guard  # noqa: E402
import saved_state  # noqa: E402

STEPS = ("map", "read", "file", "report")
LEDGER_STEPS = ("map", "outcome", "read", "cut", "screens", "plan", "file", "report")
ROUTES = ("whole", "skills", "docs", "changes", "plan", "security", "leftovers", "cut", "screens")
WHOLE_ONLY = ("outcome", "cut", "screens", "plan")  # ledger-only steps the whole-target route alone runs, the cut pass also on the cut route and the screens step on the screens route
ONLY_ROUTES = {"cut": ("cut", "file", "report"),  # a size question: the cut pass, its filing and its report, nothing wider
               "screens": ("screens", "file", "report")}  # "audit the screens": the screens step, its filing and its report


def route_steps(route):
    """The steps ROUTE owes, in order: the outcome step, the cut pass, the screens step and the plan step only on the whole-target route, the cut and screens routes hold their own step alone."""
    if route in ONLY_ROUTES:
        return ONLY_ROUTES[route]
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



READ_LINES = 3000  # lines one reader takes


def _shape():
    """The JSON a reader's reply must fit: its findings, one object with findings.FIELDS, and the files it did not finish."""
    import findings
    item = {"type": "object", "properties": {f: {"type": "string"} for f in findings.FIELDS}, "required": list(findings.FIELDS)}
    return {"type": "object", "properties": {"findings": {"type": "array", "items": item}, "unread": {"type": "array", "items": {"type": "string"}}},
            "required": ["findings", "unread"]}


def _keep_findings(path, found):
    """Add a batch's findings to the ledger at PATH under its first chunk still reading, or a new one, and close that chunk. Nothing is saved when one finding is refused."""
    import findings
    from lib import owner_queue
    with failure_log.locked(Path(path)):
        led = findings.load(path)
        chunk = next((c for c, v in led["chunks"].items() if not v["done"]), None)
        if chunk is None:
            chunk = f"b{len(led['chunks']) + 1}"
            led["chunks"][chunk] = {"done": False}
        for item in found:
            findings.add(led, chunk, {k: f"withheld, it quotes a secret: read {item['where']}" if k != "where" and owner_queue.holds_secret(str(v)) else v for k, v in item.items()})
        findings.done(led, chunk)
        findings.save(path, led)


def _kept(target, path, files, reply):
    """{file: why} for the files of one batch a reader left pending. Its findings are saved before its files are marked read."""
    import findings
    got = reply.get("structured")
    ok = isinstance(got, dict) and isinstance(got.get("findings"), list) and isinstance(got.get("unread"), list)
    why = (reply.get("error") or (f"the reader exited {reply['code']}" if reply.get("code") else "")
           or ("" if ok else "its reply was not the findings shape")
           or ("it named an unread file outside its batch" if any(f not in files for f in got["unread"]) else ""))
    if not why:
        try:
            _keep_findings(path, got["findings"])
        except (findings.Refused, OSError, TypeError, KeyError) as exc:
            why = f"its findings were not saved: {exc}"
    if why:
        return {f: why for f in files}
    audit_ledger.mark(target, [f for f in files if f not in got["unread"]])
    return {f: "the reader left it unread" for f in got["unread"]}


def read_files(target, path, session, batches, story=None, stop=lambda: ""):
    """Read BATCHES of TARGET's files in waves, as many readers at once as load_guard allows, and return {file: why} for the files left pending.
    `stop()` is the run's limit: a reason, and no wave starts. Each reply's cost is logged and printed, and the coordinating thread alone saves.
    shortcut: an overloaded machine stops the waves instead of waiting, run the command again later."""
    from lib import agent_loop, model, standard
    lenses = Path(__file__).resolve().parents[1] / "references" / "lenses.md"
    owner = f"story-{story}" if story else f"audit-{session}"
    left, wave = {}, 0

    def read(files):
        prompt = (f"You are auditing one slice of this repo, line by line. Make no edits. Your files: {', '.join(files)}. Read every line of every file in full. "
                  f"Apply the lenses in {lenses} and verify each finding against the code before you report it.\n\n{standard.text('audit')}\n\n"
                  "Reply in the schema: each finding, and in `unread` the files you did not finish, [] when you finished all.")
        try:
            return model.run_cli(prompt, str(target), allowed_tools=agent_loop.READER_TOOLS, max_turns=60, timeout=900, model="sonnet", schema=_shape())
        except (model.ModelError, OSError, subprocess.SubprocessError) as exc:
            return {"error": f"the reader failed: {exc}"}

    while batches:
        readers = min(load_guard.advice(os.getloadavg()[0], os.cpu_count() or 1)[0], load_guard.audit_reader_limit())
        if why := stop() or ("" if readers else "the machine is overloaded, run the command again later"):
            left.update({f: why for files in batches for f in files})
            break
        now, batches, wave = batches[:readers], batches[readers:], wave + 1
        with ThreadPoolExecutor(max_workers=len(now)) as pool:
            replies = list(pool.map(read, now))
        for files, reply in zip(now, replies):
            if "error" not in reply:
                agent_loop.log_round(owner, wave, "sonnet", reply, kind="audit", audit=True)
            left.update(_kept(target, path, files, reply))
        print(f"wave {wave}: {len(now)} readers, cost ${sum(float(r.get('cost_usd') or 0) for r in replies):.2f}")
    return left


def run(target, session, story=None, route="whole", stop=lambda: ""):
    """Read TARGET's pending files into its ledger and return (ledger path, ledger, {file: why} left pending). A finished ledger is set aside and a new one starts; an open one of another session is refused.
    The read step is recorded once no file is pending and it is the step due."""
    import findings
    if not session:
        raise Refused("no session id given. Fix: pass --session with the chat's own session id")
    batches = [files for files, _ in audit_ledger.batches(target, READ_LINES)]
    try:
        path = findings.ledger_path(target)
        with failure_log.locked(path):
            led = findings.load(path) if path.exists() else {}
            if led and "report" not in led["steps"] and led["coordinator"] != session:
                raise Refused(f"{path} is held by session {led['coordinator']!r}, not {session!r}. Fix: run it from that session, or finish that audit first")
            if not led or "report" in led["steps"]:
                findings.start(str(path), str(target), session, [f"b{i}" for i in range(1, len(batches) + 1)] or ["b1"], route)
        left = read_files(target, str(path), session, batches, story, stop)
        with failure_log.locked(path):
            led = findings.load(path)
            if not audit_ledger.pending(target) and next((s for s in route_steps(led["route"]) if s not in led["steps"]), None) == "read":
                findings._record_step(led, session, "read")
                findings.save(path, led)
    except findings.Refused as exc:
        raise Refused(str(exc)) from exc
    return path, led, left


def main(argv):
    args = argv[1:]
    if len(args) < 2 or args[0] != "run":
        print(__doc__.strip())
        return 2
    opts = dict(zip(args[2::2], args[3::2]))
    try:
        _, led, left = run(args[1], opts.get("--session", ""), opts.get("--story"), opts.get("--route", "whole"))
    except Refused as exc:
        print(f"REFUSED: {exc}")
        return 1
    for file, why in left.items():
        print(f"unread: {file}: {why}")
    print(f"{len(led['findings'])} findings in the ledger, {len(left)} files still pending")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
