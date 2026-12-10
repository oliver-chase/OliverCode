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
    findings.py LEDGER file --session S --id F3 --issue 812
    findings.py LEDGER report --session S                  # one Findings table in one priority order
    findings.py LEDGER report --brief --session S --epic N  # the verifier's brief
    findings.py LEDGER verdicts --from FILE --claims DIR --session S   # lines `ID | status | P | what I ran | fix`, claims DIR/ID.txt
    findings.py LEDGER stories --epic N --session S [--dry-run]        # file each group of confirmed findings as a story
    findings.py LEDGER style --epic N --session S [--dry-run]  # file each --style breach, no reader
    findings.py LEDGER report --full --session S --prose PROSE.json [--target TARGET] [--final]
        # the report, delete ledger if --final

LEDGER is one JSON file for the whole audit, outside every repo: ~/.olivercode/audits/<owner>__<repo>/AUDIT-FINDINGS.json.
Ids run F1, F2 and so on across every chunk, and the scale is P0, P1 and P2 from SKILL.md. Only the
coordinator named at start runs cross, file, verdicts, stories, style and report. Cross waits only
for a chunk that holds a finding and is not done, so one batch's verdicts and filing do not wait
on a later, still-reading batch. The report --full prints the report and optionally
deletes the ledger.

For reading in waves (SKILL.md step 3): Run `audit_ledger.py <target> --batches 3000` to split
files into batches of ~3,000 lines (with `--all` for everything). Ask owner for AUDIT_READER_LIMIT
(1-12, default 1). Before each wave run `load_guard.py` to check readers allowed; on exit 2, wait
five minutes and retry. After each reader returns, run `findings.py LEDGER verdicts` to record
verdicts, then `audit_ledger.py <target> --mark FILE` to mark the batch filed.

For verification (SKILL.md step 4): Before readers start, run
`audit_ledger.py <target> --check-claim FILE --claim TEXT` to drop earlier rejections. Run
`findings.py LEDGER verdicts --from FILE --claims DIR --session S` to record verdicts. Run
`findings.py LEDGER report --brief --session S --epic N` for the reader's brief. File each
verdict with `findings.py LEDGER file --session S --id F3 --issue 812`. Run `findings.py LEDGER
reject FILE --claim TEXT` for rejected findings.

Exit 1 on a refusal, with the reason. Tests: python3 -m unittest test_findings
"""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import findings_report
import findings_stories
from check_report import LENSES

ROOT = Path(__file__).resolve().parents[3]
SCALE = ("P0", "P1", "P2")
SUB_ISSUE_LIMIT = 100  # GitHub refuses the 101st sub-issue of one epic
VERDICTS = ("confirmed", "unproven", "rejected")
FIELDS = ("lens", "priority", "where", "defect", "evidence", "fix")
PROSE = ("what it is", "goal", "size today", "cuts", "outcomes", "read and unknown", "engine parts")
# a test cut's fix names each duplicate FILE::test or FILE::Class::test, then the test kept for it
CUT = re.compile(r"([\w./-]+\.py::[\w:]+).*?([\w./-]+\.py::[\w:]+)", re.S)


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


def add(led, chunk, item):
    if chunk not in led["chunks"]:
        raise Refused(f"unknown chunk {chunk!r}. Fix: use one of {', '.join(led['chunks'])}")
    if led["cross"]:
        raise Refused("the cross-cutting pass already ran. Fix: the coordinator adds late findings to its report")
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


def _absorb(keep, other, led):
    keep["priority"] = min((p for p in (keep["priority"], other["priority"]) if p), default=None)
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
        keys = [("defect", _norm(f["defect"]))] + [("where", f["lens"], w) for w in f["where"]]
        if f["rule"]:
            keys.append(("rule", _norm(f["rule"])))
        target = next((by_key[k] for k in keys if k in by_key), None)
        if target is None:
            kept.append(f)
            target = f
        else:
            _absorb(target, f, led)
            merges.append((f["id"], target["id"]))
        for k in keys + [("where", target["lens"], w) for w in target["where"]]:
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
    and carries no priority, rejected leaves the board and the report."""
    _owner(led, session)
    if not led["cross"]:
        raise Refused("the cross-cutting pass has not run. Fix: run cross first, so each merged finding gets one verdict")
    row = next((f for f in led["findings"] if f["id"] == led["merged"].get(fid, fid)), None)
    if row is None:
        raise Refused(f"no finding {fid}")
    if not reader.strip() or reader in row["chunks"] or reader == row.get("author"):
        raise Refused(f"reader {reader!r} wrote or has not been named for {row['id']}. Fix: a fresh reader who did not write it gives the verdict")
    if status not in VERDICTS:
        raise Refused(f"status {status!r} is not a verdict. Fix: use confirmed, unproven or rejected")
    if status == "unproven" and not blocker.strip():
        raise Refused("an unproven finding names its blocker. Fix: pass --blocker with what stopped the proof")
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


def file_issue(led, session, fid, issue):
    _owner(led, session)
    if not led["cross"]:
        raise Refused("the cross-cutting pass has not run. Fix: run cross first, so no duplicate is filed")
    fid = led["merged"].get(fid, fid)
    row = next((f for f in led["findings"] if f["id"] == fid), None)
    if row is None:
        raise Refused(f"no finding {fid}")
    if (row["verdict"] or {}).get("status") != "confirmed":
        raise Refused(f"{fid} is not confirmed. Fix: a fresh reader gives it a verdict first, and only a confirmed finding is filed")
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


def _slug(target):
    """The config file and the repo slug of a target, read from its docs/backlog-config.json."""
    config = Path(target) / "docs" / "backlog-config.json"
    if not config.exists():
        raise Refused(f"no backlog config at {config}. Fix: set the ledger's target to a repo with docs/backlog-config.json")
    cfg = json.loads(config.read_text(encoding="utf-8"))
    return config, f"{cfg['repoOwner']}/{cfg['repoName']}"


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
    if live:
        led["cross"] = False
    for r in live:
        chunk = r["id"].split("-")[0]
        led["chunks"].setdefault(chunk, {"done": True})["done"] = True
        item = {"lens": r["lens"], "priority": r["priority"], "where": r["where"],
                "defect": r["text"], "evidence": r["ran"], "fix": r["fix"], "claim": r["id"]}
        r["new"] = add(led, chunk, item)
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


def _report_cli(path, led, opts, flags):
    """The report: the verifier's brief, the full report, or the Findings table."""
    session = opts.get("session", "")
    if "--brief" in flags:
        print(findings_report.brief(led, session, opts.get("epic", "")))
        return 0
    if "--full" in flags:
        prose_path = opts.get("prose", "")
        if not Path(prose_path).exists():
            keys = ", ".join((*PROSE, *LENSES))
            raise Refused(f"no prose file {prose_path!r}. Fix: write the prose as JSON"
                          f" with the keys {keys}")
        prose = json.loads(Path(prose_path).read_text(encoding="utf-8"))
        t0 = time.perf_counter()
        target = opts.get("target") or led["target"]
        print(findings_report.report_full(led, session, prose, target))
        findings_report._save_record(path, led, target)
        issues = {f["issue"] for f in led["findings"] if f["issue"]}
        if "--final" in flags:
            Path(path).unlink()
        print(f"report: {len(led['findings'])} findings, {len(issues)} issues, "
              f"{time.perf_counter() - t0:.2f}s", file=sys.stderr)
        return 0
    print(findings_report.report(led, session))
    return 0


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
        print(f"{fid} {opts['status']}")
    elif cmd == "file":
        fid = file_issue(led, opts.get("session", ""), opts.get("id", ""), opts.get("issue", "0"))
        print(f"{fid} filed as #{str(opts.get('issue')).lstrip('#')}")
    elif cmd == "verdicts":
        t0 = time.perf_counter()
        counts, remembered = verdicts(led, opts.get("session", ""), opts.get("from", ""),
                                      opts.get("claims", ""))
        print(f"verdicts: {sum(counts.values())} lines, {counts['confirmed']} confirmed, "
              f"{counts['unproven']} unproven, {counts['rejected']} rejected "
              f"({remembered} remembered), "
              f"{time.perf_counter() - t0:.2f}s")
    elif cmd in ("stories", "style"):
        file = findings_stories.stories if cmd == "stories" else findings_stories.style_stories
        file(path, led, opts.get("session", ""), opts.get("epic", ""), dry_run="--dry-run" in flags)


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
        if cmd not in ("add", "done", "cross", "verdict", "file", "verdicts", "stories", "style"):
            print(__doc__.strip())
            return 2
        _ledger_cmd(path, led, cmd, opts, flags)
        save(path, led)
        return 0
    except Refused as e:
        print(f"REFUSED: {e}")
        return 1


if __name__ == "__main__":
    import findings  # run as the module, so the modules it imports share its Refused
    sys.exit(findings.main(sys.argv))
