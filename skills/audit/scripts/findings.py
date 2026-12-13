#!/usr/bin/env python3
"""The findings ledger of a chunked audit: every chunk writes here, and one coordinator files and reports.

Usage:
    findings.py LEDGER start --target T --coordinator S --chunks a,b,c
    findings.py LEDGER add --chunk C --lens L --priority P1 --where file:line --defect TEXT --evidence TEXT --fix TEXT [--rule KEY] [--author S]
    findings.py LEDGER add --chunk C --from FILE.json      # a list of objects with the same fields
    findings.py LEDGER done --chunk C
    findings.py LEDGER cross --session S                   # merge duplicates and rules broken in more than one chunk
    findings.py LEDGER verdict --session S --id F3 --reader R --status confirmed|unproven|rejected
        [--priority P1] [--blocker TEXT] [--evidence TEXT]
    findings.py LEDGER file --session S --id F3 --issue 812     # or --reason TEXT, why a confirmed finding has no story
    findings.py LEDGER report --brief --session S --epic N  # the verifier's brief
    findings.py LEDGER verdicts --from FILE --claims DIR --session S   # lines `ID | status | P | what I ran | fix`, claims DIR/ID.txt
    findings.py LEDGER stories --epic N --session S [--dry-run] [--design FILE.json]
        # file each confirmed finding as a story; --design is a JSON list of rows with the keys
        # label (keep|merge|delete), what, files, evidence, loses, replaces and an optional title; a keep row needs only label
    findings.py LEDGER report --full --session S --prose PROSE.json [--target TARGET] [--final]
        # the report, delete ledger if --final

LEDGER's path, ids, scale and coordinator rules are SKILL.md's "A chunked audit". Only the
coordinator named at start runs cross, file, verdicts, stories and report. `report --full` also
prints the driver's steps line first, held once in `audit.py`.

For reading in waves (the `read` step): `audit_ledger.py <target> --batches 3000`, `load_guard.py`
(its own docstring names the retry), ask owner for AUDIT_READER_LIMIT, then after each reader
`findings.py LEDGER verdicts` and `audit_ledger.py <target> --mark FILE`.

For verification (the `verify` step): `audit_ledger.py <target> --check-claim FILE --claim TEXT`
before readers start, `findings.py LEDGER verdicts --from FILE --claims DIR --session S` and
`findings.py LEDGER report --brief --session S --epic N` for the brief, `findings.py LEDGER file
--session S --id F3 --issue 812` to file. `audit_ledger.py <target> --reject FILE --claim TEXT`
remembers a claim `verdicts` did not.

Exit 1 on a refusal, with the reason. Tests: python3 -m unittest test_findings
"""
import collections
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import audit
import audit_ledger
from _fleet import BACKLOG_SKILL, LISTED
from check_report import LENSES

ROOT = Path(__file__).resolve().parents[3]
SCALE = ("P0", "P1", "P2")
SUB_ISSUE_LIMIT = 100  # GitHub refuses the 101st sub-issue of one epic
VERDICTS = ("confirmed", "unproven", "rejected")
FIELDS = ("lens", "priority", "where", "defect", "evidence", "fix")
PROSE = ("what it is", "map and history", "goal", "size today", "target design", "cuts", "outcomes",
         "read and unknown", "engine parts")
# a test cut's fix names each duplicate FILE::test or FILE::Class::test, then the test kept for it
CUT = re.compile(r"([\w./-]+\.py::[\w:]+).*?([\w./-]+\.py::[\w:]+)", re.S)
# a where entry's function, when the verifier wrote FILE:LINE::FUNCTION
FUNC = re.compile(r"::([\w.]+)")
# a lines-saved figure in a finding's fix or evidence, for the story's Size
LINES_SAVED = re.compile(r"(\d+)\s*lines?\b", re.I)
TABLE_HEAD = ["| Lens | Priority | Id | Where | Defect | Evidence | Fix | Issue |",
              "|---|---|---|---|---|---|---|---|"]
# shortcut: no script for leftovers, so it needs a reader batch; upgrade if legacy becomes a gate
SCRIPT_RUNS = {"over-engineering and unused parts": "sweep.py", "test necessity": "cut_measure.py"}
# a file name with a known extension, as a finding's fix writes it
FILE_NAME = re.compile(r"[a-zA-Z_][\w\-./]*\.(?:py|md|json|txt|js|ts|jsx|tsx|css|html|xml|yaml|yml|"
                       r"sh|bash|rb|go|rs|java|cpp|c|h|hpp)")


class Refused(Exception):
    pass


def load(path):
    p = Path(path)
    if not p.exists():
        raise Refused(f"no ledger at {path}. Fix: run start first")
    return json.loads(p.read_text(encoding="utf-8"))


def save(path, led):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(led, indent=1) + "\n", encoding="utf-8")


def start(path, target, coordinator, chunks):
    if Path(path).exists():
        raise Refused(f"{path} already holds an audit. Fix: every chunk adds to that ledger")
    if not chunks:
        raise Refused("no chunks named. Fix: pass --chunks a,b,c")
    led = {"target": target, "coordinator": coordinator, "next": 1,
           "chunks": {c: {"done": False} for c in chunks}, "findings": [], "merged": {}, "cross": False}
    save(path, led)
    return led


def _owner(led, session):
    if session != led["coordinator"]:
        raise Refused(f"session {session!r} is not the coordinator {led['coordinator']!r}. Fix: hand this step to the coordinator")


def _driven(session):
    """Refused until audit.py's driver has recorded SESSION's measures step. A session with no open audit is not gated."""
    try:
        audit.require(session, "measures")
    except audit.Refused as e:
        raise Refused(str(e)) from e


def _find(led, fid):
    row = next((f for f in led["findings"] if f["id"] == led["merged"].get(fid, fid)), None)
    if row is None:
        raise Refused(f"no finding {fid}")
    return row


def _epic_number(epic):
    if not str(epic).isdigit():
        raise Refused(f"epic {epic!r} is not an issue number. Fix: pass --epic N")


def _crossed(led, fix):
    if not led["cross"]:
        raise Refused(f"the cross-cutting pass has not run. Fix: {fix}")


def _judged(led, fix):
    unjudged = [f["id"] for f in led["findings"] if not f.get("verdict")]
    if unjudged:
        raise Refused(f"findings with no verdict: {', '.join(unjudged)}. Fix: {fix}")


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
    where = item["where"] if isinstance(item["where"], list) else [item["where"]]
    fid = f"F{led['next']}"
    led["next"] += 1
    row = {"id": fid, "chunks": [chunk], "lens": lens.lower(), "priority": item["priority"], "where": where,
           "defect": item["defect"].strip(), "evidence": item["evidence"].strip(), "fix": item["fix"].strip(),
           "rule": (item.get("rule") or "").strip(), "author": (item.get("author") or "").strip(),
           "claim": (item.get("claim") or "").strip(), "issue": None, "verdict": None}
    led["findings"].append(row)
    led["cross"] = False  # a finding after cross is crossed with the rest on the next run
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
    keep["chunks"] = sorted(set(keep["chunks"]) | set(other["chunks"]))
    keep["where"] = keep["where"] + [w for w in other["where"] if w not in keep["where"]]
    led["merged"][other["id"]] = keep["id"]


def cross(led, session):
    """Merge duplicates across chunks, then join the breaks of one rule in different chunks into one finding.
    Return (merges, checks): merged ids, and rules seen in one chunk that the coordinator checks in the others."""
    _owner(led, session)
    active = {c for f in led["findings"] for c in f["chunks"]}
    open_chunks = [c for c, s in led["chunks"].items() if not s["done"] and c in active]
    if open_chunks:
        raise Refused(f"chunks still running: {', '.join(open_chunks)}. Fix: wait until each one runs done")
    kept, merges = [], []
    by_key = {}
    for f in led["findings"]:
        if _sealed(f):
            kept.append(f)
            continue
        places = [loc for loc in map(_location, f["where"]) if loc]
        keys = [("defect", _norm(f["defect"]))] + [("where", f["lens"], w) for w in places]
        if f["rule"]:
            keys.append(("rule", _norm(f["rule"])))
        target = next((by_key[k] for k in keys if k in by_key), None)
        if target is None:
            kept.append(f)
            target = f
        else:
            _absorb(target, f, led)
            merges.append((f["id"], target["id"]))
        for k in keys + [("where", target["lens"], loc) for loc in map(_location, target["where"]) if loc]:
            by_key.setdefault(k, target)
    led["findings"] = kept
    checks = []
    for f in kept:
        others = [c for c in led["chunks"] if c not in f["chunks"]]
        if f["rule"] and others:
            checks.append(f"check rule \"{f['rule']}\" ({f['id']}, found in {', '.join(f['chunks'])}) in {', '.join(others)}")
    led["cross"] = True
    return merges, checks


def verdict(led, session, fid, reader, status, priority="", blocker="", evidence=""):
    """A reader who did not write the finding tries to refute it. Confirmed takes a priority, unproven names its blocker
    and carries no priority, rejected leaves the board and the report. An unproven verdict leaves a confirmed one."""
    _owner(led, session)
    _crossed(led, "run cross first, so each merged finding gets one verdict")
    row = _find(led, fid)
    if not reader.strip() or reader in row["chunks"] or reader == row.get("author"):
        raise Refused(f"reader {reader!r} wrote or has not been named for {row['id']}. Fix: a fresh reader who did not write it gives the verdict")
    if status not in VERDICTS:
        raise Refused(f"status {status!r} is not a verdict. Fix: use confirmed, unproven or rejected")
    if status == "unproven" and not blocker.strip():
        raise Refused("an unproven finding names its blocker. Fix: pass --blocker with what stopped the proof")
    if status == "unproven" and _confirmed(row):  # a reader who could not prove it has not refuted it
        return row["id"]
    if status == "confirmed":
        if priority not in SCALE:
            raise Refused("a confirmed finding takes its priority here. Fix: pass --priority P0, P1 or P2")
        proof = _join(row["evidence"], evidence)
        for _, kept in CUT.findall(row["fix"]) if row["lens"] == "test necessity" else []:
            if kept not in proof or not re.search(r"\bfail", proof, re.I):
                raise Refused(f"{row['id']} cuts a test with no mutation check. Fix: remove the "
                              f"guarded line, run {kept} and pass its failure as --evidence")
        row["priority"], row["evidence"] = priority, proof
    else:
        row["priority"] = None
    row["verdict"] = {"status": status, "reader": reader, "blocker": blocker.strip()}
    return row["id"]


def file_issue(led, session, fid, issue, reason=""):
    """Records the story that holds a confirmed finding, or the reason it is dropped."""
    _owner(led, session)
    _driven(session)
    _crossed(led, "run cross first, so no duplicate is filed")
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


def run(args, cwd=None, input=None):
    """Every command this module starts goes through here, so a test can answer gh and the gates without a network."""
    return subprocess.run(args, cwd=cwd, input=input, capture_output=True, text=True)


def _path(where):
    return where.partition("::")[0].rsplit(":", 1)[0]


def _config(target):
    """A target's backlog config file and its contents, {} when there is no file."""
    config = Path(target) / "docs" / "backlog-config.json"
    return config, json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}


def _slug(target):
    """The config file and the repo slug of a target."""
    config, cfg = _config(target)
    if not config.exists():
        raise Refused(f"no backlog config at {config}. Fix: set the ledger's target to a repo with docs/backlog-config.json")
    return config, f"{cfg['repoOwner']}/{cfg['repoName']}"


def _gh(failure, *args, fix="check gh auth, then run again"):
    r = run(["gh", *args])
    if r.returncode != 0:
        raise Refused(f"{failure}: {r.stderr.strip()}. Fix: {fix}")
    return r.stdout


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
    for r in live:
        chunk = r["id"].split("-")[0]
        led["chunks"].setdefault(chunk, {})["done"] = False  # open for its own lines, closed again below
        item = {"lens": r["lens"], "priority": r["priority"], "where": r["where"],
                "defect": r["text"], "evidence": r["ran"], "fix": r["fix"], "claim": r["id"]}
        r["new"] = add(led, chunk, item)
        led["chunks"][chunk]["done"] = True
    if live:
        cross(led, session)
        for r in live:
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
    return _line(lens, f["priority"], f["id"], where, f["defect"], f["evidence"], f["fix"], issue)


def _flagged(script, out):
    """The rows of a script's output that name a finding: every sweep row but its LISTED kinds (never candidates),
    and of cut_measure only the test rows with a repeated, text-only or doc-reading count, since its other rows measure
    commits."""
    lines = out.splitlines()
    if script == "cut_measure.py":
        return [l for l in lines if l.startswith("test\t") and any(int(n) for n in l.split("\t")[4:7])]
    return [l for l in lines if l.split()[0].rstrip(":") not in LISTED]


def _clean_rows(target, chunks):
    """A Checked row for each lens: the batches that read it, or for a script lens its run's count of flagged rows. Each
    script runs once. A script lens with a flagged row gets no clean row, so the owner judges that row and the report
    refuses until then."""
    rows, counts = {}, {}
    batches = ", ".join(f"batch {i}" for i in range(1, len(chunks) + 1))
    for lens in LENSES:
        script = SCRIPT_RUNS.get(lens)
        if script and script not in counts:
            done = run([sys.executable, str(ROOT / "skills/audit/scripts" / script), target])
            if done.returncode:
                raise Refused(f"{script} failed ({done.returncode}): {done.stderr.strip()[-200:]}. Fix: run it on {target} and repair the error")
            counts[script] = len(_flagged(script, done.stdout))
        if not script or not counts[script]:
            how = f"by {script}, 0 rows" if script else f"in {batches}"
            rows[lens] = _line(lens.capitalize(), f"Checked, nothing found {how}", "", "", "", "", "", "")
    return rows


def _ready(led, session):
    """The checks report and report --full share: the coordinator, the cross pass, a verdict on each finding, an issue on
    each confirmed finding, or the reason it is dropped."""
    _owner(led, session)
    _crossed(led, "run cross first")
    _judged(led, "a fresh reader confirms, rejects or marks each one unproven")
    unfiled = [f["id"] for f in led["findings"] if _confirmed(f) and not f["issue"] and not f.get("reason")]
    if unfiled:
        raise Refused(f"findings with no issue or reason: {', '.join(unfiled)}. Fix: file each one, or run file --reason TEXT")


def brief(led, session, epic):
    """The verifier's brief, given to each fresh reader with its claim and code: the repeat rule with the epic's issue
    range, the owner-held kinds, the reading-only rule and each finding's state."""
    _owner(led, session)
    _epic_number(epic)
    config, cfg = _config(led["target"])
    held = cfg.get("ownerHeld")
    if not held:
        raise Refused(f"no ownerHeld list in {config}. Fix: name the owner-held kinds there")
    issues = sorted(f["issue"] for f in led["findings"] if f["issue"])
    span = f"#{issues[0]} to #{issues[-1]}" if issues else "none filed yet"
    lines = [
        f"Repeat rule: a claim that repeats a finding filed under epic #{epic} (issues {span}),",
        "or listed below, is a repeat. Drop it and name the issue or finding it repeats.",
        f"Owner-held kinds: {', '.join(held)}. A claim of one of these kinds is the owner's call:",
        "mark it unproven and name the owner decision as its blocker.",
        "Reading-only rule: a claim from reading alone is unproven until its evidence is rerun.",
        "Read only: no edits, tests or mutations.",
        "Filed and kept list:",
    ]
    for f in led["findings"]:
        status = (f["verdict"] or {}).get("status", "no verdict")
        state = f"filed #{f['issue']}" if f["issue"] else f"not filed, {status}"
        lines.append(f"- {f['id']} {state}: {_cell(f['defect'])}")
    return "\n".join(lines)


def _size_pri(found):
    """The priority of a story's findings, the highest, and its size: XS for one, S for up to three, else M."""
    return min(f["priority"] for f in found), "XS" if len(found) == 1 else "S" if len(found) <= 3 else "M"


def _lens_sections(led, prose, by_issue, unfiled, target):
    """The Findings section: for each lens its prose, then its table."""
    lines, clean = [], _clean_rows(target, led["chunks"])
    for lens in LENSES:
        rows = list(TABLE_HEAD)
        for issue, fs in sorted(by_issue.items()):
            mine = [f for f in fs if f["lens"] == lens]
            if mine:
                rows.append(_line(lens.capitalize(), min(f["priority"] for f in mine),
                                  ", ".join(f["id"] for f in mine),
                                  ", ".join(dict.fromkeys(w for f in mine for w in f["where"])),
                                  *("; ".join(f[k] for f in mine) for k in ("defect", "evidence", "fix")), f"#{issue}"))
        rows += [_finding_row(f) for f in unfiled if f["lens"] == lens]
        if len(rows) == len(TABLE_HEAD) and lens in clean:
            rows.append(clean[lens])
        lines += ["", prose[lens], "", *rows]
    return "\n".join(lines).strip()


def _board_and_coverage(by_issue, unfiled, state):
    """The Added to the board and Coverage tables."""
    board = ["| Story | Why | Priority | Size | Status |", "|---|---|---|---|---|"]
    coverage = ["| Issue | Findings | Status |", "|---|---|---|"]
    for issue, fs in sorted(by_issue.items()):
        pri, size = _size_pri(fs)
        status = state.get(issue, "Not found")
        board.append(f"| #{issue} | {_cell(fs[0]['defect'])[:160]} | {pri} | {size} | {status} |")
        coverage.append(f"| #{issue} | {_cell(', '.join(f.get('claim') or f['id'] for f in fs))} | {status} |")
    for f in unfiled:
        claim = _cell(f.get("claim") or f["id"])
        if _confirmed(f):
            coverage.append(f"| {claim} | Dropped: {_cell(f['reason'])} | not filed |")
        else:
            coverage.append(f"| {claim} | Unproven: {_cell(f['verdict']['blocker'])} | unproven, not filed |")
    return "\n".join(board), "\n".join(coverage)


def report_full(led, session, prose, target):
    """The whole report. The Findings, Added to the board and Coverage tables come from the ledger and each issue's live
    state; every other section is the owner's prose, word for word, and each lens opens with its sentence before its
    table."""
    _owner(led, session)
    missing = [k for k in (*PROSE, *LENSES) if not str(prose.get(k) or "").strip()]
    if missing:
        raise Refused(f"PROSE lacks {', '.join(missing)}. Fix: write one string for each key")
    _ready(led, session)
    _, repo = _slug(target)
    issues = json.loads(_gh(f"gh could not list the issues of {repo}", "issue", "list", "-R", repo, "--state", "all",
                            "--limit", "10000", "--json", "number,state,stateReason"))
    state = {x["number"]: "Open" if x["state"] != "CLOSED"
             else "Closed, not planned" if x["stateReason"] == "NOT_PLANNED" else "Done" for x in issues}
    by_issue = collections.defaultdict(list)
    for f in led["findings"]:
        if f["issue"]:
            by_issue[f["issue"]].append(f)
    unfiled = [f for f in led["findings"] if not f["issue"] and f["verdict"]["status"] != "rejected"]
    findings_text = _lens_sections(led, prose, by_issue, unfiled, target)
    board, coverage = _board_and_coverage(by_issue, unfiled, state)
    sections = [("What it is", prose["what it is"]), ("Map and history", prose["map and history"]),
                ("Goal", prose["goal"]), ("Size today", prose["size today"]), ("Findings", findings_text),
                ("Target design", prose["target design"]),
                ("Cuts and simplifications", prose["cuts"]), ("Outcomes", prose["outcomes"]),
                ("Added to the board", board),
                ("Read and unknown", prose["read and unknown"]), ("Coverage", coverage),
                ("Engine parts to cut or merge", prose["engine parts"])]
    return "\n\n".join(f"## {i}. {title}\n\n{text}" for i, (title, text) in enumerate(sections, 1))


def _save_record(path, led, target):
    """A dated record of this run beside the ledger: date, commit, line count and counts by lens and priority."""
    try:
        r = run(["git", "rev-parse", "HEAD"], cwd=target)
        commit = r.stdout.strip() if r.returncode == 0 else "unknown"
    except OSError:
        commit = "unknown"
    try:
        tracked = run(["git", "ls-files"], cwd=target).stdout.splitlines()
    except OSError:
        tracked = []
    record = {"date": time.strftime("%Y-%m-%d %H:%M:%S"), "commit": commit,
              "line_count": sum(audit_ledger.line_count(target, p) for p in tracked),
              "counts": collections.Counter(f"{f['lens']}:{f['priority']}" for f in led["findings"])}
    save(Path(path).parent / "runs" / f"{time.strftime('%Y-%m-%d-%H%M%S')}-record.json", record)


def _clean(text):
    """One line of story text: backticks become quotes, file:line becomes the file and <word> the word, since
    check_story_format refuses line numbers and unfilled placeholders."""
    text = " ".join(text.replace("`", '"').split())
    text = re.sub(r"<(\w+)>", r"\1", re.sub(r"(\.\w+):\d+\b", r"\1", text))
    return re.sub(r"\blines? \d+\b", "line", text, flags=re.I)


def group(found):
    """The findings that each become a story: confirmed, with no issue and no drop reason."""
    return sorted((f for f in found if _confirmed(f) and not f["issue"] and not f.get("reason")),
                  key=lambda f: (_folder(f), f["lens"], int(f["id"][1:])))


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


def _change_lines(f, files, new):
    """One `Change:` line per file: FILE::FUNCTION naming the finding's own function when the verifier gave one,
    else the file alone, and its fix as what changes."""
    funcs = _function_map(f["where"])
    fix = _clean(f["fix"]).rstrip(".")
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
    return "\n".join(f"- {_clean(s).rstrip('.').capitalize()}" for s in steps) or f"- {_clean(fix)}"


def _size(f):
    """XS, S or M from the lines-saved figure named in the fix or evidence; XS with none named."""
    m = LINES_SAVED.search(f["fix"]) or LINES_SAVED.search(f["evidence"])
    n = int(m.group(1)) if m else 0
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


def body(epic, f, files, near=(), new=(), rewrite=None):
    """The story body. `near` names the open stories sharing a file, as Related, not blockers. `new` names the files it
    creates. `rewrite` is the issue number of the rewrite story that will remove this code, for a P0 patch the target
    design otherwise holds: the story says the patch is temporary."""
    head = _clean(f["defect"])
    gone = dict.fromkeys(dup for dup, _ in CUT.findall(f["fix"])) if f["lens"] == "test necessity" else ()
    removes = f"Removes tests: {', '.join(gone)}\n" if gone else ""
    nums = ", ".join(f"#{n}" for n in near)
    checked = (f"the open-story check at filing names {nums} on the same files, as related"
               if near else "the open-story check at filing finds none that covers it")
    related = f"Related: {nums} (Files area overlaps)\n" if near else ""
    fit = (f"Fit: no existing file fits {', '.join(new)}, so the fix adds "
           f"{'that file' if len(new) == 1 else 'those files'}." if new
           else f"Fit: extends the existing code in {', '.join(files)} and adds no file.")
    creates = f"Creates: {', '.join(new)}\n" if new else ""
    coverage = (f"the audit verified each defect by running it or reading the code (findings {f['id']}); "
                f"{checked}. second opinion skipped: the verifier's run is the second reading")
    temporary = (f"Temporary: #{rewrite} removes this code; this patch holds only until it lands.\n\n"
                 if rewrite else "")
    return (f"**As the owner**, I want {head.rstrip('.')} fixed, "
            f"so that the audit's finding does not return.\n\n"
            f"```gherkin\nFeature: {head[:70]}\n  Scenario: Finding {f['id']} is fixed\n"
            f"    Given the audit's finding {f['id']}: {head} {_clean(f['evidence'])}\n"
            f"    When the builder applies the fix\n    Then {_clean(f['fix'])}\n```\n\n"
            f"Epic: #{epic}\nBlocked by: none.\n{related}"
            f"Priority: {f['priority']}. Size: {_size(f)}. Work type: Story.\n\n"
            f"{temporary}"
            f"Existing coverage checked: {coverage}.\n\n"
            f"{fit}\n\nRepeatable: no: one set of defects, one fix.\n\n"
            f"Left out: Anything beyond the findings named.\n\n"
            f"{_change_lines(f, files, new)}**Do**\n{_do_list(f['fix'])}\n\n"
            f"Tests: change, run `{_clean(f['evidence'])}` before and after the fix, which shows behavior "
            f"unchanged except where the fix moves it\n"
            f"{removes}{creates}Files area: {', '.join(files)}\n")


def _design_head(epic):
    """The Epic link, Blocked-by and coverage lines a design-row story and its stage 0 both carry."""
    return (f"Epic: #{epic}\nBlocked by: none.\n", "Existing coverage checked: the target design names this "
            "module's evidence above; second opinion skipped: the audit's own design is the second reading.\n\n")


def _stage_epic_body(row, size):
    """The epic for a rewrite larger than size M: stage 0 names the files below, and stages 1 and up are filed from
    its impact table, each at most size M, once stage 0 closes."""
    what, label = row["what"], row["label"]
    return (f"**As the owner**, I want the target design's plan for {what.rstrip('.')} applied in stages, "
            f"so that no stage is too large for one builder to finish.\n\n"
            f"```gherkin\nFeature: {what[:70]}\n  Scenario: The design's {label} lands in stages\n"
            f"    Given the target design marks {what} to {label} across {len(row['files'])} files\n"
            f"    When stage 0 closes with its impact table\n"
            f"    Then stage 1 and up are filed from that table, each at most size M\n```\n\n"
            f"**Stories, in order**\n1. Name the exact files, functions and tests the {label} touches\n\n"
            f"Priority: P1. Size: {size}. Work type: Epic.\n")


def _stage0_body(epic, row):
    """Stage 0 of a rewrite larger than size M, from the one builder the backlog groom also files with."""
    sys.path.insert(0, str(ROOT / "scripts"))
    from lib.settle_groom import stage0_body  # loads the drain, so only a stage 0 filing pays for it
    what = row["what"].rstrip(".")
    return stage0_body(epic, what, what, row["files"], "P1", f"the target design marks {what} to {row['label']}",
                       _design_head(epic)[1])


def _removed_body(epic, row):
    """The deletion or merge story the target design names: the Removed entry first, so a drain or an owner reads it
    before anything else, then the usual template."""
    files = row["files"]
    what, label = row["what"], row["label"]
    head, coverage = _design_head(epic)
    removed = (f"**Removed**\n- {what} {row['evidence']} It is {label}d by this story; "
               f"{row['loses']} Replaced by: {row['replaces']}\n\n")
    changes = "".join(f"Change: edit {p}, {label} per the target design\n" for p in files)
    return (f"{removed}**As the owner**, I want the target design's plan for {what.rstrip('.')} applied, "
            f"so that nothing scattered remains.\n\n"
            f"```gherkin\nFeature: {what[:70]}\n  Scenario: The design's {label} lands\n"
            f"    Given the target design marks {what} to {label}\n"
            f"    When the builder applies the rewrite\n    Then {row['replaces']}\n```\n\n"
            f"{head}"
            f"Priority: P1. Size: M. Work type: Story.\n\n"
            f"{coverage}"
            f"Fit: extends {', '.join(files)}, to {label} it; {row['replaces']} Nothing runs only for the "
            f"maintainer.\n\n"
            f"Deletes: {', '.join(files)}, because {row['evidence']}\n\n"
            f"Repeatable: no: one module, one removal.\n\n"
            f"Left out: Anything beyond the module named.\n\n"
            f"{changes}Tests: change, delete the tests that only guarded this module\n"
            f"Files area: {', '.join(files)}\n")


def _design_match(design, files):
    """The index of the design row naming one of files, else None."""
    return next((i for i, row in enumerate(design) if any(p in row.get("files", ()) for p in files)), None)


def _gate(cmd, what, cwd):
    try:
        r = run(cmd, cwd=cwd)
    except OSError as e:
        raise Refused(f"{what} did not run ({e}). Fix: install the tool, then run again")
    if r.returncode != 0:
        raise Refused(f"{what} refused: {(r.stdout + r.stderr).strip()}. Fix: change the story body, then run again")
    return r.stdout


def _format_gate(text, title, target):
    """Runs check_story_format.py on `text` for a new filing; the first refusal raises."""
    _gate([sys.executable, str(BACKLOG_SKILL / "scripts/check_story_format.py"), str(text), "--title", title, "--new"],
          f"{title}: story format", target)


def _file_design_story(text, title, body_text, target, repo, parent):
    """Writes `body_text` to `text`, gates it, files it under `parent`, and returns its issue number."""
    text.write_text(body_text, encoding="utf-8")
    _format_gate(text, title, target)
    return _file(repo, parent, title, text)


def _check(led, config, repo, text, f, files, title, epic, rewrite=None):
    """Write the body, run its format, repo name and board fit checks; the first refusal raises. The open stories that
    share a file are read from the format check's `MISSING Open story #N` lines, so the body can name them as related. A
    check that cannot run gives none; the gate after it says why. `rewrite` is passed to `body`: the rewrite story's
    number, for a P0 patch the target design otherwise holds."""
    target = led["target"]
    files = list(dict.fromkeys(files + sorted(set(FILE_NAME.findall(f["fix"])))))
    new = [p for p in files if not (Path(target) / p).exists()]
    text.write_text(body(epic, f, files, new=new, rewrite=rewrite), encoding="utf-8")
    fmt = [sys.executable, str(BACKLOG_SKILL / "scripts/check_story_format.py"), str(text), "--title", title, "--new"]
    try:
        out = run(fmt, cwd=target).stdout
    except OSError:
        out = ""
    near = sorted({int(n) for n in re.findall(r"^MISSING Open story #(\d+)", out, re.M)})
    if near:
        text.write_text(body(epic, f, files, near, new, rewrite=rewrite), encoding="utf-8")
    _gate(fmt, f"{title}: story format", target)
    _gate([sys.executable, str(ROOT / "scripts/lib/repo_name_guard.py"), "--text-file", str(text), "--repo", repo],
          f"{title}: repo name check", target)
    fit = _gate(["olivercode", "board", "fit", str(text), "--title", title, "--config", str(config)],
                f"{title}: board fit", target)
    if fit.strip():
        print(fit.strip())


def _epic_for(led, path, repo, epic, pri, opened):
    """The epic a story files under: the parent while it has room, else its part-2 epic. A full epic opens its part once
    and the ledger's parts keep it, so a stopped run reuses it. A new epic is added to opened for the board."""
    parts = led.setdefault("parts", {})
    cur = str(epic)
    while True:
        info = json.loads(_gh(f"gh could not read #{cur}", "api", f"repos/{repo}/issues/{cur}") or "{}")
        if (info.get("sub_issues_summary") or {}).get("total", 0) < SUB_ISSUE_LIMIT:
            return cur
        nxt = parts.get(cur)
        if nxt is None:
            n = len(parts) + 2
            nxt = _gh(f"gh could not open part {n} of #{cur}", "api", "-X", "POST", f"repos/{repo}/issues",
                      "-f", f"title={info.get('title', '')} (part {n})",
                      "-f", f"body=Part {n} of #{cur}, which holds GitHub's limit of {SUB_ISSUE_LIMIT} sub-issues."
                      f"\n\n{info.get('body') or ''}",
                      "--jq", ".number").strip()
            parts[cur] = nxt
            save(path, led)  # so a failed comment does not open a second part
            opened.append((int(nxt), pri, "XS"))
            _gh(f"part {n} is #{nxt}, but the comment on #{cur} failed", "api", "-X", "POST",
                f"repos/{repo}/issues/{cur}/comments",
                "-f", f"body=Full at {SUB_ISSUE_LIMIT} sub-issues: new stories continue under #{nxt}.",
                fix=f"comment on #{cur} by hand, then run again")
            print(f"opened part {n} as #{nxt} for #{cur}: it holds {SUB_ISSUE_LIMIT} sub-issues")
        cur = str(nxt)


def _file(repo, epic, title, text):
    """Files the story text as an issue, links it under the epic, and returns its number."""
    number, ident = _gh(f"gh could not file {title!r}", "api", "-X", "POST", f"repos/{repo}/issues",
                        "-f", f"title={title}", "-F", f"body=@{text}", "--jq", '"\\(.number) \\(.id)"').split()
    _gh(f"#{number} is filed but not linked to #{epic}", "api", "-X", "POST",
        f"repos/{repo}/issues/{epic}/sub_issues", "-F", f"sub_issue_id={ident}",
        fix="link it by hand, then run again")
    return int(number)


def _batch(config, target, filed, opened, deletions, failed):
    """Set the fields of the filed stories, parts and deletion stories. An earlier error is the one reported."""
    if not (filed or opened or deletions):
        return
    rows = [{"number": n, "fields": {"status": status, "priority": p, "size": s, "workType": kind}}
            for group_rows, status, kind in ((filed, "Ready", "Story"), (deletions, "Backlog", "Story"),
                                             (opened, "Backlog", "Epic"))
            for n, p, s in group_rows]
    cmd = [sys.executable, str(BACKLOG_SKILL / "scripts/batch_project.py"), "--config", str(config)]
    r = run(cmd + ["--input", "-"], cwd=target, input=json.dumps({"issues": rows}))
    if r.returncode != 0:
        msg = (f"batch_project did not set the fields: {(r.stdout + r.stderr).strip()}. "
               "Fix: the stories are filed; run batch_project for them")
        if not failed:
            raise Refused(msg)
        print(f"REFUSED: {msg}", file=sys.stderr)


def stories(path, led, session, epic, design=None, dry_run=False):
    """File each broken finding as a story under the epic after the format, guard and fit checks. A finding that holds an
    issue is skipped, so a stopped run resumes; a full epic files under its part 2. A failure partway still sets the
    board fields of what was filed.

    `design` is the target design's keep/merge/delete rows (see the module docstring). Each delete or merge files its
    own rewrite story, read once per run and kept in the ledger's `rewrites` map so a stopped run resumes without
    refiling it: a row whose files total at most size M files one story into Backlog, and a row larger than that
    files an epic of stages instead, with stage 0 (Ready, at most size M) naming the exact files; stages 1 and up
    are filed from stage 0's table once it closes, by the usual filing procedure. A finding on one of the row's
    files is then held under the rewrite story or stage 0 and files no patch story of its own, except a P0 there,
    which gets one story saying its patch is temporary."""
    _owner(led, session)
    _driven(session)
    _epic_number(epic)
    config, repo = _slug(led["target"])
    _crossed(led, "run verdicts first, which crosses the findings")
    _judged(led, "run verdicts for them")
    design = design or []
    for i, row in enumerate(design):
        need = ("label",) if row.get("label") == "keep" else DESIGN_KEYS
        if lack := [k for k in need if not row.get(k)]:
            raise Refused(f"design row {i} lacks {', '.join(lack)}. Fix: give each row {', '.join(DESIGN_KEYS)}")
    rewrites = led.setdefault("rewrites", {})
    stage_epics = led.setdefault("stage_epics", {})
    plan, filed, opened, deletions, failed = group(led["findings"]), [], [], [], False
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory() as tmp:
        text = Path(tmp) / "story.md"
        try:
            for i, row in enumerate(design):
                key = str(i)
                if key in rewrites or dry_run or row["label"] == "keep":
                    continue
                title = (row.get("title") or f"{row['label'].capitalize()} {row['what']}")[:80]
                target = _epic_for(led, path, repo, epic, "P1", opened)
                size = _design_size(led["target"], row["files"])
                if size in ("L", "XL"):
                    stage_title = f"Stage {title}"[:80]
                    if key not in stage_epics:  # recorded before stage 0 files, so a rerun reuses it
                        stage_epics[key] = _file_design_story(text, stage_title, _stage_epic_body(row, size),
                                                              led["target"], repo, target)
                        save(path, led)
                    stage_epic = stage_epics[key]
                    opened.append((stage_epic, "P1", size))
                    number = _file_design_story(text, title, _stage0_body(stage_epic, row),
                                                led["target"], repo, stage_epic)
                    rewrites[key] = number
                    save(path, led)
                    filed.append((number, "P1", "S"))
                    print(f"filed #{stage_epic} as a stage epic ({size}) and #{number} as its stage 0 "
                          f"(design row {i}, Ready)")
                    continue
                number = _file_design_story(text, title, _removed_body(target, row), led["target"], repo, target)
                rewrites[key] = number
                save(path, led)
                deletions.append((number, "P1", "M"))
                print(f"filed #{number} {title} (design row {i}, Backlog)")
            for f in plan:
                title = _clean(f["defect"]).rstrip(".")  # cut at a word to 80 characters
                title = title[:80].rsplit(" ", 1)[0] if len(title) > 80 else title
                files = list(dict.fromkeys(_path(w) for w in f["where"]))
                row_i = _design_match(design, files) if design and not dry_run else None
                rewrite = rewrites.get(str(row_i)) if row_i is not None else None
                if rewrite and f["priority"] != "P0":
                    file_issue(led, session, f["id"], rewrite)
                    save(path, led)
                    print(f"{f['id']} held by rewrite #{rewrite}, no patch story filed")
                    continue
                target = epic if dry_run else _epic_for(led, path, repo, epic, f["priority"], opened)
                _check(led, config, repo, text, f, files, title, target, rewrite=rewrite)
                if dry_run:
                    print(f"{f['id']} | {_folder(f)} | {title} | {f['priority']} | {_size(f)} | {', '.join(files)}")
                    continue
                number = _file(repo, target, title, text)
                file_issue(led, session, f["id"], number)
                save(path, led)
                filed.append((number, f["priority"], _size(f)))
                print(f"filed #{number} {title} ({f['id']}, {f['priority']}, {_size(f)})")
        except BaseException:
            failed = True
            raise
        finally:
            _batch(config, led["target"], filed, opened, deletions, failed)
    verb = "planned, nothing filed (dry run)" if dry_run else f"filed, {len(filed) + len(deletions)} issues"
    print(f"stories: {len(plan)} {verb}, {len(plan)} findings, {time.perf_counter() - t0:.2f}s")


def _report_cli(path, led, opts, flags):
    """The report: the verifier's brief or the full report."""
    session = opts.get("session", "")
    if "--brief" in flags:
        print(brief(led, session, opts.get("epic", "")))
        return 0
    if "--full" in flags:
        _driven(session)
        prose_path = opts.get("prose", "")
        if not Path(prose_path).exists():
            keys = ", ".join((*PROSE, *LENSES))
            raise Refused(f"no prose file {prose_path!r}. Fix: write the prose as JSON"
                          f" with the keys {keys}")
        prose = json.loads(Path(prose_path).read_text(encoding="utf-8"))
        t0 = time.perf_counter()
        target = opts.get("target") or led["target"]
        print(audit.steps_line(session))
        print(report_full(led, session, prose, target))
        _save_record(path, led, target)
        issues = {f["issue"] for f in led["findings"] if f["issue"]}
        if "--final" in flags:
            Path(path).unlink()
        print(f"report: {len(led['findings'])} findings, {len(issues)} issues, "
              f"{time.perf_counter() - t0:.2f}s", file=sys.stderr)
        return 0
    raise Refused("report needs --brief or --full. Fix: pass one of them")


def _ledger_cmd(path, led, cmd, opts, flags):
    """The commands that change the ledger; main saves it after each one runs."""
    if cmd == "add":
        items = [opts]
        if "from" in opts:
            items = json.loads(Path(opts["from"]).read_text(encoding="utf-8"))
        ids = [add(led, opts.get("chunk", ""), item) for item in items]
        print(" ".join(ids))
    elif cmd == "done":
        done(led, opts.get("chunk", ""))
        print(f"chunk {opts.get('chunk')} done")
    elif cmd == "cross":
        merges, checks = cross(led, opts.get("session", ""))
        for old, new in merges:
            print(f"merged {old} into {new}")
        for c in checks:
            print(c)
        print(f"cross pass: {len(merges)} merged, {len(led['findings'])} findings, "
              f"{len(checks)} rule check(s)")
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
    flags = {a for a in rest if a in ("--dry-run", "--full", "--brief", "--final")}
    rest = [a for a in rest if a not in flags]
    opts = {rest[i][2:]: rest[i + 1] for i in range(0, len(rest) - 1, 2) if rest[i].startswith("--")}
    try:
        if cmd == "start":
            start(path, opts.get("target", ""), opts.get("coordinator", ""), [c for c in opts.get("chunks", "").split(",") if c])
            print(f"ledger started at {path}")
            return 0
        led = load(path)
        if cmd == "report":
            return _report_cli(path, led, opts, flags)
        if cmd not in ("add", "done", "cross", "verdict", "file", "verdicts", "stories"):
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
