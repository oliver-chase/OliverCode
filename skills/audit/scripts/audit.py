#!/usr/bin/env python3
"""The audit's steps, in the order SKILL.md's procedure runs them, the chat's pointer to them, and the one command that reads the files.
STEPS is the hooks' nag order and LEDGER_STEPS the full order, which `require` checks before any filing or report.
    audit.py run TARGET --session S [--story N] [--focus cuts|screens|security] [--all]   # read every pending file in waves, save each finding in the ledger, then mark the files read
        # and have a fresh checker per file judge every finding that has no verdict (the verify step); with no focus, once no file is pending, it then
        # records the map and outcome steps, runs the leftover search and cut measure (cut), the app (screens) and one reader over the findings, those results,
        # docs/SYSTEM-MAP.md and docs/PRODUCT.md (system), whose findings a fresh checker judges; last it files what was confirmed (file_findings)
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
from _fleet import GitError  # noqa: E402
import failure_log  # noqa: E402
import load_guard  # noqa: E402
import saved_state  # noqa: E402

STEPS = ("map", "read", "file", "report")
LEDGER_STEPS = ("map", "outcome", "read", "verify", "cut", "screens", "system", "plan", "file", "report")
ROUTES = ("whole", "security", "cut", "screens")  # an audit with no focus, then one focus each; a record of the old skills, docs, changes, plan and leftovers routes still reads as the base steps
FOCUS = {"cuts": "cut", "screens": "screens", "security": "security"}
WHOLE_ONLY = ("outcome", "cut", "screens", "system", "plan")  # ledger-only steps the whole-target route alone runs, the cut pass also on the cut route and the screens step on the screens route
ONLY_ROUTES = {"cut": ("cut", "file", "report"),  # a size question: the cut pass, its filing and its report, nothing wider
               "screens": ("screens", "file", "report")}  # "audit the screens": the screens step, its filing and its report


def route_steps(route, done=()):
    """The steps ROUTE owes, in order: the outcome, cut, screens, system and plan steps only with no focus, the cuts and screens focus hold their own step alone, and any other route, security or an old record's, the base steps.
    A record whose plan step is in DONE with no system step predates that step and is not asked for it."""
    if route in ONLY_ROUTES:
        return ONLY_ROUTES[route]
    return tuple(s for s in LEDGER_STEPS if (s not in WHOLE_ONLY or route == "whole") and not (s == "system" and "plan" in done and s not in done))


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
    order = route_steps(route, done)
    left = [s for s in order[:order.index(before)] if s not in done]
    if left:
        fix = ("run the cut pass (references/cut.md), then" if left[0] == "cut" else
               "run the audit command (audit.py run TARGET --session S), which reads the whole system, then" if left[0] == "system" else
               "run the plan step (the read-roles agent, findings.py LEDGER plan), then"
               if left[0] == "plan" else "run the verify step (audit.py run TARGET --session S), then"
               if left[0] == "verify" else "do it, then")
        raise Refused(f"step {left[0]!r} has not run. Fix: {fix} run findings.py LEDGER step --step {left[0]} --session S")


def steps_line(done, route="whole"):
    """One line naming every step of ROUTE and its result, for the full report's first line."""
    return "steps: " + ", ".join(f"{s} {'ok' if s in done else 'pending'}" for s in route_steps(route, done))


def close(session):
    state = load(session)
    if state:
        state["closed"] = True
        _save(session, state)



READ_LINES = 3000  # lines one reader takes


def _shape():
    """The JSON a reader's reply must fit: its findings, one object with findings.FIELDS, and the files it did not finish.
    The lens and priority are the values findings.add takes, `where` lists FILE:LINE entries, and `red` names the kept test of a test necessity finding."""
    import findings
    props = {f: {"type": "string"} for f in findings.FIELDS}
    props |= {"lens": {"type": "string", "enum": list(findings.LENSES)}, "priority": {"type": "string", "enum": list(findings.SCALE)},
              "where": {"type": "array", "items": {"type": "string"}}, "red": {"type": "string"}}
    item = {"type": "object", "properties": props, "required": list(findings.FIELDS)}
    return {"type": "object", "properties": {"findings": {"type": "array", "items": item}, "unread": {"type": "array", "items": {"type": "string"}}},
            "required": ["findings", "unread"]}


def _keep_findings(path, found, judged=None):
    """Add a batch's findings to the ledger at PATH under its first chunk still reading, or a new one, and close that chunk.
    A finding the ledger refuses is kept whole with its reason in the ledger's `unsaved` list, and the others are saved.
    A system reader's JUDGED results are kept in the same save."""
    import findings
    from lib import owner_queue
    with failure_log.locked(Path(path)):
        led = findings.load(path)
        chunk = next((c for c, v in led["chunks"].items() if not v["done"]), None)
        if chunk is None:
            chunk = f"b{len(led['chunks']) + 1}"
            led["chunks"][chunk] = {"done": False}
        for item in found:
            item = item if isinstance(item, dict) else {"finding": item}
            item = {k: f"withheld, it quotes a secret: read {item.get('where')}" if k != "where" and owner_queue.holds_secret(str(v)) else v for k, v in item.items()}
            try:
                findings.add(led, chunk, item)
            except (findings.Refused, TypeError, KeyError, IndexError, AttributeError) as exc:
                led.setdefault("unsaved", []).append({"finding": item, "reason": str(exc)})
        findings.done(led, chunk)
        if judged is not None:
            findings.judge(led, judged)
        findings.save(path, led)


def _kept(target, path, files, reply):
    """{file: why} for the files of one batch a reader left pending. A reply that came back has its findings saved before its files are marked read,
    and a file audit_ledger.mark would not record stays pending with its reason."""
    import findings
    got = reply.get("structured")
    ok = isinstance(got, dict) and isinstance(got.get("findings"), list) and isinstance(got.get("unread"), list)
    why = reply.get("error") or (f"the reader exited {reply['code']}" if reply.get("code") else "") or ("" if ok else "its reply was not the findings shape")
    if ok:
        try:
            _keep_findings(path, got["findings"])
        except (findings.Refused, OSError) as exc:
            why = why or f"its findings were not saved: {exc}"
    if not why and any(f not in files for f in got["unread"]):
        why = "it named an unread file outside its batch"
    if why:
        return {f: why for f in files}
    read = [f for f in files if f not in got["unread"]]
    no = audit_ledger.unmarkable(target, read)
    audit_ledger.mark(target, read)
    return {**{f: "the reader left it unread" for f in got["unread"]}, **no}


limit = {}  # the usage limit a reply named in this run: {"reason", "reset"?}, else empty; run clears it, and the drain reads it


def _note(reply):
    """REPLY, its usage limit recorded in `limit` when it names one."""
    from lib import agent_loop
    if hit := agent_loop.usage_limit(reply):
        limit.update(hit, reason=agent_loop.USAGE_LIMIT_REASON)
    return reply


def read_files(target, path, session, batches, story=None, stop=lambda: ""):
    """Read BATCHES of TARGET's files in waves, as many readers at once as load_guard allows and at least one, and return {file: why} for the files left pending.
    `stop()` is the run's limit: a reason, and no wave starts. Each reply's cost is logged and printed, and the coordinating thread alone saves."""
    from lib import agent_loop, model, standard
    lenses = Path(__file__).resolve().parents[1] / "references" / "lenses.md"
    owner = f"story-{story}" if story else f"audit-{session}"
    left, wave = {}, 0

    def read(files):
        prompt = (f"You are auditing one slice of this repo, line by line. Make no edits. Your files: {', '.join(files)}. Read every line of every file in full. "
                  f"Apply the lenses in {lenses} and verify each finding against the code before you report it.\n\n{standard.text('audit')}\n\n"
                  "Reply in the schema: each finding, and in `unread` the files you did not finish, [] when you finished all.")
        try:
            return _note(model.run_cli(prompt, str(target), allowed_tools=agent_loop.READER_TOOLS, max_turns=60, timeout=900, model="sonnet", schema=_shape()))
        except (model.ModelError, OSError, subprocess.SubprocessError) as exc:
            return {"error": f"the reader failed: {exc}"}

    while batches:
        readers = max(1, min(load_guard.advice(os.getloadavg()[0], os.cpu_count() or 1)[0], load_guard.audit_reader_limit()))
        if why := stop():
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


CHECK_PROMPT = ("You are checking audit findings against this repo's code. Make no edits and run no command: you have Read, Grep and Glob only. "
                "For each finding below, read the code it names and give one verdict by its id: confirmed, with its priority P0, P1 or P2 "
                "and the evidence you read; unproven, with the blocker that stopped the proof (a test run you cannot make is one, and so is "
                "an owner's decision on a release, permission, spending, public or account change, or an outside write); "
                "or rejected, when the code does not have the fault. A confirmed verdict needs a priority and an unproven one a blocker; any other priority is -. A cut or a deletion is confirmed, not unproven, when the code shows it.\n\n")


def _verdict_shape():
    """The JSON a checker's reply must fit: one verdict for each finding it judged."""
    import findings
    field = {"type": "string"}
    item = {"type": "object", "properties": {**{k: field for k in ("id", "blocker", "evidence")}, "priority": {"type": "string", "enum": [*findings.SCALE, "-"]}, "status": {"type": "string", "enum": ["confirmed", "unproven", "rejected"]}},
            "required": ["id", "status"]}
    return {"type": "object", "properties": {"verdicts": {"type": "array", "items": item}}, "required": ["verdicts"]}


def _check_file(target, fs):
    """One fresh checker's reply on FS, the findings of one file, or {"error"} when it failed."""
    from lib import agent_loop, model
    prompt = CHECK_PROMPT + "\n".join(f"{f['id']}: {f['defect']} | where {', '.join(f['where'])} | evidence {f['evidence']} | fix {f['fix']}" for f in fs)
    try:
        return _note(model.run_cli(prompt, str(target), allowed_tools=agent_loop.READER_TOOLS, max_turns=30, timeout=900, model="sonnet", schema=_verdict_shape()))
    except (model.ModelError, OSError, subprocess.SubprocessError) as exc:
        return {"error": f"the checker failed: {exc}"}


def verify(target, path, session, story=None, stop=lambda: ""):
    """Have a fresh checker judge each finding of the ledger at PATH that has no verdict: one checker per file, with Read, Grep
    and Glob only, and each answer saved as it comes. The verify step is recorded only once every finding has a verdict. Returns the
    ids still unjudged: a checker that fails, a stop, or an answer findings.verdict refuses leaves its finding unjudged.
    shortcut: one checker at a time, so a long audit waits on each file; run the checkers in waves like read_files when that costs too much."""
    import findings
    from lib import agent_loop, owner_queue
    owner = f"story-{story}" if story else f"audit-{session}"
    by_file = {}
    for f in findings.load(path)["findings"]:
        if not f.get("verdict"):
            by_file.setdefault(findings._path(f["where"][0]), []).append(f)
    for wave, fs in enumerate(by_file.values(), 1):
        if stop():
            break
        reply = _check_file(target, fs)
        if "error" not in reply:
            agent_loop.log_round(owner, wave, "sonnet", reply, kind="audit", audit=True)
        answers = {v.get("id"): {k: "withheld, it quotes a secret" if owner_queue.holds_secret(str(x)) else x for k, x in v.items()}
                   for v in (reply.get("structured") or {}).get("verdicts") or []}
        with failure_log.locked(Path(path)):
            led = findings.load(path)
            for f in fs:
                if v := answers.get(f["id"]):
                    try:
                        findings.verdict(led, session, f["id"], "checker", v.get("status", ""), v.get("priority", ""), v.get("blocker", ""), v.get("evidence", ""))
                    except findings.Refused:
                        pass  # the finding stays unjudged, and the step is not recorded
            findings.save(path, led)
    with failure_log.locked(Path(path)):
        led = findings.load(path)
        unjudged = [f["id"] for f in led["findings"] if not f.get("verdict")]
        if not unjudged and _due_step(led) == "verify":
            findings._record_step(led, session, "verify")
            findings.save(path, led)
    return unjudged


def _due_step(led):
    """The first step of the ledger's route not yet recorded, None once every step ran."""
    return next((s for s in route_steps(led["route"], led["steps"]) if s not in led["steps"]), None)


def _record(path, session, step, record=None):
    """Record STEP in the ledger at PATH when it is the step due."""
    import findings
    with failure_log.locked(Path(path)):
        led = findings.load(path)
        if _due_step(led) == step:
            findings._record_step(led, session, step, record)
            findings.save(path, led)


def _cut_results(target):
    """The cut pass's record from the scripts: the leftover search's rows and the large test areas. Each other check waits for the system reader's result."""
    import findings
    done = findings.run([sys.executable, str(Path(__file__).with_name("sweep.py")), str(target)])
    if done.returncode:
        raise Refused(f"sweep.py failed ({done.returncode}): {done.stderr.strip()[-200:]}. Fix: run it on {target} and repair the error")
    return {"leftover scan": done.stdout.splitlines(), "test mass": findings._large_tests(target)}


def _system_shape():
    """The system reader's reply: the findings, the unread files, and `judged`, a result for each check in findings.SYSTEM_CHECKS."""
    import findings
    judged = {"type": "object", "properties": {"check": {"type": "string", "enum": list(findings.SYSTEM_CHECKS)}, "looked_at": {"type": "string"},
                                                "found": {"type": "array", "items": {"type": "string"}}}, "required": ["check", "looked_at", "found"]}
    shape = _shape()
    shape["properties"]["judged"] = {"type": "array", "items": judged}
    shape["required"].append("judged")
    return shape


def read_system(target, path, session, story=None, stop=lambda: ""):
    """One reader over the whole ledger: every finding, the script results, the screens, docs/SYSTEM-MAP.md and docs/PRODUCT.md when the repo has them,
    and a result for the map, the outcome and each cut check it is named for. Its findings and results are saved and the system step recorded;
    a reader that fails, or leaves a check out, raises Refused and records nothing."""
    import findings
    from lib import agent_loop, model, standard
    if stop():
        return
    led = findings.load(path)
    root = Path(target)
    rows = findings.script_rows(led)
    refs = Path(findings.ROOT, "skills/audit/references")
    docs = "".join(f"\n\n## {name}\n{(root / name).read_text(encoding='utf-8')}" for name in ("docs/SYSTEM-MAP.md", "docs/PRODUCT.md") if (root / name).exists())
    prompt = (f"You are judging {target} as a whole, and no single file shows what you look for: a fault between parts, a journey that breaks, a feature no other part reaches, "
              "a map that no longer matches the code. Make no edits. Verify each finding against the code before you report it.\n\n"
              f"{standard.text('audit')}\n\nFindings so far:\n" + "\n".join(f"{f['id']}: {f['defect']} | where {', '.join(f['where'])}" for f in led["findings"])
              + "\n\nScript results:\n" + "\n".join(rows[:findings.SYSTEM_ROWS]) + (f"\n... {len(rows) - findings.SYSTEM_ROWS} more rows" if len(rows) > findings.SYSTEM_ROWS else "")
              + f"\n\nScreens:\n{findings._screens_text(led['screens'])}{docs}\n\n"
              f"Give each check one result in `judged`, naming what you looked at and what you found (`found` [] when nothing). The checks: the map, "
              f"its faults against the code, and the outcome, the live figure against the goal in docs/PRODUCT.md, both as {refs / 'system.md'} says; "
              f"and each of {', '.join(findings.READER_CHECKS)}, as {refs / 'cut.md'} says. Reply in the schema: each new finding, `unread` [], and `judged`.")
    try:
        reply = _note(model.run_cli(prompt, str(target), allowed_tools=agent_loop.READER_TOOLS, max_turns=60, timeout=900, model="sonnet", schema=_system_shape()))
    except (model.ModelError, OSError, subprocess.SubprocessError) as exc:
        reply = {"error": f"the system reader failed: {exc}"}
    if limit:
        return  # the system step stays due, and the story waits for the limit
    if "error" not in reply:
        agent_loop.log_round(f"story-{story}" if story else f"audit-{session}", 1, "sonnet", reply, kind="audit", audit=True)
    got = reply.get("structured")
    if why := reply.get("error") or (f"the system reader exited {reply['code']}" if reply.get("code") else "") or (
            "" if isinstance(got, dict) and isinstance(got.get("findings"), list) and isinstance(got.get("judged"), list)
            else "the system reader's reply was not the findings and results shape"):
        raise Refused(why)
    judged = findings.judged_record(got["judged"])  # refused before anything is saved
    try:
        _keep_findings(path, got["findings"], judged)
    except (findings.Refused, OSError, TypeError, KeyError) as exc:
        raise Refused(f"the system reader's findings were not saved: {exc}") from exc
    _record(path, session, "system")


def _plan_shape():
    """The JSON the grouping reader's reply must fit: one group for each root cause, and the open stories that already hold a finding."""
    import findings
    text, num = {"type": "string"}, {"type": "array", "items": {"type": "string"}}
    group = {"type": "object", "properties": {k: num if k == "ids" else {"type": "string", "enum": list(findings.SCALE)} if k == "priority" else text for k in findings.PLAN_KEYS}, "required": list(findings.PLAN_KEYS)}
    held = {"type": "object", "properties": {"id": text, "story": {"type": "integer"}}, "required": ["id", "story"]}
    return {"type": "object", "properties": {"groups": {"type": "array", "items": group}, "covered": {"type": "array", "items": held}},
            "required": ["groups", "covered"]}


def _group_reader(target, led, open_stories):
    """One reader over the findings left to file and the open stories: their filing plan, and the findings an open story already holds."""
    import findings
    from lib import agent_loop, model
    left = [f for f in led["findings"] if findings._confirmed(f) and not f["issue"] and not f.get("reason")]
    prompt = ("You are planning the stories of one audit. Make no edits. Group the findings below by root cause, one group for each, giving each group "
              f"{', '.join(findings.PLAN_KEYS)}: ids are finding ids, priority is P0, P1 or P2. Never put findings with different gates in one group. "
              "A finding an open story below already covers goes in `covered` with that story's number, and in no group.\n\nFindings:\n"
              + "\n".join(f"{f['id']} [gate {findings._kind(f) or 'none given'}]: {f['defect']} | where {', '.join(f['where'])} | fix {f['fix']}" for f in left)
              + "\n\nOpen stories:\n" + "\n".join(f"#{i['number']} {i['title']}: {' '.join((i.get('body') or '').split())[:300]}" for i in open_stories))
    try:
        reply = _note(model.run_cli(prompt, str(target), allowed_tools=agent_loop.READER_TOOLS, max_turns=30, timeout=900, model="sonnet", schema=_plan_shape()))
    except (model.ModelError, OSError, subprocess.SubprocessError) as exc:
        raise Refused(f"the grouping reader failed: {exc}") from exc
    got = reply.get("structured")
    if reply.get("error") or reply.get("code") or not (isinstance(got, dict) and isinstance(got.get("groups"), list) and isinstance(got.get("covered"), list)):
        raise Refused("the grouping reader's reply was not the plan shape. Fix: run the audit command again")
    return got


def file_findings(target, path, session, story=None):
    """File what the audit confirmed, once the steps before filing ran: under the audit story's own epic, else one made here and saved first.
    A security finding in a public repo is set aside before the grouping reader starts. That reader sees the open stories and groups the
    rest, and the plan step is recorded on a route that has one. A finding an open story holds keeps its number, a group that needs the
    owner is filed held in Backlog, and the file step is recorded once no story is refused. Refused with the stories' reasons otherwise."""
    import findings
    with failure_log.locked(Path(path)):
        led = findings.load(path)
        if _due_step(led) not in ("plan", "file"):
            return
        epic = findings.audit_epic(path, led, story)
        repo = findings._slug(target)[1]
        findings.withhold(led, repo)
        findings.save(path, led)
    covered, groups = [], []
    if _due_step(led) == "plan":
        from lib import open_issues
        stories = open_issues.fetch(repo) or []
        got = _group_reader(target, led, stories)
        groups = got["groups"]
        covered = [c for c in got["covered"] if c["story"] in {i["number"] for i in stories}]
    with failure_log.locked(Path(path)):
        led = findings.load(path)
        if _due_step(led) == "plan":
            try:
                findings.plan_record(led, session, groups)
            except findings.Refused as exc:  # the audit still ends: each job files as its own story
                print(f"plan refused, filing by job: {exc}")
                findings.plan_record(led, session, [])
        for c in covered:
            findings.file_issue(led, session, c["id"], c["story"])
        findings.save(path, led)
        findings.stories(path, led, session, epic)
        findings._record_step(led, session, "file")
        findings.save(path, led)


def _whole(target, path, session, story, stop):
    """The whole-target route's steps after verify, each when it is the step due: the checkers first, so one that failed earlier is tried again before any step is looked up, then cut, screens, the system reader, and a fresh checker over what it found."""
    import findings
    verify(target, path, session, story, stop)
    if _due_step(findings.load(path)) == "cut":
        _record(path, session, "cut", _cut_results(target))
    if _due_step(led := findings.load(path)) == "screens":
        _record(path, session, "screens", findings._screens_record(led))
    if _due_step(findings.load(path)) == "system":
        read_system(target, path, session, story, stop)
    verify(target, path, session, story, stop)


def run(target, session, story=None, route="whole", stop=lambda: "", everything=False):
    """Read TARGET's pending files into its ledger and return (ledger path, ledger, {file: why} left pending). A finished ledger is set aside and a new one starts; an open one of another session is refused.
    `everything` empties the file lines first, once for each audit, so every tracked file is read and a run after a stop reads only what the first left.
    The map and outcome steps are recorded first on the route that owes them, the read step once no file is pending; then the verify step runs its checkers (see verify) and the whole-target route goes on to _whole."""
    import findings
    if not session:
        raise Refused("no session id given. Fix: pass --session with the chat's own session id")
    limit.clear()
    stop = lambda own=stop: own() or limit.get("reason", "")  # a reply that names a usage limit stops every later reader and checker
    try:
        path = findings.ledger_path(target)
        with failure_log.locked(path):
            led = findings.load(path) if path.exists() else {}
            if led and "report" not in led["steps"] and led["coordinator"] != session:
                raise Refused(f"{path} is held by session {led['coordinator']!r}, not {session!r}. Fix: run it from that session, or finish that audit first")
            fresh = not led or "report" in led["steps"]
            read_done = not fresh and "read" in led["steps"]  # a record that holds the read step reads no file again
            emptied = everything and not read_done and (fresh or not led.get("everything"))
            if emptied:
                audit_ledger.write_ledger(target, {})
            batches = [] if read_done else [files for files, _ in audit_ledger.batches(target, READ_LINES)]
            if fresh:
                led = findings.start(str(path), str(target), session, [f"b{i}" for i in range(1, len(batches) + 1)] or ["b1"], route)
            if emptied:
                led["everything"] = True
                findings.save(path, led)
        for step in ("map", "outcome"):
            _record(path, session, step)
        left = read_files(target, str(path), session, batches, story, stop)
        with failure_log.locked(path):
            led = findings.load(path)
            if not audit_ledger.pending(target) and _due_step(led) == "read":
                findings._record_step(led, session, "read")
                findings.save(path, led)
        if "read" in led["steps"]:
            verify(target, path, session, story, stop)
            if findings.load(path)["route"] == "whole":
                _whole(target, path, session, story, stop)
    except findings.Refused as exc:
        raise Refused(str(exc)) from exc
    except GitError as exc:
        raise Refused(f"{exc}. Fix: make {target} a readable git repo with a commit") from exc
    return path, findings.load(path), left


def main(argv):
    everything = "--all" in argv
    args = [a for a in argv[1:] if a != "--all"]
    if len(args) < 2 or args[0] != "run":
        print(__doc__.strip())
        return 2
    opts = dict(zip(args[2::2], args[3::2]))
    try:
        if opts.get("--focus", "") not in ("", *FOCUS):
            raise Refused(f"focus {opts['--focus']!r} is not one of {', '.join(FOCUS)}. Fix: pass --focus with one of them, or none")
        path, led, left = run(args[1], opts.get("--session", ""), opts.get("--story"), FOCUS.get(opts.get("--focus", ""), "whole"), everything=everything)
    except Refused as exc:
        print(f"REFUSED: {exc}")
        return 1
    for file, why in left.items():
        print(f"unread: {file}: {why}")
    for item in led.get("unsaved", []):
        print(f"unsaved: {item['reason']}: {item['finding']}")
    unjudged = [f["id"] for f in led["findings"] if not f.get("verdict")]
    if unjudged:
        print(f"unjudged: {', '.join(unjudged)}. Run again to check them")
    gated = [f"{f['id']} {f['verdict']['gate']}" for f in led["findings"] if (f.get("verdict") or {}).get("gate") in ("owner", "security")]
    if gated:
        print(f"gated: {', '.join(gated)}, filed held for the owner, or kept in the local record when they are security findings in a public repo")
    print(f"{len(led['findings'])} findings in the ledger, {len(left)} files still pending")
    if not left and not unjudged:
        import findings
        try:
            file_findings(args[1], path, opts.get("--session", ""), opts.get("--story"))
        except (Refused, findings.Refused) as exc:
            print(f"REFUSED: {exc}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
