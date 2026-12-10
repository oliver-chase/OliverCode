#!/usr/bin/env python3
"""The findings ledger of a chunked audit: every chunk writes here, and one coordinator files and reports.

Usage:
    findings.py LEDGER start --target T --coordinator S --chunks a,b,c
    findings.py LEDGER add --chunk C --lens L --priority P1 --where file:line --defect TEXT --evidence TEXT --fix TEXT [--rule KEY] [--author S]
    findings.py LEDGER add --chunk C --from FILE.json      # a list of objects with the same fields
    findings.py LEDGER done --chunk C
    findings.py LEDGER cross --session S                   # merge duplicates and rules broken in more than one chunk
    findings.py LEDGER verdict --session S --id F3 --reader R --status confirmed|unproven|rejected [--priority P1] [--blocker TEXT]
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

Exit 1 on a refusal, with the reason.
Tests: python3 -m unittest test_findings
"""
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from _fleet import BACKLOG_SKILL
from check_report import LENSES

ROOT = Path(__file__).resolve().parents[3]
SCALE = ("P0", "P1", "P2")
SUB_ISSUE_LIMIT = 100  # GitHub refuses the 101st sub-issue of one epic
VERDICTS = ("confirmed", "unproven", "rejected")
FIELDS = ("lens", "priority", "where", "defect", "evidence", "fix")
PROSE = ("what it is", "goal", "size today", "cuts", "outcomes", "read and unknown", "engine parts")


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


def verdict(led, session, fid, reader, status, priority="", blocker=""):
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
        row["priority"] = priority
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


TABLE_HEAD = ["| Lens | Priority | Id | Where | Defect | Evidence | Fix | Issue |", "|---|---|---|---|---|---|---|---|"]


def _row(lens, priority, ids, where, defect, evidence, fix, issue):
    """One row of the Findings table, each cell escaped and on one line."""
    return f"| {lens.capitalize()} | {priority} | {ids} | {_cell(where)} | {_cell(defect)} | {_cell(evidence)} | {_cell(fix)} | {issue} |"


def _unproven_row(f):
    """The Findings row of an unproven finding: its blocker where the priority goes, and no issue."""
    return (f"| {f['lens'].capitalize()} | Unproven, no priority | {f['id']} | {_cell(', '.join(f['where']))} | "
            f"{_cell(f['defect'])} | Blocker: {_cell(f['verdict']['blocker'])} | | |")


# shortcut: no script for leftovers, so it needs a reader batch; upgrade if legacy becomes a gate
SCRIPT_RUNS = {"over-engineering and unused parts": "sweep.py", "test necessity": "cut_measure.py"}


def _flagged(script, out):
    """The rows of a script's output that name a finding: every sweep row but its debt
    rows (listed, never candidates), and of cut_measure only the test rows with a
    repeated, text-only or doc-reading count, since its other rows measure commits."""
    lines = out.splitlines()
    if script == "cut_measure.py":
        return [l for l in lines if l.startswith("test\t") and any(int(n) for n in l.split("\t")[4:7])]
    return [l for l in lines if not l.startswith(("debt:", "debt "))]


def _clean_rows(target, chunks):
    """A Checked row for each lens: the batches that read it, or for a script lens its run's count of flagged rows. Each script
    runs once. A script lens with a flagged row gets no clean row, so the owner judges that row and the report refuses until then."""
    rows, counts = {}, {}
    batches = ", ".join(f"batch {i}" for i in range(1, len(chunks) + 1))
    for lens in LENSES:
        if lens not in SCRIPT_RUNS:
            rows[lens] = f"| {lens.capitalize()} | Checked, nothing found in {batches} | | | | | | |"
            continue
        script = SCRIPT_RUNS[lens]
        if script not in counts:
            counts[script] = len(_flagged(script, run([sys.executable, str(ROOT / "skills/audit/scripts" / script), target]).stdout))
        if not counts[script]:
            rows[lens] = f"| {lens.capitalize()} | Checked, nothing found by {script}, 0 rows | | | | | | |"
    return rows


def _ready(led, session):
    """The checks report and report --full share: the coordinator, the cross pass, a verdict on each finding, an issue on each confirmed one."""
    _owner(led, session)
    if not led["cross"]:
        raise Refused("the cross-cutting pass has not run. Fix: run cross first")
    unjudged = [f["id"] for f in led["findings"] if not f.get("verdict")]
    if unjudged:
        raise Refused(f"findings with no verdict: {', '.join(unjudged)}. Fix: a fresh reader confirms, rejects or marks each one unproven")
    unfiled = [f["id"] for f in led["findings"] if f["verdict"]["status"] == "confirmed" and not f["issue"]]
    if unfiled:
        raise Refused(f"findings with no issue: {', '.join(unfiled)}. Fix: file each one")


def report(led, session):
    """One Findings table in one priority order, every lens named, ready for the report's Findings section."""
    _ready(led, session)
    unproven = [f for f in led["findings"] if f["verdict"]["status"] == "unproven"]
    order = sorted((f for f in led["findings"] if f["verdict"]["status"] == "confirmed"), key=lambda f: (f["priority"], int(f["id"][1:])))
    lines = list(TABLE_HEAD)
    for f in order:
        lines.append(_row(f["lens"], f["priority"], f["id"], ", ".join(f["where"]), f["defect"], f["evidence"], f["fix"], f"#{f['issue']}"))
    lines += [_unproven_row(f) for f in unproven]
    seen = {f["lens"] for f in order + unproven}
    lines += [row for lens, row in _clean_rows(led["target"], led["chunks"]).items() if lens not in seen]
    return "\n".join(lines)


def _owner_held(target):
    """The owner-held kinds in the target's backlog config, which a verifier leaves to the owner."""
    config = Path(target) / "docs" / "backlog-config.json"
    cfg = json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
    if not cfg.get("ownerHeld"):
        raise Refused(f"no ownerHeld list in {config}. Fix: name the owner-held kinds there")
    return cfg["ownerHeld"]


def brief(led, session, epic):
    """The verifier's brief, given to each fresh reader with its claim and code: the repeat rule
    with the epic's issue range, the owner-held kinds, the reading-only rule and each finding's
    state."""
    _owner(led, session)
    if not str(epic).isdigit():
        raise Refused(f"epic {epic!r} is not an issue number. Fix: pass --epic N")
    held = _owner_held(led["target"])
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


def run(args, cwd=None, input=None):
    """Every command this module starts goes through here, so a test can answer gh and the gates without a network."""
    return subprocess.run(args, cwd=cwd, input=input, capture_output=True, text=True)


def _clean(text):
    """One line of story text: backticks become quotes, file:line becomes the file and <word> the word, since check_story_format
    refuses line numbers and unfilled placeholders."""
    text = " ".join(text.replace("`", '"').split())
    text = re.sub(r"<(\w+)>", r"\1", re.sub(r"(\.\w+):\d+\b", r"\1", text))
    return re.sub(r"\blines? \d+\b", "line", text, flags=re.I)


def _path(where):
    return where.rsplit(":", 1)[0]


def group(findings):
    """Confirmed findings to stories: one top folder and one lens each, at most 5 files and 9
    findings per story. A P0 or P1 finding, or one whose fix splits a file, is its own story, so
    a safety fix or a split never waits on small fixes beside it.
    shortcut: the word split also matches a fix that splits a string, upgrade when a fix names
    its file apart from its words"""
    by = {}
    for f in sorted((f for f in findings if (f["verdict"] or {}).get("status") == "confirmed" and not f["issue"]),
                    key=lambda f: (_folder(f), f["lens"], int(f["id"][1:]))):
        alone = f["priority"] in ("P0", "P1") or re.search(r"\bsplit", f["fix"], re.I)
        by.setdefault((_folder(f), f["lens"], f["id"] if alone else ""), []).append(f)
    stories = []
    for fs in by.values():
        cur, files = [], []
        for f in fs:
            fl = list(dict.fromkeys(_path(w) for w in f["where"]))
            merged = files + [x for x in fl if x not in files]
            if cur and (len(merged) > 5 or len(cur) >= 9):
                stories.append((cur, files)); cur, merged = [], fl
            cur.append(f); files = merged
        if cur:
            stories.append((cur, files))
    return stories


def _folder(f):
    top = _path(f["where"][0])
    return top.split("/")[0] if "/" in top else "."


def _size_pri(cur):
    """A story's priority, the highest of its findings, and its size: XS for one finding, S for up to three, else M."""
    return min(f["priority"] for f in cur), "XS" if len(cur) == 1 else "S" if len(cur) <= 3 else "M"


def body(epic, cur, files, near=(), new=(), lens=None):
    """The story body. `near` names the open stories sharing a file, as Related, not blockers.
    `new` names the files it creates. `lens` marks a breach cut_measure.py's style check files
    directly: the coverage line names it and that no reader or verifier ran, since the measure
    alone proves the breach."""
    pri, size = _size_pri(cur)
    head = _clean(cur[0]["defect"])
    scen = "".join(f"  Scenario: Finding {f['id']} is fixed\n    Given the audit's finding {f['id']}: {_clean(f['defect'])} {_clean(f['evidence'])}\n"
                   f"    When the builder applies the fix\n    Then {_clean(f['fix'])}\n\n" for f in cur)
    nums = ", ".join(f"#{n}" for n in near)
    checked = (f"the open-story check at filing names {nums} on the same files, as related"
               if near else "the open-story check at filing finds none that covers it")
    related = f"Related: {nums} (Files area overlaps)\n" if near else ""
    fit = (f"Fit: no existing file fits {', '.join(new)}, so the fix adds {'that file' if len(new) == 1 else 'those files'}." if new
           else f"Fit: extends the existing code in {', '.join(files)} and adds no file.")
    creates = f"Creates: {', '.join(new)}\n" if new else ""
    coverage = (f"cut_measure.py --style flags this breach directly under the {lens} lens, so no "
                f"reader or verifier was spent on it. second opinion skipped: the measure is "
                f"deterministic and reproducible" if lens else
                f"the audit verified each defect by running it or reading the code "
                f"(findings {', '.join(f['id'] for f in cur)}); "
                f"{checked}. second opinion skipped: the verifier's run is the second reading")
    return (f"**As the owner**, I want {head.rstrip('.')} fixed, so that the audit's finding does not return.\n\n"
            f"```gherkin\nFeature: {head[:70]}\n{scen.rstrip()}\n```\n\n"
            f"Epic: #{epic}\nBlocked by: none.\n{related}"
            f"Priority: {pri}. Size: {size}. Work type: Story.\n\n"
            f"Existing coverage checked: {coverage}.\n\n"
            f"{fit}\n\nRepeatable: no: one set of defects, one fix.\n\nLeft out: Anything beyond the findings named.\n\n"
            f"{creates}Files area: {', '.join(files)}\n")


def _slug(target):
    """The config file and the repo slug of a target, read from its docs/backlog-config.json."""
    config = Path(target) / "docs" / "backlog-config.json"
    if not config.exists():
        raise Refused(f"no backlog config at {config}. Fix: set the ledger's target to a repo with docs/backlog-config.json")
    cfg = json.loads(config.read_text(encoding="utf-8"))
    return config, f"{cfg['repoOwner']}/{cfg['repoName']}"


def _gate(cmd, what, cwd):
    try:
        r = run(cmd, cwd=cwd)
    except OSError as e:
        raise Refused(f"{what} did not run ({e}). Fix: install the tool, then run again")
    if r.returncode != 0:
        raise Refused(f"{what} refused: {(r.stdout + r.stderr).strip()}. Fix: change the story body, then run again")
    return r.stdout


def _near(text, title, cwd):
    """The open stories that share a file with a body, read from the format check's `MISSING Open story #N` lines, so the body
    can name them as related. A check that cannot run gives none; the gate after it says why."""
    try:
        out = run([sys.executable, str(BACKLOG_SKILL / "scripts/check_story_format.py"), str(text), "--title", title, "--new"], cwd=cwd).stdout
    except OSError:
        return []
    return sorted({int(n) for n in re.findall(r"^MISSING Open story #(\d+)", out, re.M)})


def _epic_for(led, path, repo, epic, pri, size, opened):
    """The epic a story files under: the parent while it has room, else its part-2 epic. A full epic opens its part once and
    the ledger's parts keep it, so a stopped run reuses it. A new epic is added to opened as (number, pri, size) for the board."""
    parts = led.setdefault("parts", {})
    cur = str(epic)
    while True:
        r = run(["gh", "api", f"repos/{repo}/issues/{cur}"])
        if r.returncode != 0:
            raise Refused(f"gh could not read #{cur}: {r.stderr.strip()}. Fix: check gh auth, then run again")
        info = json.loads(r.stdout or "{}")
        if (info.get("sub_issues_summary") or {}).get("total", 0) < SUB_ISSUE_LIMIT:
            return cur
        nxt = parts.get(cur)
        if nxt is None:
            n = len(parts) + 2
            r = run(["gh", "api", "-X", "POST", f"repos/{repo}/issues", "-f", f"title={info.get('title', '')} (part {n})",
                     "-f", f"body=Part {n} of #{cur}, which holds GitHub's limit of {SUB_ISSUE_LIMIT} sub-issues.\n\n{info.get('body') or ''}",
                     "--jq", ".number"])
            if r.returncode != 0:
                raise Refused(f"gh could not open part {n} of #{cur}: {r.stderr.strip()}. Fix: check gh auth, then run again")
            nxt = r.stdout.strip()
            parts[cur] = nxt
            save(path, led)  # before the comment, so a failed comment does not open a second part
            opened.append((int(nxt), pri, size))
            c = run(["gh", "api", "-X", "POST", f"repos/{repo}/issues/{cur}/comments",
                     "-f", f"body=Full at {SUB_ISSUE_LIMIT} sub-issues: new stories continue under #{nxt}."])
            if c.returncode != 0:
                raise Refused(f"part {n} is #{nxt}, but the comment on #{cur} failed: {c.stderr.strip()}. Fix: comment on #{cur} by hand, then run again")
            print(f"opened part {n} as #{nxt} for #{cur}: it holds {SUB_ISSUE_LIMIT} sub-issues")
        cur = str(nxt)


def _file_each(led, path, config, repo, epic, plan, dry_run, lens, mark):
    """File each (group, files) pair in plan under epic: a format/repo/fit check, then a dry-run
    print or a post followed by mark(group, number). A failure partway still reaches _batch, so
    stories already filed keep their board fields. Returns the filed (number, priority, size) rows
    and the run's start time, for the caller's own summary line."""
    t0, filed, opened, failed = time.perf_counter(), [], [], False
    with tempfile.TemporaryDirectory() as tmp:
        try:
            for cur, files in plan:
                title = _title(cur)
                pri, size = _size_pri(cur)
                target = epic if dry_run else _epic_for(led, path, repo, epic, pri, size, opened)
                text = Path(tmp) / "story.md"
                _check(led, config, repo, text, cur, files, title, target, lens)
                ids = ", ".join(f["id"] for f in cur)
                if dry_run:
                    print(f"{ids} | {_folder(cur[0])} | {title} | {pri} | {size} | {', '.join(files)}")
                    continue
                number = _file(repo, target, title, text)
                mark(cur, number)
                save(path, led)
                filed.append((number, pri, size))
                print(f"filed #{number} {title} ({ids}, {pri}, {size})")
        except BaseException:
            failed = True
            raise
        finally:
            _batch(config, led, filed, opened, failed)
    return filed, t0


def stories(path, led, session, epic, dry_run=False):
    """File each group as a story under the epic, after the backlog's format, guard and fit
    checks, then set its fields. A finding that already holds an issue is skipped, so a stopped
    run continues where it ended. An epic at its sub-issue limit takes the story under its
    part-2 epic instead."""
    config, repo, plan = _preflight(led, session, epic)

    def mark(cur, number):
        for f in cur:
            file_issue(led, session, f["id"], number)

    filed, t0 = _file_each(led, path, config, repo, epic, plan, dry_run, None, mark)
    _summary("stories", len(plan), filed, sum(len(cur) for cur, _ in plan), dry_run, t0)
    return len(plan)


def _preflight_common(led, session, epic):
    """Owner, epic number and repo slug checks shared by every filing entry point."""
    _owner(led, session)
    if not str(epic).isdigit():
        raise Refused(f"epic {epic!r} is not an issue number. Fix: pass --epic N")
    return _slug(led["target"])


def _preflight(led, session, epic):
    """The config, repo slug and groups of a run, after the checks that refuse before filing."""
    config, repo = _preflight_common(led, session, epic)
    if not led["cross"]:
        raise Refused("the cross-cutting pass has not run. "
                      "Fix: run verdicts first, which crosses the findings")
    unjudged = [f["id"] for f in led["findings"] if not f.get("verdict")]
    if unjudged:
        raise Refused(f"findings with no verdict: {', '.join(unjudged)}. "
                      "Fix: run verdicts for them")
    return config, repo, group(led["findings"])


def _title(cur):
    """The story's title: its first finding's defect, cut at a word to 80 characters."""
    title = _clean(cur[0]["defect"]).rstrip(".")
    return title[:80].rsplit(" ", 1)[0] if len(title) > 80 else title


def _summary(label, n, filed, grouped, dry_run, t0, unit="findings"):
    verb = "planned, nothing filed (dry run)" if dry_run else f"filed, {len(filed)} issues"
    print(f"{label}: {n} {verb}, {grouped} {unit}, {time.perf_counter() - t0:.2f}s")


def _extract_files_from_text(text):
    """Extract file paths from text that look like filenames with known extensions."""
    exts = "py|md|json|txt|js|ts|jsx|tsx|css|html|xml|yaml|yml|sh|bash|rb|go|rs|java|cpp|c|h|hpp"
    pattern = rf'[a-zA-Z_][\w\-./]*\.(?:{exts})'
    return set(re.findall(pattern, text))


def _check(led, config, repo, text, cur, files, title, target, lens=None):
    """Write the body, run its format, repo name and board fit checks; the first refusal raises."""
    fix_files = set()
    for f in cur:
        fix_files.update(_extract_files_from_text(f["fix"]))
    all_files = list(dict.fromkeys(files + sorted(fix_files - set(files))))
    new = [f for f in all_files if not (Path(led["target"]) / f).exists()]
    text.write_text(body(target, cur, all_files, new=new, lens=lens), encoding="utf-8")
    near = _near(text, title, led["target"])
    if near:
        text.write_text(body(target, cur, all_files, near, new, lens=lens), encoding="utf-8")
    _gate([sys.executable, str(BACKLOG_SKILL / "scripts/check_story_format.py"), str(text),
           "--title", title, "--new"], f"{title}: story format", led["target"])
    _gate([sys.executable, str(ROOT / "scripts/lib/repo_name_guard.py"), "--text-file", str(text),
           "--repo", repo], f"{title}: repo name check", led["target"])
    fit = _gate(["olivercode", "board", "fit", str(text), "--title", title,
                 "--config", str(config)], f"{title}: board fit", led["target"])
    if fit.strip():
        print(fit.strip())


def _file(repo, target, title, text):
    """Post the story and link it under target as a sub-issue. Returns the issue number filed."""
    r = run(["gh", "api", "-X", "POST", f"repos/{repo}/issues", "-f", f"title={title}",
             "-F", f"body=@{text}", "--jq", '"\\(.number) \\(.id)"'])
    if r.returncode != 0:
        raise Refused(f"gh could not file {title!r}: {r.stderr.strip()}. "
                      f"Fix: check gh auth, then run again")
    number, ident = r.stdout.split()
    sub = run(["gh", "api", "-X", "POST", f"repos/{repo}/issues/{target}/sub_issues",
               "-F", f"sub_issue_id={ident}"])
    if sub.returncode != 0:
        raise Refused(f"#{number} is filed but not linked to #{target}: {sub.stderr.strip()}. "
                      f"Fix: link it by hand, then run again")
    return int(number)


def _batch(config, led, filed, opened, failed):
    """Set the fields of the filed stories and parts. An earlier error is the one reported."""
    if not (filed or opened):
        return

    def row(n, p, s, status, kind):
        f = {"status": status, "priority": p, "size": s, "workType": kind}
        return {"number": n, "fields": f}

    ready = [row(*x, "Ready", "Story") for x in filed]
    backlog = [row(*x, "Backlog", "Epic") for x in opened]
    cmd = [sys.executable, str(BACKLOG_SKILL / "scripts/batch_project.py"), "--config", str(config)]
    r = run(cmd + ["--input", "-"], cwd=led["target"],
            input=json.dumps({"issues": ready + backlog}))
    if r.returncode != 0:
        msg = (f"batch_project did not set the fields: {(r.stdout + r.stderr).strip()}. "
               "Fix: the stories are filed; run batch_project for them")
        if failed:  # an earlier error is the one reported; this one goes to stderr
            print(f"REFUSED: {msg}", file=sys.stderr)
        else:
            raise Refused(msg)


LEAN_LENS = "lean baseline"


def style_groups(target, filed):
    """Every breach cut_measure.py --style lists against docs/LIMITS.json, as story groups of at
    most 5 files each, one group per folder and measure. A file:measure pair already a key of
    `filed` is skipped, so a later run does not refile a breach it already holds a story for."""
    cmd = [sys.executable, str(ROOT / "skills/audit/scripts/cut_measure.py"), "--style", target]
    out = run(cmd).stdout
    by, n = {}, 0
    for p in (l.split("\t") for l in out.splitlines()):
        if p[0] != "style":
            continue
        measure, figure, limit, files = p[1], p[2], p[3], p[4:]
        for f in files:
            key = f"{f}|{measure}"
            if key in filed:
                continue
            n += 1
            row = {"id": f"S{n}", "key": key, "where": [f], "priority": "P2",
                   "defect": f"{f} breaks the {measure} baseline: {figure} against the limit {limit}",
                   "evidence": f"cut_measure.py --style {target} lists {f} under {measure}",
                   "fix": f"bring {f} under the {measure} limit of {limit}"}
            by.setdefault((_folder(row), measure), []).append(row)
    return [rows[i:i + 5] for rows in by.values() for i in range(0, len(rows), 5)]


def style_stories(path, led, session, epic, dry_run=False):
    """File every cut_measure.py --style breach as its own story, grouped by folder and measure
    under the lean baseline lens: the measure alone proves the breach, so no reader or verifier is
    spent on it. A breach already filed stays a key of led["lean"], so a later run skips it."""
    config, repo = _preflight_common(led, session, epic)
    filed_map = led.setdefault("lean", {})
    groups = style_groups(led["target"], filed_map)
    plan = [(cur, [r["where"][0] for r in cur]) for cur in groups]

    def mark(cur, number):
        for r in cur:
            filed_map[r["key"]] = number

    filed, t0 = _file_each(led, path, config, repo, epic, plan, dry_run, LEAN_LENS, mark)
    _summary("style", len(groups), filed, sum(len(cur) for cur in groups), dry_run, t0, "breaches")
    return len(groups)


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


def _findings_lines_full(prose, by_issue, unproven, target, led):
    """The Findings section for each lens: prose, table with issues and unproven findings."""
    findings_lines = []
    clean = _clean_rows(target, led["chunks"])
    for lens in LENSES:
        findings_lines += ["", prose[lens], ""]
        rows = list(TABLE_HEAD)
        for issue, fs in sorted(by_issue.items()):
            mine = [f for f in fs if f["lens"] == lens]
            if mine:
                rows.append(_row(lens, min(f["priority"] for f in mine), ", ".join(f["id"] for f in mine),
                                 ", ".join(dict.fromkeys(w for f in mine for w in f["where"])), "; ".join(f["defect"] for f in mine),
                                 "; ".join(f["evidence"] for f in mine), "; ".join(f["fix"] for f in mine), f"#{issue}"))
        rows += [_unproven_row(f) for f in unproven if f["lens"] == lens]
        if len(rows) == 2 and lens in clean:
            rows.append(clean[lens])
        findings_lines += rows
    return findings_lines


def _board_and_coverage(by_issue, unproven, state):
    """Build board and coverage tables from issues and unproven findings."""
    board = ["| Story | Why | Priority | Size | Status |", "|---|---|---|---|---|"]
    coverage = ["| Issue | Findings | Status |", "|---|---|---|"]
    for issue, fs in sorted(by_issue.items()):
        pri, size = _size_pri(fs)
        status = state.get(issue, "Not found")
        board.append(f"| #{issue} | {_cell(fs[0]['defect'])[:160]} | {pri} | {size} | {status} |")
        claims = ", ".join(f.get("claim") or f["id"] for f in fs)
        coverage.append(f"| #{issue} | {_cell(claims)} | {status} |")
    for f in unproven:
        claim = f.get("claim") or f["id"]
        blocker = _cell(f["verdict"]["blocker"])
        coverage.append(f"| {_cell(claim)} | Unproven: {blocker} | unproven, not filed |")
    return board, coverage


def report_full(led, session, prose, target):
    """The whole report. The Findings, Added to the board and Coverage tables come from the
    ledger and each issue's live state; every other section is the owner's prose, word for word,
    and each lens opens with its sentence before its table."""
    _owner(led, session)
    missing = [k for k in (*PROSE, *LENSES) if not str(prose.get(k) or "").strip()]
    if missing:
        raise Refused(f"PROSE lacks {', '.join(missing)}. Fix: write one string for each key")
    _ready(led, session)
    _, repo = _slug(target)
    r = run(["gh", "issue", "list", "-R", repo, "--state", "all", "--limit", "10000",
             "--json", "number,state,stateReason"])
    if r.returncode != 0:
        err = r.stderr.strip()
        raise Refused(f"gh could not list the issues of {repo}: {err}. Fix: check gh auth, "
                      "then run again")
    issues = json.loads(r.stdout)
    state = {x["number"]: "Done" if x["state"] == "CLOSED" and x["stateReason"] != "NOT_PLANNED"
             else "Closed, not planned" if x["state"] == "CLOSED" else "Open" for x in issues}
    by_issue = {f["issue"]: [x for x in led["findings"] if x["issue"] == f["issue"]]
                for f in led["findings"] if f["issue"]}
    unproven = [f for f in led["findings"] if f["verdict"]["status"] == "unproven"]
    findings_lines = _findings_lines_full(prose, by_issue, unproven, target, led)
    board, coverage = _board_and_coverage(by_issue, unproven, state)
    findings_text = "\n".join(findings_lines).strip()
    board_text = "\n".join(board)
    coverage_text = "\n".join(coverage)
    sections = [("What it is", prose["what it is"]), ("Goal", prose["goal"]),
                ("Size today", prose["size today"]), ("Findings", findings_text),
                ("Cuts and simplifications", prose["cuts"]), ("Outcomes", prose["outcomes"]),
                ("Added to the board", board_text),
                ("Read and unknown", prose["read and unknown"]), ("Coverage", coverage_text),
                ("Engine parts to cut or merge", prose["engine parts"])]
    return "\n\n".join(f"## {i}. {title}\n\n{text}" for i, (title, text)
                       in enumerate(sections, 1))


def _git_commit(cwd):
    """The current commit hash of the target."""
    try:
        r = run(["git", "rev-parse", "HEAD"], cwd=cwd)
        return r.stdout.strip() if r.returncode == 0 else "unknown"
    except OSError:
        return "unknown"


def _record_data(led, target):
    """Save run metadata: date, commit, line count, counts by lens/priority."""
    total_lines = sum(1 for f in led["findings"] for _ in f["where"])
    counts = {}
    for f in led["findings"]:
        key = (f["lens"], f["priority"])
        counts[key] = counts.get(key, 0) + 1
    counts_by_lens = {f"{lens}:{pri}": c for (lens, pri), c in counts.items()}
    return {"date": time.strftime("%Y-%m-%d %H:%M:%S"),
            "commit": _git_commit(target), "line_count": total_lines,
            "counts": counts_by_lens}


def _save_record(path, led, target):
    """Save a dated record of the audit run alongside the ledger."""
    record_path = Path(path).parent / "runs" / f"{time.strftime('%Y-%m-%d-%H%M%S')}-record.json"
    record_path.parent.mkdir(parents=True, exist_ok=True)
    record = _record_data(led, target)
    record_path.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")


def _report_cli(path, led, opts, flags):
    """The report: the verifier's brief, the full report, or the Findings table."""
    session = opts.get("session", "")
    if "--brief" in flags:
        print(brief(led, session, opts.get("epic", "")))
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
        print(report_full(led, session, prose, target))
        _save_record(path, led, target)
        issues = {f["issue"] for f in led["findings"] if f["issue"]}
        if "--final" in flags:
            Path(path).unlink()
        print(f"report: {len(led['findings'])} findings, {len(issues)} issues, "
              f"{time.perf_counter() - t0:.2f}s", file=sys.stderr)
        return 0
    print(report(led, session))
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
        fid = verdict(led, opts.get("session", ""), opts.get("id", ""), opts.get("reader", ""),
                      opts.get("status", ""), opts.get("priority", ""), opts.get("blocker", ""))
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
    elif cmd == "stories":
        stories(path, led, opts.get("session", ""), opts.get("epic", ""),
                dry_run="--dry-run" in flags)
    elif cmd == "style":
        style_stories(path, led, opts.get("session", ""), opts.get("epic", ""),
                      dry_run="--dry-run" in flags)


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
    sys.exit(main(sys.argv))
