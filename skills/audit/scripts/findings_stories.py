"""Story filing for the findings ledger: each group of confirmed findings is filed as one story
under its epic."""
import json
import re
import sys
import tempfile
import time
from pathlib import Path

import findings
from _fleet import BACKLOG_SKILL

# a file name with a known extension, as a finding's fix writes it
FILE_NAME = re.compile(r"[a-zA-Z_][\w\-./]*\.(?:py|md|json|txt|js|ts|jsx|tsx|css|html|xml|yaml|yml|"
                       r"sh|bash|rb|go|rs|java|cpp|c|h|hpp)")


def _clean(text):
    """One line of story text: backticks become quotes, file:line becomes the file and <word> the
    word, since check_story_format refuses line numbers and unfilled placeholders."""
    text = " ".join(text.replace("`", '"').split())
    text = re.sub(r"<(\w+)>", r"\1", re.sub(r"(\.\w+):\d+\b", r"\1", text))
    return re.sub(r"\blines? \d+\b", "line", text, flags=re.I)


def group(found):
    """Confirmed findings to stories: one top folder and one lens each, at most 5 files and 9
    findings per story. A P0 or P1 finding, or one whose fix splits a file, is its own story, so
    a safety fix or a split never waits on small fixes beside it.
    shortcut: the word split also matches a fix that splits a string, upgrade when a fix names
    its file apart from its words"""
    by = {}
    for f in sorted((f for f in found if (f["verdict"] or {}).get("status") == "confirmed"
                     and not f["issue"]),
                    key=lambda f: (_folder(f), f["lens"], int(f["id"][1:]))):
        alone = f["priority"] in ("P0", "P1") or re.search(r"\bsplit", f["fix"], re.I)
        by.setdefault((_folder(f), f["lens"], f["id"] if alone else ""), []).append(f)
    stories = []
    for fs in by.values():
        cur, files = [], []
        for f in fs:
            fl = list(dict.fromkeys(findings._path(w) for w in f["where"]))
            merged = files + [x for x in fl if x not in files]
            if cur and (len(merged) > 5 or len(cur) >= 9):
                stories.append((cur, files)); cur, merged = [], fl
            cur.append(f); files = merged
        if cur:
            stories.append((cur, files))
    return stories


def _folder(f):
    top = findings._path(f["where"][0])
    return top.split("/")[0] if "/" in top else "."


def _size_pri(cur):
    """A story's priority, the highest of its findings, and its size: XS for one finding, S for up
    to three, else M."""
    return min(f["priority"] for f in cur), "XS" if len(cur) == 1 else "S" if len(cur) <= 3 else "M"


def body(epic, cur, files, near=(), new=(), lens=None):
    """The story body. `near` names the open stories sharing a file, as Related, not blockers.
    `new` names the files it creates. `lens` marks a breach cut_measure.py's style check files
    directly: the coverage line names it and that no reader or verifier ran, since the measure
    alone proves the breach."""
    pri, size = _size_pri(cur)
    head = _clean(cur[0]["defect"])
    gone = dict.fromkeys(dup for x in cur if x.get("lens") == "test necessity"
                         for dup, _ in findings.CUT.findall(x["fix"]))
    removes = f"Removes tests: {', '.join(gone)}\n" if gone else ""
    scen = "".join(f"  Scenario: Finding {f['id']} is fixed\n"
                   f"    Given the audit's finding {f['id']}: {_clean(f['defect'])} "
                   f"{_clean(f['evidence'])}\n"
                   f"    When the builder applies the fix\n    Then {_clean(f['fix'])}\n\n"
                   for f in cur)
    nums = ", ".join(f"#{n}" for n in near)
    checked = (f"the open-story check at filing names {nums} on the same files, as related"
               if near else "the open-story check at filing finds none that covers it")
    related = f"Related: {nums} (Files area overlaps)\n" if near else ""
    fit = (f"Fit: no existing file fits {', '.join(new)}, so the fix adds "
           f"{'that file' if len(new) == 1 else 'those files'}." if new
           else f"Fit: extends the existing code in {', '.join(files)} and adds no file.")
    creates = f"Creates: {', '.join(new)}\n" if new else ""
    coverage = (f"cut_measure.py --style flags this breach directly under the {lens} lens, so no "
                f"reader or verifier was spent on it. second opinion skipped: the measure is "
                f"deterministic and reproducible" if lens else
                f"the audit verified each defect by running it or reading the code "
                f"(findings {', '.join(f['id'] for f in cur)}); "
                f"{checked}. second opinion skipped: the verifier's run is the second reading")
    return (f"**As the owner**, I want {head.rstrip('.')} fixed, "
            f"so that the audit's finding does not return.\n\n"
            f"```gherkin\nFeature: {head[:70]}\n{scen.rstrip()}\n```\n\n"
            f"Epic: #{epic}\nBlocked by: none.\n{related}"
            f"Priority: {pri}. Size: {size}. Work type: Story.\n\n"
            f"Existing coverage checked: {coverage}.\n\n"
            f"{fit}\n\nRepeatable: no: one set of defects, one fix.\n\n"
            f"Left out: Anything beyond the findings named.\n\n"
            f"{removes}{creates}Files area: {', '.join(files)}\n")


def _gate(cmd, what, cwd):
    try:
        r = findings.run(cmd, cwd=cwd)
    except OSError as e:
        raise findings.Refused(f"{what} did not run ({e}). Fix: install the tool, then run again")
    if r.returncode != 0:
        raise findings.Refused(f"{what} refused: {(r.stdout + r.stderr).strip()}. "
                               "Fix: change the story body, then run again")
    return r.stdout


def _near(text, title, cwd):
    """The open stories that share a file with a body, read from the format check's
    `MISSING Open story #N` lines, so the body can name them as related. A check that cannot run
    gives none; the gate after it says why."""
    try:
        cmd = [sys.executable, str(BACKLOG_SKILL / "scripts/check_story_format.py"), str(text),
               "--title", title, "--new"]
        out = findings.run(cmd, cwd=cwd).stdout
    except OSError:
        return []
    return sorted({int(n) for n in re.findall(r"^MISSING Open story #(\d+)", out, re.M)})


def _epic_for(led, path, repo, epic, pri, size, opened):
    """The epic a story files under: the parent while it has room, else its part-2 epic. A full
    epic opens its part once and the ledger's parts keep it, so a stopped run reuses it. A new epic
    is added to opened as (number, pri, size) for the board."""
    parts = led.setdefault("parts", {})
    cur = str(epic)
    while True:
        r = findings.run(["gh", "api", f"repos/{repo}/issues/{cur}"])
        if r.returncode != 0:
            raise findings.Refused(f"gh could not read #{cur}: {r.stderr.strip()}. "
                                   "Fix: check gh auth, then run again")
        info = json.loads(r.stdout or "{}")
        if (info.get("sub_issues_summary") or {}).get("total", 0) < findings.SUB_ISSUE_LIMIT:
            return cur
        nxt = parts.get(cur)
        if nxt is None:
            n = len(parts) + 2
            r = findings.run(["gh", "api", "-X", "POST", f"repos/{repo}/issues", "-f",
                              f"title={info.get('title', '')} (part {n})",
                              "-f", f"body=Part {n} of #{cur}, which holds GitHub's limit of "
                              f"{findings.SUB_ISSUE_LIMIT} sub-issues.\n\n"
                              f"{info.get('body') or ''}",
                     "--jq", ".number"])
            if r.returncode != 0:
                raise findings.Refused(f"gh could not open part {n} of #{cur}: "
                                       f"{r.stderr.strip()}. Fix: check gh auth, then run again")
            nxt = r.stdout.strip()
            parts[cur] = nxt
            findings.save(path, led)  # so a failed comment does not open a second part
            opened.append((int(nxt), pri, size))
            c = findings.run(["gh", "api", "-X", "POST", f"repos/{repo}/issues/{cur}/comments",
                     "-f", f"body=Full at {findings.SUB_ISSUE_LIMIT} sub-issues: "
                     f"new stories continue under #{nxt}."])
            if c.returncode != 0:
                raise findings.Refused(f"part {n} is #{nxt}, but the comment on #{cur} failed: "
                                       f"{c.stderr.strip()}. Fix: comment on #{cur} by hand, then "
                                       "run again")
            print(f"opened part {n} as #{nxt} for #{cur}: "
                  f"it holds {findings.SUB_ISSUE_LIMIT} sub-issues")
        cur = str(nxt)


def _file(repo, target, title, text):
    """Files the story text as an issue, links it under the target epic, and returns its number."""
    r = findings.run(["gh", "api", "-X", "POST", f"repos/{repo}/issues", "-f", f"title={title}",
                      "-F", f"body=@{text}", "--jq", '"\\(.number) \\(.id)"'])
    if r.returncode != 0:
        raise findings.Refused(f"gh could not file {title!r}: {r.stderr.strip()}. "
                               "Fix: check gh auth, then run again")
    number, ident = r.stdout.split()
    sub = findings.run(["gh", "api", "-X", "POST", f"repos/{repo}/issues/{target}/sub_issues",
                        "-F", f"sub_issue_id={ident}"])
    if sub.returncode != 0:
        raise findings.Refused(f"#{number} is filed but not linked to #{target}: "
                               f"{sub.stderr.strip()}. Fix: link it by hand, then run again")
    return int(number)


def _file_each(led, path, config, repo, epic, plan, dry_run, lens, mark):
    """File each (group, files) pair in plan under epic: a format, repo and fit check, then a
    dry-run print or a post followed by mark(group, number). A failure partway still reaches
    _batch, so filed stories keep their board fields. Returns the filed (number, priority, size)
    rows and the run's start time."""
    t0, filed, opened, failed = time.perf_counter(), [], [], False
    with tempfile.TemporaryDirectory() as tmp:
        try:
            for cur, files in plan:
                title = _clean(cur[0]["defect"]).rstrip(".")  # cut at a word to 80 characters
                title = title[:80].rsplit(" ", 1)[0] if len(title) > 80 else title
                pri, size = _size_pri(cur)
                target = epic if dry_run else _epic_for(led, path, repo, epic, pri, size, opened)
                text = Path(tmp) / "story.md"
                _check(led, config, repo, text, cur, files, title, target, lens)
                ids = ", ".join(f["id"] for f in cur)
                if dry_run:
                    print(f"{ids} | {_folder(cur[0])} | {title} | {pri} | {size} | "
                          f"{', '.join(files)}")
                    continue
                number = _file(repo, target, title, text)
                mark(cur, number)
                findings.save(path, led)
                filed.append((number, pri, size))
                print(f"filed #{number} {title} ({ids}, {pri}, {size})")
        except BaseException:
            failed = True
            raise
        finally:
            _batch(config, led, filed, opened, failed)
    return filed, t0


def stories(path, led, session, epic, dry_run=False):
    """File each group as a story under the epic after the format, guard and fit checks. A finding
    that holds an issue is skipped, so a stopped run resumes; a full epic files under its part 2."""
    config, repo, plan = _preflight(led, session, epic)

    def mark(cur, number):
        for f in cur:
            findings.file_issue(led, session, f["id"], number)

    filed, t0 = _file_each(led, path, config, repo, epic, plan, dry_run, None, mark)
    _summary("stories", len(plan), filed, sum(len(cur) for cur, _ in plan), dry_run, t0)
    return len(plan)


def _preflight_common(led, session, epic):
    """Owner, epic number and repo slug checks shared by every filing entry point."""
    findings._owner(led, session)
    if not str(epic).isdigit():
        raise findings.Refused(f"epic {epic!r} is not an issue number. Fix: pass --epic N")
    return findings._slug(led["target"])


def _preflight(led, session, epic):
    """The config, repo slug and groups of a run, after the checks that refuse before filing."""
    config, repo = _preflight_common(led, session, epic)
    if not led["cross"]:
        raise findings.Refused("the cross-cutting pass has not run. "
                      "Fix: run verdicts first, which crosses the findings")
    unjudged = [f["id"] for f in led["findings"] if not f.get("verdict")]
    if unjudged:
        raise findings.Refused(f"findings with no verdict: {', '.join(unjudged)}. "
                      "Fix: run verdicts for them")
    return config, repo, group(led["findings"])


def _summary(label, n, filed, grouped, dry_run, t0, unit="findings"):
    verb = "planned, nothing filed (dry run)" if dry_run else f"filed, {len(filed)} issues"
    print(f"{label}: {n} {verb}, {grouped} {unit}, {time.perf_counter() - t0:.2f}s")


def _check(led, config, repo, text, cur, files, title, target, lens=None):
    """Write the body, run its format, repo name and board fit checks; the first refusal raises."""
    named = sorted({p for f in cur for p in FILE_NAME.findall(f["fix"])})
    all_files = list(dict.fromkeys(files + named))
    new = [f for f in all_files if not (Path(led["target"]) / f).exists()]
    text.write_text(body(target, cur, all_files, new=new, lens=lens), encoding="utf-8")
    near = _near(text, title, led["target"])
    if near:
        text.write_text(body(target, cur, all_files, near, new, lens=lens), encoding="utf-8")
    _gate([sys.executable, str(BACKLOG_SKILL / "scripts/check_story_format.py"), str(text),
           "--title", title, "--new"], f"{title}: story format", led["target"])
    _gate([sys.executable, str(findings.ROOT / "scripts/lib/repo_name_guard.py"),
           "--text-file", str(text), "--repo", repo], f"{title}: repo name check", led["target"])
    fit = _gate(["olivercode", "board", "fit", str(text), "--title", title,
                 "--config", str(config)], f"{title}: board fit", led["target"])
    if fit.strip():
        print(fit.strip())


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
    r = findings.run(cmd + ["--input", "-"], cwd=led["target"],
            input=json.dumps({"issues": ready + backlog}))
    if r.returncode != 0:
        msg = (f"batch_project did not set the fields: {(r.stdout + r.stderr).strip()}. "
               "Fix: the stories are filed; run batch_project for them")
        if failed:  # an earlier error is the one reported; this one goes to stderr
            print(f"REFUSED: {msg}", file=sys.stderr)
        else:
            raise findings.Refused(msg)


LEAN_LENS = "lean baseline"


def style_groups(target, filed):
    """Every breach cut_measure.py --style lists against docs/LIMITS.json, as story groups of at
    most 5 files each, one group per folder and measure. A file:measure pair already a key of
    `filed` is skipped, so a later run does not refile a breach it already holds a story for."""
    script = findings.ROOT / "skills/audit/scripts/cut_measure.py"
    out = findings.run([sys.executable, str(script), "--style", target]).stdout
    by, n = {}, 0
    for p in (line.split("\t") for line in out.splitlines()):
        if p[0] != "style":
            continue
        measure, figure, limit, files = p[1], p[2], p[3], p[4:]
        for f in files:
            key = f"{f}|{measure}"
            if key in filed:
                continue
            n += 1
            row = {"id": f"S{n}", "key": key, "where": [f], "priority": "P2",
                   "defect": f"{f} breaks the {measure} baseline: "
                             f"{figure} against the limit {limit}",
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
