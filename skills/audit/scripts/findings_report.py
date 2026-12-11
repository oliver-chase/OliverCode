"""Report building for the findings ledger: the Findings table, the verifier's brief and the
full report."""
import json
import sys
import time
from pathlib import Path

import findings
import findings_stories
from check_report import LENSES


TABLE_HEAD = ["| Lens | Priority | Id | Where | Defect | Evidence | Fix | Issue |",
              "|---|---|---|---|---|---|---|---|"]


def _row(lens, priority, ids, where, defect, evidence, fix, issue):
    """One row of the Findings table, each cell escaped and on one line."""
    where, defect, evidence, fix = (findings._cell(t) for t in (where, defect, evidence, fix))
    return (f"| {lens.capitalize()} | {priority} | {ids} | {where} | {defect} | {evidence} | "
            f"{fix} | {issue} |")


def _unfiled_row(f):
    """The Findings row of a finding with no issue: a note, or an unproven one with its blocker
    where the priority goes."""
    if f["verdict"]["status"] == "confirmed":
        return _row(f["lens"], f["priority"], f["id"], ", ".join(f["where"]), f["defect"],
                    f["evidence"], f["fix"], "Note, not filed")
    where, defect = findings._cell(", ".join(f["where"])), findings._cell(f["defect"])
    return (f"| {f['lens'].capitalize()} | Unproven, no priority | {f['id']} | {where} | "
            f"{defect} | Blocker: {findings._cell(f['verdict']['blocker'])} | | |")


# shortcut: no script for leftovers, so it needs a reader batch; upgrade if legacy becomes a gate
SCRIPT_RUNS = {"over-engineering and unused parts": "sweep.py", "test necessity": "cut_measure.py"}


def _flagged(script, out):
    """The rows of a script's output that name a finding: every sweep row but its debt
    rows (listed, never candidates), and of cut_measure only the test rows with a
    repeated, text-only or doc-reading count, since its other rows measure commits."""
    lines = out.splitlines()
    if script == "cut_measure.py":
        return [l for l in lines if l.startswith("test\t")
                and any(int(n) for n in l.split("\t")[4:7])]
    return [l for l in lines if not l.startswith(("debt:", "debt "))]


def _clean_rows(target, chunks):
    """A Checked row for each lens: the batches that read it, or for a script lens its run's count
    of flagged rows. Each script runs once. A script lens with a flagged row gets no clean row, so
    the owner judges that row and the report refuses until then."""
    rows, counts = {}, {}
    batches = ", ".join(f"batch {i}" for i in range(1, len(chunks) + 1))
    for lens in LENSES:
        if lens not in SCRIPT_RUNS:
            rows[lens] = (f"| {lens.capitalize()} | Checked, nothing found in {batches} "
                          "| | | | | | |")
            continue
        script = SCRIPT_RUNS[lens]
        if script not in counts:
            cmd = [sys.executable, str(findings.ROOT / "skills/audit/scripts" / script), target]
            counts[script] = len(_flagged(script, findings.run(cmd).stdout))
        if not counts[script]:
            rows[lens] = (f"| {lens.capitalize()} | Checked, nothing found by {script}, 0 rows "
                          "| | | | | | |")
    return rows


def _ready(led, session):
    """The checks report and report --full share: the coordinator, the cross pass, a verdict on
    each finding, an issue on each confirmed P0 or P1. A P2 note needs none."""
    findings._owner(led, session)
    if not led["cross"]:
        raise findings.Refused("the cross-cutting pass has not run. Fix: run cross first")
    unjudged = [f["id"] for f in led["findings"] if not f.get("verdict")]
    if unjudged:
        raise findings.Refused(f"findings with no verdict: {', '.join(unjudged)}. "
                               "Fix: a fresh reader confirms, rejects or marks each one unproven")
    unfiled = [f["id"] for f in led["findings"]
               if f["verdict"]["status"] == "confirmed" and f["priority"] != "P2"
               and not f["issue"]]
    if unfiled:
        raise findings.Refused(f"findings with no issue: {', '.join(unfiled)}. Fix: file each one")


def report(led, session):
    """One Findings table in one priority order, every lens named, ready for the report's Findings
    section."""
    _ready(led, session)
    unproven = [f for f in led["findings"] if f["verdict"]["status"] == "unproven"]
    order = sorted((f for f in led["findings"] if f["verdict"]["status"] == "confirmed"),
                   key=lambda f: (f["priority"], int(f["id"][1:])))
    lines = list(TABLE_HEAD)
    for f in order:
        lines.append(_row(f["lens"], f["priority"], f["id"], ", ".join(f["where"]),
                          f["defect"], f["evidence"], f["fix"], f"#{f['issue']}")
                     if f["issue"] else _unfiled_row(f))
    lines += [_unfiled_row(f) for f in unproven]
    seen = {f["lens"] for f in order + unproven}
    lines += [row for lens, row in _clean_rows(led["target"], led["chunks"]).items()
              if lens not in seen]
    return "\n".join(lines)


def _owner_held(target):
    """The owner-held kinds in the target's backlog config, which a verifier leaves to the owner."""
    config = Path(target) / "docs" / "backlog-config.json"
    cfg = json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
    if not cfg.get("ownerHeld"):
        raise findings.Refused(f"no ownerHeld list in {config}. "
                               "Fix: name the owner-held kinds there")
    return cfg["ownerHeld"]


def brief(led, session, epic):
    """The verifier's brief, given to each fresh reader with its claim and code: the repeat rule
    with the epic's issue range, the owner-held kinds, the reading-only rule and each finding's
    state."""
    findings._owner(led, session)
    if not str(epic).isdigit():
        raise findings.Refused(f"epic {epic!r} is not an issue number. Fix: pass --epic N")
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
        lines.append(f"- {f['id']} {state}: {findings._cell(f['defect'])}")
    return "\n".join(lines)


def _findings_lines_full(prose, by_issue, unfiled, target, led):
    """The Findings section for each lens: prose, table with issues and unproven findings."""
    findings_lines = []
    clean = _clean_rows(target, led["chunks"])
    for lens in LENSES:
        findings_lines += ["", prose[lens], ""]
        rows = list(TABLE_HEAD)
        for issue, fs in sorted(by_issue.items()):
            mine = [f for f in fs if f["lens"] == lens]
            if mine:
                rows.append(_row(lens, min(f["priority"] for f in mine),
                                 ", ".join(f["id"] for f in mine),
                                 ", ".join(dict.fromkeys(w for f in mine for w in f["where"])),
                                 "; ".join(f["defect"] for f in mine),
                                 "; ".join(f["evidence"] for f in mine),
                                 "; ".join(f["fix"] for f in mine), f"#{issue}"))
        rows += [_unfiled_row(f) for f in unfiled if f["lens"] == lens]
        if len(rows) == 2 and lens in clean:
            rows.append(clean[lens])
        findings_lines += rows
    return findings_lines


def _board_and_coverage(by_issue, unfiled, state):
    """Build board and coverage tables from issues and unfiled findings."""
    board = ["| Story | Why | Priority | Size | Status |", "|---|---|---|---|---|"]
    coverage = ["| Issue | Findings | Status |", "|---|---|---|"]
    for issue, fs in sorted(by_issue.items()):
        pri, size = findings_stories._size_pri(fs)
        status = state.get(issue, "Not found")
        defect = findings._cell(fs[0]["defect"])[:160]
        board.append(f"| #{issue} | {defect} | {pri} | {size} | {status} |")
        claims = ", ".join(f.get("claim") or f["id"] for f in fs)
        coverage.append(f"| #{issue} | {findings._cell(claims)} | {status} |")
    for f in unfiled:
        claim = findings._cell(f.get("claim") or f["id"])
        if f["verdict"]["status"] == "confirmed":
            coverage.append(f"| {claim} | Note | not filed |")
        else:
            blocker = findings._cell(f["verdict"]["blocker"])
            coverage.append(f"| {claim} | Unproven: {blocker} | unproven, not filed |")
    return board, coverage


def report_full(led, session, prose, target):
    """The whole report. The Findings, Added to the board and Coverage tables come from the
    ledger and each issue's live state; every other section is the owner's prose, word for word,
    and each lens opens with its sentence before its table."""
    findings._owner(led, session)
    missing = [k for k in (*findings.PROSE, *LENSES) if not str(prose.get(k) or "").strip()]
    if missing:
        raise findings.Refused(f"PROSE lacks {', '.join(missing)}. "
                               "Fix: write one string for each key")
    _ready(led, session)
    _, repo = findings._slug(target)
    r = findings.run(["gh", "issue", "list", "-R", repo, "--state", "all", "--limit", "10000",
             "--json", "number,state,stateReason"])
    if r.returncode != 0:
        err = r.stderr.strip()
        raise findings.Refused(f"gh could not list the issues of {repo}: {err}. "
                               "Fix: check gh auth, then run again")
    issues = json.loads(r.stdout)
    state = {x["number"]: "Done" if x["state"] == "CLOSED" and x["stateReason"] != "NOT_PLANNED"
             else "Closed, not planned" if x["state"] == "CLOSED" else "Open" for x in issues}
    by_issue = {f["issue"]: [x for x in led["findings"] if x["issue"] == f["issue"]]
                for f in led["findings"] if f["issue"]}
    unfiled = [f for f in led["findings"]
               if not f["issue"] and f["verdict"]["status"] != "rejected"]
    findings_lines = _findings_lines_full(prose, by_issue, unfiled, target, led)
    board, coverage = _board_and_coverage(by_issue, unfiled, state)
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
        r = findings.run(["git", "rev-parse", "HEAD"], cwd=cwd)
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
