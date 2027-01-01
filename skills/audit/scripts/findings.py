#!/usr/bin/env python3
"""The findings ledger of a chunked audit: every chunk writes here, and one coordinator files and reports.

Usage:
    findings.py LEDGER start --target T --coordinator S --chunks a,b,c [--route whole]   # route: whole (no focus), security, cut or screens
        # a whole-target start over more than CHUNK_FILE_LIMIT tracked files is refused with one chunk
    findings.py LEDGER add --chunk C --lens L --priority P1 --where file:line --defect TEXT --evidence TEXT --fix TEXT [--rule KEY] [--job NAME] [--author S] [--red FILE::test] [--kind strategic]
    findings.py LEDGER add --chunk C --from FILE.json      # a list of objects with the same fields
    findings.py LEDGER done --chunk C
    findings.py LEDGER step --session S --step map|read|verify|cut|screens|system|file|report   # record a step, in order; verify only once every finding has a verdict; report --full records report itself
    findings.py LEDGER step --session S --step cut --from FILE.json   # the cut pass (whole and cut routes): {check: [what it found]} for every check in CUT_CHECKS, [] for nothing found
    findings.py LEDGER step --session S --step screens   # the screens step (whole and screens routes): runs the app, prints its table of what is wrong, records it
    findings.py LEDGER plan --session S --from FILE.json   # record the roles' filing plan: a list of groups, each
        # {ids: [F1, F2], title, candidates, options, recommendation, priority, priority_reason, measure[, question, answer]};
        # a later pass over the same ledger calls plan again with its new findings' groups, which are added
    findings.py LEDGER verdict --session S --id F3 --reader R --status confirmed|unproven|rejected
        [--priority P1] [--blocker TEXT] [--evidence TEXT]   # a confirmed verdict gets its gate: owner, security or none
    findings.py LEDGER file --session S --id F3 --issue 812     # or --reason TEXT, why a confirmed finding has no story
    findings.py LEDGER verdicts --from FILE --claims DIR --session S   # lines `ID | status | P | what I ran | fix`, claims DIR/ID.txt
    findings.py LEDGER stories --epic N --session S [--dry-run] [--design FILE.json]
        # file each confirmed finding as a story; --design is a JSON list of rows with the keys
        # label (keep|merge|delete), what, files, evidence, loses, replaces and an optional title; a keep row needs only label
    findings.py LEDGER report --full --session S [--target TARGET]
        # the report for every route, from the ledger; closes the audit once no file is unread

LEDGER's path, ids, scale and coordinator rules are SKILL.md's "A chunked audit". Only the
coordinator named at start runs verdict, file, verdicts, stories and report, and a finding is added at any
point. Filing and the report merge duplicates and rules broken in more than one chunk first. A test cut
names its kept test in `--red`, and its confirming verdict needs that test failing in the evidence. The
whole-target route's outcome step adds `--kind strategic`, a finding that the target misses its own purpose;
its evidence must cite a figure read from the target, the live result and the gap to docs/PRODUCT.md's goal,
or `add` refuses it. The whole-target route's plan step, right after the cut pass, runs one fresh read-roles
agent over the confirmed findings and docs/PRODUCT.md, with no chat history; `plan_record`
stores their filing plan, grouping by root cause, which `group` and `stories` file from. A group's open question
gets its recommended answer applied and named in the story as `Open question:`, with no question put to the owner.
Filing (`stories`, `file`) and `report --full` refuse until the ledger's steps hold every step of its route before them, so the
whole-target route cannot file before its cut pass, or its plan. `report --full` prints the steps line first and exits 1 while a file is unread.

For reading in waves (the `read` step): `audit.py run TARGET --session S`, which adds each reader's findings to this ledger, marks their files read, then runs the verify step: a fresh checker per file judges each finding that has no verdict (audit.py's `verify`).

For verification (in the `read` step): `audit_ledger.py <target> --check-claim FILE --claim TEXT`
before readers start, `findings.py LEDGER verdicts --from FILE --claims DIR --session S` and
`findings.py LEDGER file --session S --id F3 --issue 812` to file. `audit_ledger.py <target> --reject FILE --claim TEXT`
remembers a claim `verdicts` did not.

Exit 1 on a refusal, with the reason. Tests: python3 -m unittest test_findings
"""
import collections
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import audit
import audit_ledger
import failure_log  # on the path audit.py adds
import saved_state
from _fleet import BACKLOG_SKILL, tracked

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))  # lib loads by path: findings.py is shared, so no caller has it on the path
SCALE = ("P0", "P1", "P2")
SUB_ISSUE_LIMIT = 100  # GitHub refuses the 101st sub-issue of one epic
CHUNK_FILE_LIMIT = 300  # a whole-target audit over more tracked files than this starts in chunks, so one chat does not hold them all
VERDICTS = ("confirmed", "unproven", "rejected")
TEST_CUT = "test necessity"  # the one lens whose finding names a kept test in `red`, and whose confirmation needs that test failing
FIELDS = ("lens", "priority", "where", "defect", "evidence", "fix")
LENSES = {
    "autonomy and user flow": r"autonomy|user flow",
    "self-containment": r"self-contain",
    "accuracy": r"accura",
    "one home per concept": r"one home",
    "over-engineering and unused parts": r"over-engineer|unused",
    "cost in use": r"cost in use|cost to",
    "voice": r"voice",
    "documentation coverage": r"documentation|doc coverage",
    "functionality gaps": r"gap",
    "portability and sharing": r"portab|sharing|shareable",
    "test necessity": r"test necessity",
    "leftovers": r"leftover|old version",
    "script candidates": r"script candidate",
}
# the lenses whose confirmed findings are cuts
CUT_CHECKS = ("usage", "history", "same job twice", "test mass", "leftover scan", "dead code", "over-engineering")  # references/cut.md
SCRIPT_CHECKS = ("test mass", "leftover scan")  # the two sweep.py and cut_measure.py make; the system reader answers the rest
READER_CHECKS = tuple(c for c in CUT_CHECKS if c not in SCRIPT_CHECKS)
SYSTEM_CHECKS = ("map", "outcome", *READER_CHECKS)  # each one answered in the system reader's `judged` reply
SYSTEM_ROWS = 400  # the most script rows the system reader is given, the rest are counted
CUT_LENSES = ("over-engineering and unused parts", "test necessity", "leftovers")
# a confirmed finding's gate: a leaked secret is security; a cut, a deletion or a visible screen change is the owner's call
GATE_SECURITY = re.compile(r"secret|credential|password|api key|leak", re.I)
GATE_OWNER = re.compile(r"delet|remov|drop|screen|visible", re.I)
KINDS = ("strategic",)  # a finding's kind beyond its lens; strategic is the outcome step's own
# a strategic finding's evidence cites a figure read from the target: a number, with or without a decimal or percent
FIGURE = re.compile(r"\d")
# shortcut: a flagged test area is a file of 300+ lines where a fifth of the lines repeat; tune once audits show the cut
AREA_LINES, AREA_REPEAT = 300, 5
# a test cut's fix names each duplicate FILE::test or FILE::Class::test, then the test kept for it
TEST_ID = r"[\w./-]+\.(?:py|js|mjs)::[\w:]+"  # a test in any test file the repo has
CUT = re.compile(f"({TEST_ID}).*?({TEST_ID})", re.S)
# a test cut's red field: the kept test, FILE::test or FILE::Class::test
KEPT_TEST = re.compile(TEST_ID)
# a where entry's function, when the verifier wrote FILE:LINE::FUNCTION
FUNC = re.compile(r"::([\w.]+)")
# a figure written as saved or removed lines in a finding's fix or evidence, for the story's Size
LINES_SAVED = re.compile(r"(?:(?:saves?|saved|removes?|removed|cuts?|deletes?|deleted)\s+(?:about\s+)?(\d+)\s*lines?\b|"
                         r"(\d+)\s*lines?\s+(?:saved|removed|cut|deleted)\b)", re.I)
FINDING_HEAD = ["| Lens | Priority | Id | Where | Defect | Evidence | Fix | Issue |", "|---|---|---|---|---|---|---|---|"]
# the five parts the report's Architecture section must hold, named in docs/SYSTEM-MAP.md
ARCHITECTURE_PARTS = ("Today", "Existing candidates", "Options", "Recommendation", "Measure")
# a file name with a known extension, as a finding's fix writes it
FILE_NAME = re.compile(r"[a-zA-Z_][\w\-./]*\.(?:py|md|json|txt|js|ts|jsx|tsx|css|html|xml|yaml|yml|"
                       r"sh|bash|rb|go|rs|java|cpp|c|h|hpp)(?![\w-])")


class Refused(Exception):
    pass


def load(path):
    p = Path(path)
    if not p.exists():
        raise Refused(f"no ledger at {path}. Fix: run start first")
    led = saved_state.read(p)  # an unreadable ledger under the home is set aside first
    if not led:
        raise Refused(f"the ledger at {path} cannot be read. Fix: run start first")
    if "steps" not in led:  # a record from before the steps were kept is a finished audit of the whole target, so start keeps it and a new audit begins
        led.update(route="whole", steps=["report"])
    return led


def save(path, led):
    """Writes the ledger. main holds the ledger's lock for each command, so a save is never a second writer's."""
    if not saved_state.write(Path(path), led):
        raise Refused(f"{path} came from a newer version. Fix: update OliverCode, then save again")


def ledger_path(target):
    """The one ledger of TARGET's audits, outside the repo: audits/OWNER__REPO/AUDIT-FINDINGS.json in the OliverCode home."""
    return failure_log.home() / "audits" / _slug(target)[1].replace("/", "__") / "AUDIT-FINDINGS.json"


def start(path, target, coordinator, chunks, route="whole"):
    if not target:
        raise Refused("no target named. Fix: pass --target with the repo to audit")
    if Path(path).exists():
        if "report" not in load(path).get("steps", []):
            raise Refused(f"{path} already holds an audit. Fix: every chunk adds to that ledger")
        Path(path).rename(Path(path).with_name(f"AUDIT-FINDINGS-{time.strftime('%Y-%m-%d-%H%M%S')}.json"))  # a finished audit is kept, and the epic is measured from it
    if not chunks:
        raise Refused("no chunks named. Fix: pass --chunks a,b,c")
    if route not in audit.ROUTES:
        raise Refused(f"route {route!r} is not one of {', '.join(audit.ROUTES)}. Fix: pass --route with one of them")
    files = len(audit_ledger.pending(target))
    if route == "whole" and len(chunks) == 1 and files > CHUNK_FILE_LIMIT:
        raise Refused(f"{target} has {files} files left to read, over the {CHUNK_FILE_LIMIT} limit for one chunk. "
                      "Fix: split the whole-target audit, pass --chunks a,b,c")
    led = {"target": target, "coordinator": coordinator, "route": route, "steps": [], "next": 1,
           "chunks": {c: {"done": False} for c in chunks}, "findings": [], "merged": {}, "audit": uuid.uuid4().hex[:12]}
    save(path, led)
    return led


def _owner(led, session):
    if session != led["coordinator"]:
        raise Refused(f"session {session!r} is not the coordinator {led['coordinator']!r}. Fix: hand this step to the coordinator")


def _audit(call, *args):
    """Runs one of audit.py's driver calls, its refusal raised as this module's."""
    try:
        return call(*args)
    except audit.Refused as e:
        raise Refused(str(e)) from e


def _driven(led, before):
    """Refused until the ledger records every step of its route before BEFORE, the cut pass included on the whole-target route."""
    _audit(audit.require, led.get("steps", []), before, led.get("route", "whole"))


def _target_lines(target):
    """The line total of the target's tracked files."""
    return sum(audit_ledger.line_count(target, p) for p in tracked(target))


def _saved(f):
    """The lines a finding's fix or evidence says it saves, 0 when it names none."""
    m = LINES_SAVED.search(f["fix"]) or LINES_SAVED.search(f["evidence"])
    return int(m.group(1) or m.group(2)) if m else 0


def _cut_record(path):
    """The cut pass's record from PATH, a JSON object naming each of CUT_CHECKS with the list of what it found,
    where an empty list is a result: the check ran and found nothing."""
    try:
        rec = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Refused(f"cannot read the cut record {path}: {e}. Fix: pass --from FILE.json naming each check ({', '.join(CUT_CHECKS)})") from e
    lack = [c for c in CUT_CHECKS if not isinstance(rec, dict) or not isinstance(rec.get(c), list)]
    if lack:
        raise Refused(f"the cut record has no result for {', '.join(lack)}. Fix: add each as a list of what it found, "
                      "[] when nothing was found, and run step --step cut --from FILE.json again")
    return {c: rec[c] for c in CUT_CHECKS}


def script_rows(led):
    """The rows the cut pass's scripts found, the ones the system reader is given up to SYSTEM_ROWS of."""
    return [r for c in SCRIPT_CHECKS for r in led.get("cut_checks", {}).get(c, [])]


def judged_record(reply):
    """The system reader's `judged` reply as {check: {looked_at, found}}. Refused naming each check it leaves out, before anything is saved."""
    got = {j["check"]: {"looked_at": j["looked_at"], "found": j["found"]} for j in reply}
    lack = [c for c in SYSTEM_CHECKS if c not in got]
    if lack:
        raise Refused(f"the system reader has no result for {', '.join(lack)}. Fix: run the audit command again, so every check is answered")
    return got


def judge(led, judged):
    """Keeps the system reader's results: each check under led's `judged`, and the cut checks no script made in `cut_checks`."""
    led["judged"] = judged
    led["cut_checks"].update({c: judged[c]["found"] for c in READER_CHECKS})


def _screens_record(led):
    """Runs the screens step on the ledger's target, prints its table before anything is filed and returns the record. The stories' Controls and Screens lines come from the repo's issues."""
    _driven(led, "screens")
    import screens  # noqa: PLC0415  it loads the app runner, which only this step needs
    target = led["target"]
    bodies = []
    if screens.app_command(target):
        repo = _slug(target)[1]
        bodies = [x["body"] or "" for x in _issues(repo, "body")]
    record = screens.audit(target, bodies)
    print(screens.table(record))
    return record


def _record_step(led, session, step, record=None):
    """Records STEP as the ledger's next step, and mirrors it into the session's driver when that driver is due it.
    The cut pass records the target's line count first, the start the report compares against, and its checks' results (RECORD); the screens step records its own.
    The system step records itself only through audit.py run, after its reader."""
    done = led.setdefault("steps", [])
    due_step = next((s for s in audit.route_steps(led.get("route", "whole"), done) if s not in done), None)
    if step != due_step:
        raise Refused(f"step {step!r} is out of order. Fix: run {due_step or 'nothing more, every step ran'} first")
    if step == "read" and (left := audit_ledger.pending(led["target"])):
        raise Refused(f"step 'read' is refused while {len(left)} file(s) are pending: {', '.join(left[:5])}. Fix: run audit.py run TARGET --session S until none is pending, then record the step")
    if step == "verify":
        _judged(led, "the verify step judges each one: run audit.py run TARGET --session S")
    if step == "cut":
        led["cut_checks"] = record
        led["start_lines"] = _target_lines(led["target"])
    if step == "screens":
        led["screens"] = record
    done.append(step)
    if _audit(audit.due, session) == step:
        _audit(audit.mark, session, step)


def _find(led, fid):
    row = next((f for f in led["findings"] if f["id"] == led["merged"].get(fid, fid)), None)
    if row is None:
        raise Refused(f"no finding {fid}")
    return row


def _epic_number(epic):
    if not str(epic).isdigit():
        raise Refused(f"epic {epic!r} is not an issue number. Fix: pass --epic N")


def _judged(led, fix):
    unjudged = [f["id"] for f in led["findings"] if not f.get("verdict")]
    if unjudged:
        raise Refused(f"findings with no verdict: {', '.join(unjudged)}. Fix: {fix}")


# a plan group: the finding ids of one root cause, with its story title, existing candidates, options with a
# recommendation, a priority with its reason and a measure; question and answer are set only for an open question
PLAN_KEYS = ("ids", "title", "candidates", "options", "recommendation", "priority", "priority_reason", "measure")


def plan_record(led, session, groups):
    """Stores the read-roles agent's filing plan and records the plan step: each of
    GROUPS holds one root cause's finding ids and the fields in PLAN_KEYS. `group` files by these groups, falling
    back to one story per job for a finding no group names. A later pass over the same ledger adds its groups to the
    recorded plan, refusing a finding an earlier group names, and does not record the step twice."""
    _owner(led, session)
    known = {f["id"]: f for f in led["findings"]}
    held = {fid for g in (led.get("plan") or {}).get("groups", []) for fid in g["ids"]}
    for i, g in enumerate(groups):
        if lack := [k for k in PLAN_KEYS if not g.get(k)]:
            raise Refused(f"plan group {i} lacks {', '.join(lack)}. Fix: give each group {', '.join(PLAN_KEYS)}")
        if g["priority"] not in SCALE:
            raise Refused(f"plan group {i} priority {g['priority']!r} is off the scale. Fix: use P0, P1 or P2")
        unknown = [fid for fid in g["ids"] if fid not in known]
        if unknown:
            raise Refused(f"plan group {i} names {', '.join(unknown)}, no finding by that id. Fix: use ids from the ledger")
        if len({_kind(known[fid]) for fid in g["ids"]}) > 1:
            raise Refused(f"plan group {i} mixes gates. Fix: put the findings that need the owner in a group of their own")
        again = [fid for fid in g["ids"] if fid in held]
        if again:
            raise Refused(f"plan group {i} names {', '.join(again)}, which a recorded group already names. Fix: name each finding in one group only")
        held.update(g["ids"])
    if "plan" in led.get("steps", []):
        led["plan"]["groups"].extend(groups)
    else:
        _record_step(led, session, "plan")  # refused, with the plan unchanged, while the cut pass is unrecorded
        led["plan"] = {"groups": groups}
    return len(groups)


def add(led, chunk, item):
    if chunk not in led["chunks"]:
        raise Refused(f"unknown chunk {chunk!r}. Fix: use one of {', '.join(led['chunks'])}")
    if led["chunks"][chunk]["done"]:
        raise Refused(f"chunk {chunk!r} already ran done. Fix: add its late findings before done, or in a chunk still reading")
    missing = [f for f in FIELDS if not str(item.get(f) or "").strip()]
    if missing:
        raise Refused(f"finding lacks {', '.join(missing)}. Fix: give every field in the one schema")
    if item["priority"] not in (*SCALE, "-"):  # a dash is an unproven line's priority, and verdict clears it
        raise Refused(f"priority {item['priority']!r} is off the scale. Fix: use P0, P1 or P2, or - for an unproven line")
    lens = item["lens"].strip()
    if lens.lower() not in LENSES:
        raise Refused(f"unknown lens {lens!r}. Fix: use one of {', '.join(LENSES)}")
    test = lens.lower() == TEST_CUT
    red = (item.get("red") or "").strip() if test else ""  # only a test cut names a kept test
    if test and not KEPT_TEST.fullmatch(red):
        raise Refused("a test cut names its kept test. Fix: pass --red FILE::test, the test that must fail with the guarded code removed")
    kind = (item.get("kind") or "").strip().lower()
    if kind and kind not in KINDS:
        raise Refused(f"unknown kind {kind!r}. Fix: use one of {', '.join(KINDS)}")
    if kind == "strategic" and not FIGURE.search(item["evidence"]):
        raise Refused("a strategic finding cites a figure read from the target. "
                      "Fix: pass --evidence with the live figure and the gap to docs/PRODUCT.md's goal")
    where = item["where"] if isinstance(item["where"], list) else [item["where"]]
    if audit_ledger.earlier_rejection(led["target"], _path(where[0]), item.get("claim") or item["defect"]):
        return None  # a claim a fresh reader refuted, on a file unchanged since, is left out, not filed again
    fid = f"F{led['next']}"
    led["next"] += 1
    row = {"id": fid, "chunks": [chunk], "lens": lens.lower(), "priority": item["priority"], "where": where,
           "defect": item["defect"].strip(), "evidence": item["evidence"].strip(), "fix": item["fix"].strip(),
           "rule": (item.get("rule") or "").strip(), "author": (item.get("author") or "").strip(),
           "claim": (item.get("claim") or "").strip(), "job": (item.get("job") or "").strip(), "red": red,
           "kind": kind, "issue": None, "verdict": None}
    led["findings"].append(row)
    return fid


def done(led, chunk):
    if chunk not in led["chunks"]:
        raise Refused(f"unknown chunk {chunk!r}")
    led["chunks"][chunk]["done"] = True


def _norm(text):
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _join(keep, other):
    """The text of two findings, each part once, so a merge loses neither defect or fix."""
    parts = [t.strip() for t in (keep, other) if t.strip()]
    return "; ".join(p for i, p in enumerate(parts) if _norm(p) not in [_norm(q) for q in parts[:i]])


def _kind(row):
    """The gate a finding is filed under: "none" files ready, "security" may be withheld, "owner" and "" (no gate answer, an older
    record) are held for the owner. An unjudged finding has "" too."""
    return (row.get("verdict") or {}).get("gate", "")


def _confirmed(row):
    return (row["verdict"] or {}).get("status") == "confirmed"


def _sealed(row):
    """A finding already filed or dropped: a later one never joins it, so it keeps its story or its drop."""
    return bool(row["issue"] or row.get("reason") or (row["verdict"] or {}).get("status") == "rejected")


def _location(where):
    """The first token of a where entry that names a file, or None: a command or a bare phrase is no location."""
    return next((t for t in (w.strip(",;()\"'") for w in where.split()) if FILE_NAME.match(t)), None)


def _absorb(keep, other, led):
    judged = [r for r in (keep, other) if _confirmed(r)]  # a confirmed priority outranks an unjudged one
    keep["priority"] = min((r["priority"] for r in judged or (keep, other) if r["priority"] in SCALE), default=None)
    if judged:
        keep["verdict"] = judged[0]["verdict"]
    for field in ("defect", "evidence", "fix"):
        keep[field] = _join(keep[field], other[field])
    keep["rule"] = keep["rule"] or other["rule"]
    keep["red"] = " ".join(dict.fromkeys(f"{keep.get('red', '')} {other.get('red', '')}".split()))  # every kept test still needs its check
    keep["job"] = keep.get("job") or other.get("job", "")
    keep["chunks"] = sorted(set(keep["chunks"]) | set(other["chunks"]))
    keep["where"] = keep["where"] + [w for w in other["where"] if w not in keep["where"]]
    led["merged"][other["id"]] = keep["id"]


def _merge(led, session):
    """Merge duplicates across chunks, then join the breaks of one rule in different chunks into one finding. Filing and
    the report run it first, so a finding added at any point is merged before it is filed or reported."""
    _owner(led, session)
    kept = []
    by_key = {}
    for f in led["findings"]:
        if _sealed(f):
            kept.append(f)
            continue
        places = [loc for loc in map(_location, f["where"]) if loc]
        keys = [("defect", _norm(f["defect"]))] + [("where", f["lens"], w) for w in places]
        if f["rule"]:
            keys.append(("rule", _norm(f["rule"])))
        gate = (_kind(f) or "none", f["lens"] == TEST_CUT)  # an unjudged finding joins an ungated one; a test cut merges only with test cuts
        keys = [(gate, *k) for k in keys]  # findings with different gates never merge
        target = next((by_key[k] for k in keys if k in by_key), None)
        if target is None:
            kept.append(f)
            target = f
        else:
            _absorb(target, f, led)
        for k in keys + [(gate, "where", target["lens"], loc) for loc in map(_location, target["where"]) if loc]:
            by_key.setdefault(k, target)
    led["findings"] = kept


def _gate_of(row):
    """The gate a confirmed finding needs before it is filed: security for a leaked secret, owner for a cut, a deletion or a
    visible screen change, else none."""
    text = f"{row['defect']} {row['fix']}"
    if GATE_SECURITY.search(text):
        return "security"
    return "owner" if row["lens"] in CUT_LENSES or GATE_OWNER.search(text) else "none"


def verdict(led, session, fid, reader, status, priority="", blocker="", evidence=""):
    """A reader who did not write the finding tries to refute it. Confirmed takes a priority and gets its gate, unproven names
    its blocker and carries no priority, rejected leaves the board and the report. An unproven verdict leaves a confirmed one.
    A test cut whose kept test never showed failing is unproven, and its blocker names the run that is missing."""
    _owner(led, session)
    row = _find(led, fid)
    if not reader.strip() or reader in row["chunks"] or reader == row.get("author"):
        raise Refused(f"reader {reader!r} wrote or has not been named for {row['id']}. Fix: a fresh reader who did not write it gives the verdict")
    if status not in VERDICTS:
        raise Refused(f"status {status!r} is not a verdict. Fix: use confirmed, unproven or rejected")
    if status == "confirmed":
        if priority not in SCALE:
            raise Refused("a confirmed finding takes its priority here. Fix: pass --priority P0, P1 or P2")
        proof = _join(row["evidence"], evidence)
        reds = row.get("red", "").split() if row["lens"] == TEST_CUT else []  # a ledger from before the red field has none
        if reds and (not all(t in proof for t in reds) or not re.search(r"\bfail", proof, re.I)):
            status, priority = "unproven", None
            blocker = f"no failing run: remove the guarded line, run {', '.join(reds)} and pass its failure as evidence"
    if status == "unproven" and not blocker.strip():
        raise Refused("an unproven finding names its blocker. Fix: pass --blocker with what stopped the proof")
    if status == "unproven" and _confirmed(row):  # a reader who could not prove it has not refuted it
        return row["id"]
    if status == "confirmed":
        row["priority"], row["evidence"] = priority, proof
    else:
        row["priority"] = None
    row["verdict"] = {"status": status, "reader": reader, "blocker": blocker.strip(),
                      "gate": _gate_of(row) if status == "confirmed" else ""}
    return row["id"]


def file_issue(led, session, fid, issue, reason=""):
    """Records the story that holds a confirmed finding, or the reason it is dropped."""
    _driven(led, "file")
    _merge(led, session)
    row = _find(led, fid)
    fid = row["id"]
    if not _confirmed(row):
        raise Refused(f"{fid} is not confirmed. Fix: a fresh reader gives it a verdict first, and only a confirmed finding is filed")
    if reason.strip():
        row["reason"] = reason.strip()
        return fid
    number = str(issue).lstrip("#")
    if not number.isdigit() or int(number) == 0:
        raise Refused(f"issue {issue!r} is not an issue number. Fix: pass --issue 812")
    row["issue"] = int(number)
    return fid


def _cell(text):
    """One table cell: pipes escaped and the text on one line."""
    return " ".join(str(text).replace("|", "\\|").split())


def run(args, cwd=None, input=None, env=None):
    """Every command this module starts goes through here, so a test can answer gh and the gates without a network."""
    return subprocess.run(args, cwd=cwd, input=input, capture_output=True, text=True, env=env)


def _path(where):
    return where.partition("::")[0].rsplit(":", 1)[0]


def _config(target):
    """A target's backlog config file and its contents, {} when there is no file. A worktree with none reads the main checkout's."""
    from lib import local_config
    config = Path(target) / "docs" / "backlog-config.json"
    if not config.exists():
        config = local_config.main_checkout_config(target) or config
    return config, json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}


def _slug(target):
    """The config file and the repo slug of a target."""
    config, cfg = _config(target)
    if not config.exists():
        raise Refused(f"no backlog config at {config}. Fix: set the ledger's target to a repo with docs/backlog-config.json")
    return config, f"{cfg['repoOwner']}/{cfg['repoName']}"


def _gh(failure, *args, fix="check gh auth, then run again"):
    from lib import gh_budget  # noqa: PLC0415  findings.py is shared, so the module loads by path
    r = gh_budget.run(list(args))
    if r.returncode != 0:
        raise Refused(f"{failure}: {r.stderr.strip()}. Fix: {fix}")
    return r.stdout


def _issues(repo, fields):
    """Every issue of a repo, open and closed, with the JSON `fields` asked for."""
    return json.loads(_gh(f"gh could not list the issues of {repo}", "issue", "list", "-R", repo, "--state", "all", "--limit", "10000", "--json", fields))


def _parse_verdict_lines(source, claims):
    """Parse verdict lines into rows with lens and location extracted from claims."""
    rows = []
    for line in Path(source).read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|", 4)]
        if len(parts) != 5 or parts[1] not in VERDICTS:
            raise Refused(f"verdict line {line[:80]!r} lacks a field. Fix: use `ID | confirmed|unproven|rejected | P0|P1|P2|- | what I ran | smallest fix`")
        fid, status, prio, ran, fix = parts
        claim = Path(claims) / f"{fid}.txt"
        if not claim.exists():
            raise Refused(f"no claim file {claim}. Fix: write the claim as {fid}.txt in the claims folder")
        text = " ".join(claim.read_text(encoding="utf-8").split())
        text = re.sub(r"^[-*]\s*", "", text).replace(f"**{fid}**", "").strip()
        head = re.split(r"[,.:]", text, maxsplit=1)[0]
        lens = next((k for k, rx in LENSES.items() if re.search(rx, head, re.I)), "")
        code = re.search(r"`([^`\s]+)`", text)
        rows.append({"id": fid, "status": status, "priority": prio, "ran": ran, "fix": fix,
                     "lens": lens, "where": code.group(1) if code else "", "text": text})
    return rows


def verdicts(led, session, source, claims):
    """Read `ID | status | P | what I ran | smallest fix` lines. Each confirmed or unproven
    line becomes a finding with its claim's text, every line gets a verdict from a fresh reader,
    and each rejected claim is remembered with audit_ledger."""
    _owner(led, session)
    rows = _parse_verdict_lines(source, claims)
    counts = {s: sum(r["status"] == s for r in rows) for s in VERDICTS}
    live = [r for r in rows if r["status"] != "rejected"]
    unnamed = [r["id"] for r in live if r["id"].split("-")[0] not in led["chunks"]]
    if unnamed:
        raise Refused(f"verdict lines for {', '.join(unnamed)} name no chunk of this audit. Fix: use one of {', '.join(led['chunks'])}")
    for r in live:
        chunk = r["id"].split("-")[0]
        was_done = led["chunks"][chunk]["done"]
        led["chunks"][chunk]["done"] = False  # open for its own line while it is added
        item = {"lens": r["lens"], "priority": r["priority"], "where": r["where"],
                "defect": r["text"], "evidence": r["ran"], "fix": r["fix"], "claim": r["id"],
                "red": (CUT.search(r["fix"]) or [None, "", ""])[2]}
        r["new"] = add(led, chunk, item)
        led["chunks"][chunk]["done"] = was_done
    for r in live:
        if r["new"]:  # a claim rejected earlier on an unchanged file is left out
            blocker = r["ran"] if r["status"] == "unproven" else ""
            verdict(led, session, r["new"], "verifier", r["status"], r["priority"], blocker=blocker)
    remembered = 0
    for r in rows:
        if r["status"] == "rejected" and r["where"]:
            audit_ledger_path = ROOT / "skills/audit/scripts/audit_ledger.py"
            out = run([sys.executable, str(audit_ledger_path), led["target"], "--reject",
                      _path(r["where"]), "--claim", r["text"]])
            remembered += "rejection recorded" in out.stdout
    return counts, remembered


def _line(*cells):
    """One table row, each cell escaped and on one line."""
    return "".join(f"| {text} " if text else "| " for text in map(_cell, cells)) + "|"


def _finding_row(f):
    """The Findings row of one finding: its issue, its drop reason, or an unproven one with its blocker where the evidence goes."""
    lens, where = f["lens"].capitalize(), ", ".join(f["where"])
    if f["verdict"]["status"] == "unproven":
        return _line(lens, "Unproven, no priority", f["id"], where, f["defect"], f"Blocker: {f['verdict']['blocker']}", "", "")
    issue = f"#{f['issue']}" if f["issue"] else f"Dropped: {f['reason']}"
    if f.get("reason") == SECURITY_HELD:
        return _line(lens, f["priority"], f["id"], "", SECURITY_HELD, "", "", issue)
    return _line(lens, f["priority"], f["id"], where, f["defect"], f["evidence"], f["fix"], issue)


def _ready(led, session):
    """The checks report and report --full share: the coordinator, the merge, a verdict on each finding, an issue on
    each confirmed finding, or the reason it is dropped, and, once a plan is recorded, a plan group on each finding with no story."""
    _merge(led, session)
    _judged(led, "a fresh reader confirms, rejects or marks each one unproven")
    unfiled = [f["id"] for f in led["findings"] if _confirmed(f) and not f["issue"] and not f.get("reason")]
    if unfiled:
        raise Refused(f"findings with no issue or reason: {', '.join(unfiled)}. Fix: file each one, or run file --reason TEXT")
    if led.get("plan"):
        grouped = {fid for g in led["plan"]["groups"] for fid in g["ids"]}
        ungrouped = [f["id"] for f in led["findings"] if _confirmed(f) and not f["issue"] and not f.get("reason") and f["id"] not in grouped]
        if ungrouped:
            raise Refused(f"findings with no plan group: {', '.join(ungrouped)}. "
                          f"Fix: run file --reason TEXT to drop each one, or add it to a plan group")


def _held(f):
    """The story that holds a finding, or why none does."""
    return f"#{f['issue']}" if f["issue"] else f"Dropped: {f['reason']}" if f.get("reason") else ""


def _stories(by_issue, state):
    """The stories table: each issue with its findings' file, evidence and fix, and its live status."""
    rows = ["| Story | Priority | Size | Status | Where | Defect | Evidence | Fix |", "|---|---|---|---|---|---|---|---|"]
    for issue, fs in sorted(by_issue.items()):
        rows.append(_line(f"#{issue}", min(f["priority"] for f in fs), _size(fs), state.get(issue, "Not found"),
                          ", ".join(dict.fromkeys(w for f in fs for w in f["where"])),
                          *("; ".join(f[k] for f in fs) for k in ("defect", "evidence", "fix"))))
    return rows


def _removed_and_cut(led):
    """The design's delete and merge rows with their stories, then each confirmed cut finding with its story or reason."""
    rows = ["| Item | Evidence | Effect | Story |", "|---|---|---|---|"]
    stories = {**led.get("stage_epics", {}), **led.get("rewrites", {})}
    for i, row in enumerate(led.get("design", [])):
        if row["label"] != "keep":
            rows.append(_line(f"{row['label'].capitalize()} {row['what']}", row["evidence"],
                              f"Loses: {row['loses']} Replaced by: {row['replaces']}",
                              f"#{stories[str(i)]}" if str(i) in stories else "not filed"))
    for f in led["findings"]:
        if _confirmed(f) and f["lens"] in CUT_LENSES:
            rows.append(_line(f"Cut {f['defect']}", f["evidence"], f["fix"], _held(f)))
    return rows


def _cut_text(led, removed):
    """The removed-and-cut table, led by the cut pass's line count at its start and the count once the confirmed cuts land."""
    route = led.get("route", "whole")
    head = ""
    if route not in ("whole", "cut"):
        head = "The full cut pass did not run: this route reads its own target only.\n\n"
    if "start_lines" in led:
        saved = sum(_saved(f) for f in led["findings"] if _confirmed(f) and f["lens"] in CUT_LENSES)
        head += (f"Lines at the start: {led['start_lines']}. Expected once the confirmed cuts land: "
                 f"{led['start_lines'] - saved}.\n\n")
        head += "".join(f"- {c}: {'; '.join(r) if r else 'checked, nothing found'}\n" for c, r in led.get("cut_checks", {}).items()) + "\n"
    rows = script_rows(led)
    if len(rows) > SYSTEM_ROWS:
        head += f"{len(rows) - SYSTEM_ROWS} of {len(rows)} script rows nobody judged: the system reader was given {SYSTEM_ROWS}.\n\n"
    return head + ("\n".join(removed) if len(removed) > 2 else "None.")


def _judged_text(led):
    """The system reader's map and outcome: what each looked at and what it found."""
    judged = led.get("judged", {})
    return "\n".join(f"- {c}: looked at {judged[c]['looked_at']}; found {'; '.join(judged[c]['found']) or 'nothing'}"
                     for c in ("map", "outcome") if c in judged) or "No result: the system reader has not judged the map and the outcome."


def _screens_text(record):
    import screens  # noqa: PLC0415
    return screens.table(record)


def _large_tests(target):
    """Test files the size measure flags, as `path: lines, repeated`: cut_measure.py's rows of AREA_LINES or more lines
    where a fifth repeat."""
    done = run([sys.executable, str(ROOT / "skills/audit/scripts/cut_measure.py"), target])
    if done.returncode:
        raise Refused(f"cut_measure.py failed ({done.returncode}): {done.stderr.strip()[-200:]}. Fix: run it on {target} and repair the error")
    rows = (l.split("\t") for l in done.stdout.splitlines() if l.startswith("test\t"))
    return [f"{r[1]}: {r[2]} lines, {r[4]} repeated" for r in rows
            if int(r[2]) >= AREA_LINES and int(r[4]) * AREA_REPEAT >= int(r[2])]


def _architecture(target, unattended=False):
    """The report's architecture section: the "## Architecture" section of the target's docs/SYSTEM-MAP.md, holding
    the architect role's five parts (Today, Existing candidates, Options, Recommendation, Measure), or why there is
    none. Refused for a code target missing one, so the report never ships an opinion with no measure; an unattended
    audit has nobody to write it, so it gets "Architecture: not written" and the parts missing."""
    root = Path(target)
    if not any(Path(f).suffix in (".py", ".sh", ".js", ".ts") for f in tracked(root)):
        return "Skipped: the target holds only documents, no code to measure."
    found = re.search(r"^## Architecture\n(.*?)(?=^## |\Z)", (root / "docs/SYSTEM-MAP.md").read_text() if (root / "docs/SYSTEM-MAP.md").exists() else "", re.M | re.S)
    text = found.group(1).strip() if found else ""
    missing = [p for p in ARCHITECTURE_PARTS if p.lower() not in text.lower()]
    if unattended and missing:
        return f"Architecture: not written. Missing: {', '.join(missing)}."
    if not text:
        raise Refused("Architecture section not written. Fix: add an Architecture section to docs/SYSTEM-MAP.md "
                      f"with the architect role's parts: {', '.join(ARCHITECTURE_PARTS)} (see \"The target design\" in references/system.md)")
    if missing:
        raise Refused(f"Architecture section lacks {', '.join(missing)}. Fix: add each part the architect role "
                      "returns to docs/SYSTEM-MAP.md's Architecture section")
    return text


def _unread_files(target):
    """The files no reader marked and their line total; none for a target that is no folder."""
    paths = audit_ledger.pending(target) if Path(target).is_dir() else []
    return paths, sum(audit_ledger.line_count(target, p) for p in paths)


def report_full(led, session, target, unattended=False):
    """The report of every route, written from the ledger and each issue's live state: the summary, the stories, the
    findings dropped or unproven, what is removed or cut, the files nobody read and the large test areas. Returns the
    text and the unread files, whose presence keeps the audit open."""
    _ready(led, session)
    by_issue = collections.defaultdict(list)
    for f in led["findings"]:
        if f["issue"]:
            by_issue[f["issue"]].append(f)
    state = {}
    if by_issue:
        repo = _slug(target)[1]
        issues = _issues(repo, "number,state,stateReason")
        state = {x["number"]: "Open" if x["state"] != "CLOSED"
                 else "Closed, not planned" if x["stateReason"] == "NOT_PLANNED" else "Done" for x in issues}
    open_rows = [f for f in led["findings"] if not f["issue"] and f["verdict"]["status"] != "rejected"]
    pending, lines = _unread_files(target) if led.get("route") not in ("cut", "screens") else ([], 0)
    read_done = "read" in led.get("steps", [])  # a file pending after the read step changed since it, so the next audit lists it and this one does not count it
    unread, changed = ([], pending) if read_done else (pending, [])
    large = _large_tests(target)
    removed = _removed_and_cut(led)
    kept = sum(f["verdict"]["status"] != "rejected" for f in led["findings"])
    sections = [
        ("Summary", f"{kept} findings of {len(led['findings'])} checked in {', '.join(led['chunks'])} of {target}: "
                    f"{len(by_issue)} stories, {len(open_rows)} dropped or unproven, {len(unread)} files unread."
                    + ("" if kept else " Checked, nothing found across the twelve lenses and test necessity.")
                    + (" Map: docs/SYSTEM-MAP.md." if (Path(target) / "docs/SYSTEM-MAP.md").exists() else "")),
        ("Stories", "\n".join(_stories(by_issue, state)) if by_issue else "None filed."),
        ("Dropped and unproven", "\n".join([*FINDING_HEAD, *map(_finding_row, open_rows)]) if open_rows else "None."),
        ("Removed and cut", _cut_text(led, removed)),
        ("Map and outcome", _judged_text(led)),
        *([("Screens", _screens_text(led["screens"]))] if "screens" in led else []),
        ("Unread", (f"{len(unread)} files ({lines} lines) not read, so the audit stays open: {', '.join(unread)}. "
                    "Fix: run the next reader wave from `audit_ledger.py --batches 3000`, mark each batch, and run report again"
                    if unread else "None, every file was read.")
                   + (f" Changed since the read, listed for the next audit: {', '.join(changed)}." if changed else "")),
        ("Architecture", _architecture(target, unattended) if led.get("route", "whole") == "whole"
         else "Skipped: only the whole-target route judges the architecture."),
        ("Large test areas", "\n".join(f"- {t}" for t in large) if large else "None.")]
    return "\n\n".join(f"## {title}\n\n{text}" for title, text in sections), unread


def _clean(text):
    """One line of story text: backticks become quotes, file:line becomes the file and <word> the word, since
    check_story_format refuses line numbers and unfilled placeholders."""
    text = " ".join(text.replace("`", '"').split())
    text = re.sub(r"<(\w+)>", r"\1", re.sub(r"(\.\w+):\d+\b", r"\1", text))
    return re.sub(r"\blines? \d+\b", "line", text, flags=re.I)


def group(found, plan=None):
    """The stories to file: the confirmed findings with no issue and no drop reason, grouped by PLAN's root-cause
    groups (see `plan_record`) when it is given, falling back to one list per job, as before, for a finding no
    group names and for every finding when PLAN is None. A finding that names no job is its own."""
    eligible = {f["id"]: f for f in found if _confirmed(f) and not f["issue"] and not f.get("reason")}
    grouped_ids = set()
    groups = []
    for g in (plan or {}).get("groups", []):
        fs = [eligible[fid] for fid in g["ids"] if fid in eligible]
        if len({_kind(f) for f in fs}) > 1:
            continue  # a group that mixes gates files by job, so no story carries text written about a gated finding
        grouped_ids.update(g["ids"])
        if fs:
            groups.append(fs)
    jobs = {}
    for f in sorted((f for fid, f in eligible.items() if fid not in grouped_ids),
                    key=lambda f: (_folder(f), f["lens"], int(f["id"][1:]))):
        jobs.setdefault((f.get("job") or f["id"], _kind(f)), []).append(f)
    return groups + list(jobs.values())


def _plan_for(plan, fs):
    """The recorded PLAN group holding any of FS's ids, else None, so `body` can write its options, candidates and
    measure into the story."""
    ids = {f["id"] for f in fs}
    return next((g for g in (plan or {}).get("groups", []) if ids & set(g["ids"])), None)


def _folder(f):
    top = _path(f["where"][0])
    return top.split("/")[0] if "/" in top else "."


def _function_map(where):
    """{path: function} for each where entry the verifier wrote as FILE:LINE::FUNCTION."""
    out = {}
    for w in where:
        m = FUNC.search(w)
        if m:
            out.setdefault(_path(w), m.group(1))
    return out


def _change_lines(fs, files, new):
    """One `Change:` line per file: FILE::FUNCTION naming the finding's own function when the verifier gave one,
    else the file alone, and the fixes as what changes."""
    funcs = {}
    for f in fs:
        for path, func in _function_map(f["where"]).items():
            funcs.setdefault(path, func)
    fix = "; ".join(_clean(f["fix"]).rstrip(".") for f in fs)
    lines = []
    for p in files:
        if p in new:
            lines.append(f"Change: new {p}, {fix}\n")
        elif p in funcs:
            lines.append(f"Change: edit {p}::{funcs[p]}, {fix}\n")
        else:
            lines.append(f"Change: edit {p}, {fix}\n")
    return "".join(lines)


def _do_list(fix):
    """The fix's own steps, one bullet each, for the story's Do list."""
    steps = [s.strip() for s in re.split(r";\s+|\s+and then\s+", fix) if s.strip()]
    cleaned = [_clean(s).rstrip(".") for s in steps]
    return "\n".join(f"- {c[:1].upper() + c[1:]}" for c in cleaned) or f"- {_clean(fix)}"


def _size(fs):
    """XS, S or M from the lines saved that the fixes or evidence name, summed; XS with none named."""
    n = sum(_saved(f) for f in fs)
    return "XS" if n < 20 else "S" if n < 100 else "M"


DESIGN_KEYS = ("label", "what", "files", "evidence", "loses", "replaces")  # a row may add "title"
DESIGN_CEILINGS = (20, 100, 500, 2000)  # XS, S, M, L ceilings in lines; a design row names no size of its own


def _design_size(target, files):
    """XS to XL from the total lines of `files` under `target`, since a design row carries no size or line count."""
    total = sum(len(Path(target, p).read_text(encoding="utf-8", errors="replace").splitlines())
                for p in files if Path(target, p).is_file())
    for size, ceiling in zip(("XS", "S", "M", "L"), DESIGN_CEILINGS):
        if total < ceiling:
            return size
    return "XL"


def _tests(fs, files):
    """The kept or changed tests: each finding's red test, else the test files in the Files area, else the files' own tests."""
    named = dict.fromkeys(t for f in fs for t in f.get("red", "").split()) or dict.fromkeys(
        n for n in files if re.search(r"(^|/)(tests?_[^/]*|[^/]*_tests?\.\w+)$", n))
    return ", ".join(named) or "the tests that cover these files"


NO_SCREENS = "".join(f"{name}: none, because the audit names none for this fix\n" for name in ("Screens", "Parts", "Controls"))


def body(epic, fs, files, near=(), new=(), rewrite=None, row=None, stage=None, target=None, plan=None):
    """The one story template, for the findings `fs` of one job, each with its id, evidence and test. `near` names the open
    stories sharing a file, as Related, not blockers. `new` names the files it creates. `rewrite` is the issue number of
    the rewrite story that will remove this code, for a P0 patch the target design otherwise holds: the story says the
    patch is temporary. A target design `row` makes the story its removal or merge, opening with a Removed section.
    `stage` is "zero" for the stage 0 of a rewrite over size M, or that rewrite's size for the epic of its stages.
    `target` is the audited checkout, whose system map names the story's Home line. `plan` is the recorded plan
    group (`plan_record`) holding `fs`, else None: its options, candidates and measure write the Discovery brief,
    and its open question, when it has one, writes an `Open question:` line with the roles' recommended answer."""
    sys.path.insert(0, str(BACKLOG_SKILL / "scripts"))
    from check_story_format import home_for  # noqa: PLC0415
    home = home_for((row["files"] if row else files)[0], target) if target else ""
    if row:
        what = row["what"].rstrip(".")
        if stage == "zero":
            from lib.settle_groom import stage0_body  # loads the drain, so only a stage 0 filing pays for it
            return stage0_body(epic, what, what, row["files"], "P1", f"the target design marks {what} to {row['label']}",
                               f"Existing coverage checked: {DESIGN_COVERAGE}.\n\n", home) + NO_SCREENS
        fs = [{"id": "design", "priority": "P1", "lens": "", "defect": what, "evidence": row["evidence"],
               "fix": row["replaces"], "where": files,
               "scenario": f"The design's {row['label']} {'lands in stages' if stage else 'lands'}"}]
    head = _clean(fs[0]["defect"])
    if len(fs) > 1:
        head = f"{head.rstrip('.')}, and {len(fs) - 1} more of its job,"
    gone = dict.fromkeys(dup for f in fs if f["lens"] == "test necessity" for dup, _ in CUT.findall(f["fix"]))
    removes = f"Removes tests: {', '.join(gone)}\n" if gone else ""
    nums = ", ".join(f"#{n}" for n in near)
    checked = (f"the open-story check at filing names {nums} on the same files, as related"
               if near else "the open-story check at filing finds none that covers it")
    related = f"Related: {nums} (Files area overlaps)\n" if near else ""
    fit = (f"Fit: no existing file fits {', '.join(new)}, so the fix adds "
           f"{'that file' if len(new) == 1 else 'those files'}." if new
           else f"Fit: extends the existing code in {', '.join(files)} and adds no file.")
    creates = f"Creates: {', '.join(new)}\n" if new else ""
    coverage = DESIGN_COVERAGE if row else (
        f"the audit verified each defect by running it or reading the code (findings {", ".join(f["id"] for f in fs)}); "
        f"{checked}. second opinion skipped: the verifier's run is the second reading")
    old_files = [f for f in files if f not in new]
    if plan:
        pri = min(f["priority"] for f in fs)
        reason = f" because {_clean(plan['priority_reason'])}" if plan["priority"] == pri else ""  # the reason is the group's, so it is printed only for its own priority
        discovery = (
            f"Discovery: the plan step's read-roles agent read the ledger's confirmed "
            f"findings and the repo's own goal for this root cause: {_clean(plan['title'])}.\n\n"
            f"Options considered: {_clean(plan['options'])} Recommended: {_clean(plan['recommendation'])}, "
            f"priority {pri}{reason}.\n\n"
            f"Existing candidates: {_clean(plan['candidates'])}.\n\n"
            f"Measure: {_clean(plan['measure'])}.\n\n"
        )
        if plan.get("question"):
            discovery += (f"Open question: {_clean(plan['question'])} Searched the ledger and docs/PRODUCT.md; "
                          f"recommend {_clean(plan['answer'])}.\n\n")
    elif new:
        discovery = (
            f"Discovery: the audit's own run already searched the code for this defect, named in Existing coverage checked above.\n\n"
            f"Options considered: leaving the defect as found, versus fixing it now with {', '.join(new)}; fixing it now was "
            f"picked because the defect returns otherwise.\n\n"
            f"Existing candidates: {', '.join(old_files) or 'none found nearby'}.\n\n"
            f"Measure: this finding returning in a later audit, from the audit's own findings log, over 30 days, target zero.\n\n"
        )
    else:
        discovery = ""
    temporary = (f"Temporary: #{rewrite} removes this code; this patch holds only until it lands.\n\n"
                 if rewrite else "")
    removed = (f"**Removed**\n- {row['what']} {row['evidence']} It is {row['label']}d by this story; "
               f"{row['loses']} Replaced by: {row['replaces']}\n\n" if row and not stage else "")
    scenarios = "".join(
        f"  Scenario: {f.get('scenario') or 'Finding ' + f['id'] + ' is fixed'}\n"
        f"    Given the audit's finding {f['id']}: {_clean(f['defect'])} {_clean(f['evidence'])}\n"
        f"    When the builder applies the fix\n    Then {_clean(f['fix'])}\n" for f in fs)
    docs = [f for f in files if f.endswith((".md", ".rst", ".txt")) or f.startswith("docs/")]
    if docs:  # the story format check wants a named check on a document change
        gone = bool(row and not stage)  # a row story deletes its files, so the check holds after the deletion
        scenarios += f"    And {' and '.join(f'`test {'! -e' if gone else '-s'} {d}`' for d in docs)} {'are gone' if gone else 'still hold their text'}\n"
    stages = ("**Stories, in order**\n1. Name the exact files, functions and tests the change touches\n\n"
              if stage else "")
    deletes = f"Deletes: {', '.join(files)}, because {row['evidence']}\n\n" if row and not stage else ""
    return (f"{removed}**As the owner**, I want {head.rstrip('.')} fixed, "
            f"so that the audit's finding does not return.\n\n"
            f"```gherkin\nFeature: {head[:70]}\n{scenarios}```\n\n"
            f"{stages}Epic: #{epic}\nBlocked by: none.\n{related}"
            f"Priority: {min(f['priority'] for f in fs)}. Size: {stage or ('M' if row else _size(fs))}. "
            f"Work type: {'Epic' if stage else 'Story'}.\n"
            "Size goal: the same size or smaller; a change that grows names what its new lines buy.\n\n"
            f"{temporary}"
            f"Existing coverage checked: {coverage}.\n\n"
            f"{fit}\n\n{discovery}{home and home + chr(10) * 2}{NO_SCREENS}\n{deletes}Repeatable: no: one set of defects, one fix.\n\n"
            f"Left out: Anything beyond the findings named.\n\n"
            f"{_change_lines(fs, files, new)}**Do**\n{chr(10).join(_do_list(f['fix']) for f in fs)}\n\n"
            f"Tests: change {_tests(fs, files)}, run the repo's validation command before and after the fix, which shows "
            f"behavior unchanged except where the fix moves it\n"
            f"{removes}{creates}Files area: {', '.join(files)}\n")


DESIGN_COVERAGE = ("the target design names this module's evidence above; second opinion skipped: the audit's "
                   "own design is the second reading")


def _design_match(design, files):
    """The index of the design row naming one of files, else None."""
    return next((i for i, row in enumerate(design) if any(p in row.get("files", ()) for p in files)), None)


def _gate(cmd, what, cwd, env=None):
    try:
        r = run(cmd, cwd=cwd, env=env)
    except OSError as e:
        raise Refused(f"{what} did not run ({e}). Fix: install the tool, then run again")
    if r.returncode != 0:
        raise Refused(f"{what} refused: {(r.stdout + r.stderr).strip()}. Fix: change the story body, then run again")
    return r.stdout


def _format_gate(text, title, target):
    """Runs check_story_format.py on `text` for a new filing; the first refusal raises."""
    _gate([sys.executable, str(BACKLOG_SKILL / "scripts/check_story_format.py"), str(text), "--title", title, "--new"],
          f"{title}: story format", target)


def _file_design_story(ctx, text, key, title, body_text, parent, labels=(), owed=None, hold=None):
    """Writes `body_text` to `text`, gates it, files it under `parent` with `labels`, and returns its issue number."""
    text.write_text(body_text, encoding="utf-8")
    _format_gate(text, title, ctx["led"]["target"])
    return _file(ctx, parent, title, text, key, labels, owed, hold)


def _check(led, config, repo, text, fs, files, title, epic, rewrite=None, plan=None):
    """Write the body, run its format, repo name and board fit checks; the first refusal raises. The title and the body
    first lose the names of the owner's other repos, as closing a story does, so the story says "another repo" where its
    evidence named one. The open stories that share a file are read from the format check's `MISSING Open story #N` lines,
    so the body names them as related; the body is written again, three times at most, while the format check names one it
    lacks, since a story filed moments earlier can show on GitHub only by a later run. A check that cannot run gives none.
    `fs` are one job's findings; `rewrite` is passed to `body`: the rewrite story's number, for a P0 patch the target design
    otherwise holds; `plan` is the recorded plan group holding `fs`, else None. Returns the title with the names scrubbed."""
    from lib import repo_name_guard  # noqa: PLC0415  findings.py is shared, so the module loads by path
    target = led["target"]
    names = repo_name_guard.others(repo)
    title = repo_name_guard.scrub(title, names)
    # A bare name the target root lacks is no file to edit or create: a fix may mean a same-named file deeper in the repo.
    named = {n for f in fs for n in FILE_NAME.findall(f["fix"]) if "/" in n or (Path(target) / n).exists()}
    files = list(dict.fromkeys(files + sorted(named)))
    new = [p for p in files if not (Path(target) / p).exists()]

    def draft(near):
        return repo_name_guard.scrub(body(epic, fs, files, near=near, new=new, rewrite=rewrite, target=target, plan=plan), names)
    text.write_text(draft([]), encoding="utf-8")
    if unheld := [f["id"] for f in fs if f["id"] not in text.read_text(encoding="utf-8")]:
        raise Refused(f"{', '.join(unheld)} is held by no story. Fix: the story for its job must carry the finding")
    fmt = [sys.executable, str(BACKLOG_SKILL / "scripts/check_story_format.py"), str(text), "--title", title, "--new"]
    env = {**os.environ, "OLIVERCODE_HEADLESS": "1"} if plan else None  # the recorded plan's reader is the role read the format check asks for
    near = set()
    for writes in range(4):
        try:
            _gate(fmt, f"{title}: story format", target, env)
            break
        except Refused as e:
            lacking = {int(n) for n in re.findall(r"MISSING Open story #(\d+)", str(e))} - near
            if not lacking or writes == 3:
                raise
            near |= lacking
            text.write_text(draft(sorted(near)), encoding="utf-8")
    _gate([sys.executable, str(ROOT / "scripts/lib/repo_name_guard.py"), "--text-file", str(text), "--repo", repo],
          f"{title}: repo name check", target)
    fit = _gate(["olivercode", "board", "fit", str(text), "--title", title, "--config", str(config)],
                f"{title}: board fit", target)
    if fit.strip():
        print(fit.strip())
    return title


def _mark(led, key):
    """The HTML comment a filed issue carries, so a rerun finds it by audit id and key and never files it twice."""
    return f"<!-- audit:{led['audit']} {key} -->"


def _marked(repo, led):
    """{key: (issue number, issue id)} of every issue in the repo, open or closed, that carries this audit's mark."""
    out = _gh("gh could not read the repo's issues", "api", "--paginate", f"repos/{repo}/issues?state=all&per_page=100",
              "--jq", f'.[] | (.body // "") as $b | select($b | contains("<!-- audit:{led["audit"]} ")) | '
                      f'"\\(.number) \\(.id) \\($b | capture("<!-- audit:{led["audit"]} (?<k>[^ ]+) -->").k)"')
    return {key: (int(n), int(i)) for n, i, key in (line.split() for line in out.splitlines() if line.strip())}


SECURITY_HELD = "a security finding: the owner reads it in the local audit record"  # the only words any posted text holds about it


def withhold(led, repo):
    """Sets each confirmed security finding aside with a reason, no issue, unless the repo says it is private. Returns how many it set aside."""
    from lib import repo_state  # noqa: PLC0415  lib loads by path
    open_ = [f for f in led["findings"] if _confirmed(f) and _kind(f) == "security" and not f["issue"] and not f.get("reason")]
    if open_ and repo_state.repo_visibility(tuple(repo.split("/"))) != ("private", ""):
        for f in open_:
            f["reason"] = SECURITY_HELD
    return len(open_)


def audit_epic(path, led, story=None):
    """The epic the audit files under: the audit story's own, else the one the ledger holds, else one made here. Its number is saved before any story."""
    if not led.get("epic"):
        repo = _slug(led["target"])[1]
        body = json.loads(_gh(f"gh could not read #{story}", "api", f"repos/{repo}/issues/{story}") or "{}").get("body") or "" if story else ""
        found = re.search(r"^Epic:\s*#(\d+)", body, re.M)
        known = _marked(repo, led).get("epic")
        led["epic"] = found.group(1) if found else str(known[0]) if known else _gh(
            "gh could not make the audit's epic", "api", "-X", "POST", f"repos/{repo}/issues", "-f", f"title=Audit of {Path(led['target']).name}",
            "-f", f"body=The stories of one audit.\n\n{_mark(led, 'epic')}", "--jq", ".number").strip()
        save(path, led)
    return led["epic"]


def _owe(led, number, status, kind, priority, size):
    """Records the board fields a filed issue is owed, until _batch sets them."""
    led.setdefault("owed", {})[str(number)] = {"status": status, "priority": priority, "size": size, "workType": kind}


def _epic_for(ctx, epic, pri):
    """The epic a story files under: the parent while it has room, else its part-2 epic. A full epic opens its part once,
    found by its mark when the run stopped before saving it, and the ledger's parts keep it. A new part is owed its board fields."""
    led, repo = ctx["led"], ctx["repo"]
    parts = led.setdefault("parts", {})
    cur = str(epic)
    while True:
        info = json.loads(_gh(f"gh could not read #{cur}", "api", f"repos/{repo}/issues/{cur}") or "{}")
        if (info.get("sub_issues_summary") or {}).get("total", 0) < SUB_ISSUE_LIMIT:
            return cur
        nxt = parts.get(cur)
        if nxt is None:
            n = len(parts) + 2
            key = f"part:{cur}"
            if key in ctx["known"]:
                nxt = str(ctx["known"][key][0])
            else:
                old = re.sub(r"<!-- audit:.*?-->", "", info.get("body") or "")
                nxt = _gh(f"gh could not open part {n} of #{cur}", "api", "-X", "POST", f"repos/{repo}/issues",
                          "-f", f"title={info.get('title', '')} (part {n})",
                          "-f", f"body=Part {n} of #{cur}, which holds GitHub's limit of {SUB_ISSUE_LIMIT} sub-issues."
                          f"\n\n{old}\n\n{_mark(led, key)}",
                          "--jq", ".number").strip()
            parts[cur] = nxt
            _owe(led, nxt, "Backlog", "Epic", pri, "XS")
            save(ctx["path"], led)  # so a failed comment does not open a second part
            _gh(f"part {n} is #{nxt}, but the comment on #{cur} failed", "api", "-X", "POST",
                f"repos/{repo}/issues/{cur}/comments",
                "-f", f"body=Full at {SUB_ISSUE_LIMIT} sub-issues: new stories continue under #{nxt}.",
                fix=f"comment on #{cur} by hand, then run again")
            print(f"opened part {n} as #{nxt} for #{cur}: it holds {SUB_ISSUE_LIMIT} sub-issues")
        cur = str(nxt)


def _link(ctx, number):
    """Links a saved unlinked issue under its epic and clears it; a link GitHub says is already made counts. True when linked."""
    led, u = ctx["led"], ctx["led"]["unlinked"][str(number)]
    try:
        _gh(f"#{number} is filed but not linked to #{u['epic']}", "api", "-X", "POST",
            f"repos/{ctx['repo']}/issues/{u['epic']}/sub_issues", "-F", f"sub_issue_id={u['id']}",
            fix="run filing again, it makes the link")
    except Refused as e:
        if "already" not in str(e).lower():
            print(f"REFUSED: {e}", file=sys.stderr)
            return False
    del led["unlinked"][str(number)]
    save(ctx["path"], led)
    return True


def _file(ctx, epic, title, text, key, labels=(), owed=None, hold=None):
    """Files the story text as an issue with `labels` under `epic` and returns its number. An issue already made under
    this audit's mark for `key` is reused. The number is saved with its epic, and the board fields it is owed, before the link
    is made, and `hold(number)` records it where the caller keeps it, so a failed link or a stopped run loses nothing."""
    led, repo = ctx["led"], ctx["repo"]
    if key in ctx["known"]:
        number, ident = ctx["known"][key]
    else:
        with open(text, "a", encoding="utf-8") as f:
            f.write(f"\n{_mark(led, key)}\n")
        tags = [part for label in labels for part in ("-f", f"labels[]={label}")]
        number, ident = map(int, _gh(f"gh could not file {title!r}", "api", "-X", "POST", f"repos/{repo}/issues",
                                     "-f", f"title={title}", "-F", f"body=@{text}", *tags,
                                     "--jq", '"\\(.number) \\(.id)"').split())
        ctx["known"][key] = (number, ident)
    led.setdefault("unlinked", {})[str(number)] = {"id": ident, "epic": epic}
    if owed:
        _owe(led, number, *owed)
    if hold:
        hold(number)
    save(ctx["path"], led)
    _link(ctx, number)
    return number


ARCHIVED_DROP = re.compile(r"batch_project: dropped #\d+: its card is archived")


def _batch(path, led, config, target, failed):
    """Sets the board fields each filed story is still owed, and clears an entry only once it is set. An earlier error is the one reported."""
    if not led.get("owed"):
        return
    rows = [{"number": int(n), "fields": fields} for n, fields in led["owed"].items()]
    cmd = [sys.executable, str(BACKLOG_SKILL / "scripts/batch_project.py"), "--config", str(config)]
    r = run(cmd + ["--input", "-"], cwd=target, input=json.dumps({"issues": rows}))
    lines = [line for line in r.stderr.splitlines() if line.strip()]
    if r.returncode == 1 and lines and all(ARCHIVED_DROP.search(line) for line in lines):
        # An archived card cannot be set and exits 1 alone, so the other stories' fields were sent: clear them all.
        led["owed"] = {}
        save(path, led)
        return
    if r.returncode != 0:
        msg = (f"batch_project did not set the fields: {(r.stdout + r.stderr).strip()}. "
               "Fix: the stories are filed; run filing again, it sets the fields")
        if not failed:
            raise Refused(msg)
        print(f"REFUSED: {msg}", file=sys.stderr)
        return
    led["owed"] = {}
    save(path, led)


def stories(path, led, session, epic, design=None, dry_run=False):
    """File each broken finding as a story under the epic after the format, guard and fit checks. A finding that holds an
    issue is skipped, so a stopped run resumes; a full epic files under its part 2. Each issue's number is saved before its
    link, and an issue made by a run that stopped is found by its mark, so none is filed twice. A story a check refuses keeps
    its finding's `refused` text, the rest are filed, and the command exits 1 while any is refused or unlinked; a GitHub
    failure stops the run. The board fields each story is owed stay in the ledger until they are set.

    `design` is the target design's keep/merge/delete rows (see the module docstring). Each delete or merge files its
    own rewrite story, read once per run and kept in the ledger's `rewrites` map so a stopped run resumes without
    refiling it: a row whose files total at most size M files one story into Backlog, and a row larger than that
    files an epic of stages instead, with stage 0 (Ready, at most size M) naming the exact files; stages 1 and up
    are filed from stage 0's table once it closes, by the usual filing procedure. A finding on one of the row's
    files is then held under the rewrite story or stage 0 and files no patch story of its own, except a P0 there,
    which gets one story saying its patch is temporary."""
    _driven(led, "file")
    _merge(led, session)
    _epic_number(epic)
    config, repo = _slug(led["target"])
    _judged(led, "run verdicts for them")
    design = design or []
    if design and not dry_run:
        led["design"] = design  # the report lists its removals
    for i, row in enumerate(design):
        need = ("label",) if row.get("label") == "keep" else DESIGN_KEYS
        if lack := [k for k in need if not row.get(k)]:
            raise Refused(f"design row {i} lacks {', '.join(lack)}. Fix: give each row {', '.join(DESIGN_KEYS)}")
    from lib import owner_queue  # noqa: PLC0415
    from lib.open_issues import HELD_LABEL  # noqa: PLC0415
    if not dry_run:
        withhold(led, repo)
        save(path, led)
    rewrites = led.setdefault("rewrites", {})
    stage_epics = led.setdefault("stage_epics", {})
    recorded_plan = led.get("plan")
    groups, failed, refused, filed, design_filed, held = group(led["findings"], recorded_plan), False, [], 0, 0, 0
    if "audit" not in led:
        led["audit"] = uuid.uuid4().hex[:12]  # a ledger from before the mark gets its id at its first filing
        if not dry_run:
            save(path, led)
    ctx = {"path": path, "led": led, "repo": repo, "known": {}}
    if not dry_run and (groups or design):
        ctx["known"] = _marked(repo, led)
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory() as tmp:
        text = Path(tmp) / "story.md"
        try:
            for number in list(led.get("unlinked", {})) if not dry_run else ():
                _link(ctx, number)
            for i, row in enumerate(design):
                key = str(i)
                if key in rewrites or dry_run or row["label"] == "keep":
                    continue
                title = (row.get("title") or f"{row['label'].capitalize()} {row['what']}")[:80]
                target = _epic_for(ctx, epic, "P1")
                size = _design_size(led["target"], row["files"])
                if size in ("L", "XL"):
                    stage_title = f"Stage {title}"[:80]
                    if key not in stage_epics:  # recorded before stage 0 files, so a rerun reuses it
                        _file_design_story(ctx, text, f"stage-epic:{key}", stage_title,
                                           body(target, None, row["files"], row=row, stage=size, target=led["target"]), target,
                                           owed=("Backlog", "Epic", "P1", size), hold=lambda n: stage_epics.__setitem__(key, n))
                    stage_epic = stage_epics[key]
                    number = _file_design_story(ctx, text, f"stage-zero:{key}", title,
                                                body(stage_epic, None, row["files"], row=row, stage="zero", target=led["target"]),
                                                stage_epic, owed=("Ready", "Story", "P1", "S"),
                                                hold=lambda n: rewrites.__setitem__(key, n))
                    print(f"filed #{stage_epic} as a stage epic ({size}) and #{number} as its stage 0 "
                          f"(design row {i}, Ready)")
                    continue
                number = _file_design_story(ctx, text, f"design:{key}", title, body(target, None, row["files"], row=row, target=led["target"]),
                                            target, labels=(HELD_LABEL,),  # the owner moves it to Ready; a heads down pass leaves it in Backlog
                                            owed=("Backlog", "Story", "P1", "M"), hold=lambda n: rewrites.__setitem__(key, n))
                design_filed += 1
                print(f"filed #{number} {title} (design row {i}, Backlog)")
            for fs in groups:
                f = fs[0]
                pri = min(x["priority"] for x in fs)
                plan_group = _plan_for(recorded_plan, fs)
                title = (_clean(plan_group["title"]) if plan_group else _clean(f["defect"])).rstrip(".")  # cut at a word to 80 characters
                title = title[:80].rsplit(" ", 1)[0] if len(title) > 80 else title
                files = list(dict.fromkeys(_path(w) for x in fs for w in x["where"]))
                row_i = _design_match(design, files) if design and not dry_run else None
                rewrite = rewrites.get(str(row_i)) if row_i is not None else None
                ids = ", ".join(x["id"] for x in fs)
                if rewrite and pri != "P0":
                    for x in fs:
                        file_issue(led, session, x["id"], rewrite)
                    save(path, led)
                    print(f"{ids} held by rewrite #{rewrite}, no patch story filed")
                    continue
                target = epic if dry_run else _epic_for(ctx, epic, pri)
                try:
                    title = _check(led, config, repo, text, fs, files, title, target, rewrite=rewrite, plan=plan_group)
                except Refused as e:  # a format, name or fit refusal holds this story alone; the next run tries it again
                    for x in fs:
                        if not dry_run:
                            x["refused"] = str(e)
                    refused.append(f"{ids}: {e}")
                    if not dry_run:
                        save(path, led)
                    continue
                kind = _kind(f)
                if kind == "security" and owner_queue.holds_secret(text.read_text(encoding="utf-8")):
                    for x in fs:
                        x["reason"] = SECURITY_HELD
                    save(path, led)
                    continue
                if dry_run:
                    print(f"{ids} | {_folder(f)} | {title} | {pri} | {_size(fs)} | {', '.join(files)}")
                    continue
                needs_owner = kind in ("owner", "")
                number = _file(ctx, target, title, text, ",".join(x["id"] for x in fs), labels=(HELD_LABEL,) if needs_owner else (),
                               owed=("Backlog" if needs_owner else "Ready", "Story", pri, _size(fs)),
                               hold=lambda n: [x.update(issue=n) or x.pop("refused", None) for x in fs])
                filed, held = filed + 1, held + needs_owner
                print(f"filed #{number} {title} ({ids}, {pri}, {_size(fs)}{', held in Backlog' if needs_owner else ''})")
        except BaseException:
            failed = True
            raise
        finally:
            if not dry_run:
                _batch(path, led, config, led["target"], failed or bool(refused or led.get("unlinked")))
    verb = "planned, nothing filed (dry run)" if dry_run else f"filed, {filed + design_filed} issues"
    print(f"stories: {len(groups)} {verb}, {sum(map(len, groups))} findings, {time.perf_counter() - t0:.2f}s")
    if kept := sum(f.get("reason") == SECURITY_HELD for f in led["findings"]) + held:
        print(f"needs the owner: {kept} ({held} stories held in Backlog, the rest kept in the local record)")
    unlinked = [f"#{n} is filed but not linked to #{u['epic']}" for n, u in led.get("unlinked", {}).items()]
    if refused or unlinked:
        raise Refused("; ".join(refused + unlinked) + ". Fix: change what is refused or link what is unlinked, then run filing again")


def _report_cli(path, led, opts, flags):
    """The full report, which closes the audit once no file is unread."""
    if "--full" not in flags:
        raise Refused("report needs --full. Fix: pass --full")
    session = opts.get("session", "")
    _driven(led, "report")
    t0 = time.perf_counter()
    target = opts.get("target") or led["target"]
    text, unread = report_full(led, session, target)
    if not unread:
        if "report" not in led.get("steps", []):
            _record_step(led, session, "report")
        save(path, led)
    print(audit.steps_line(led.get("steps", []), led.get("route", "whole")))
    print(text)
    issues = {f["issue"] for f in led["findings"] if f["issue"]}
    print(f"report: {len(led['findings'])} findings, {len(issues)} issues, "
          f"{time.perf_counter() - t0:.2f}s", file=sys.stderr)
    if unread:
        return 1
    audit.close(session)
    print("report: complete.")
    return 0


def _ledger_cmd(path, led, cmd, opts, flags):
    """The commands that change the ledger; main saves it after each one runs."""
    if cmd == "add":
        items = [opts]
        if "from" in opts:
            items = json.loads(Path(opts["from"]).read_text(encoding="utf-8"))
        ids = [add(led, opts.get("chunk", ""), item) for item in items]
        print(" ".join(i or "left out: rejected earlier" for i in ids))
    elif cmd == "done":
        done(led, opts.get("chunk", ""))
        print(f"chunk {opts.get('chunk')} done")
    elif cmd == "step":
        if opts.get("step") == "plan":
            raise Refused("the plan step records itself with its data. Fix: run findings.py LEDGER plan --session S --from FILE.json")
        if opts.get("step") == "system":
            raise Refused("the system step records itself after its reader. Fix: run audit.py run TARGET --session S")
        record = _cut_record(opts.get("from", "")) if opts.get("step") == "cut" else _screens_record(led) if opts.get("step") == "screens" else None
        _record_step(led, opts.get("session", ""), opts.get("step", ""), record)
        print(f"{opts['step']} done")
    elif cmd == "plan":
        groups = json.loads(Path(opts["from"]).read_text(encoding="utf-8"))
        n = plan_record(led, opts.get("session", ""), groups)
        print(f"plan recorded: {n} groups")
    elif cmd == "verdict":
        fid = verdict(led, *(opts.get(k, "") for k in ("session", "id", "reader", "status",
                                                       "priority", "blocker", "evidence")))
        print(f"{fid} {_find(led, fid)['verdict']['status']}")
    elif cmd == "file":
        fid = file_issue(led, opts.get("session", ""), opts.get("id", ""), opts.get("issue", "0"),
                        opts.get("reason", ""))
        print(f"{fid} dropped: {opts['reason']}" if opts.get("reason") else f"{fid} filed as #{str(opts.get('issue')).lstrip('#')}")
    elif cmd == "verdicts":
        t0 = time.perf_counter()
        counts, remembered = verdicts(led, opts.get("session", ""), opts.get("from", ""),
                                      opts.get("claims", ""))
        print(f"verdicts: {sum(counts.values())} lines, {counts['confirmed']} confirmed, "
              f"{counts['unproven']} unproven, {counts['rejected']} rejected "
              f"({remembered} remembered), "
              f"{time.perf_counter() - t0:.2f}s")
    elif cmd == "stories":
        design = json.loads(Path(opts["design"]).read_text(encoding="utf-8")) if opts.get("design") else None
        stories(path, led, opts.get("session", ""), opts.get("epic", ""),
               design=design, dry_run="--dry-run" in flags)


def main(argv):
    if len(argv) < 3:
        print(__doc__.strip())
        return 2
    path, cmd, rest = argv[1], argv[2], argv[3:]
    flags = {a for a in rest if a in ("--dry-run", "--full")}
    rest = [a for a in rest if a not in flags]
    opts = {rest[i][2:]: rest[i + 1] for i in range(0, len(rest) - 1, 2) if rest[i].startswith("--")}
    try:
        with failure_log.locked(Path(path)):  # each command reads, changes and saves the ledger under one lock
            if cmd == "start":
                start(path, opts.get("target", ""), opts.get("coordinator", ""), [c for c in opts.get("chunks", "").split(",") if c],
                      opts.get("route", "whole"))
                print(f"ledger started at {path}")
                return 0
            led = load(path)
            if cmd == "report":
                return _report_cli(path, led, opts, flags)
            if cmd not in ("add", "done", "step", "plan", "verdict", "file", "verdicts", "stories"):
                print(__doc__.strip())
                return 2
            _ledger_cmd(path, led, cmd, opts, flags)
            save(path, led)
            return 0
    except Refused as e:
        print(f"REFUSED: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
