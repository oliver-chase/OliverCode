"""The backlog groom of a heads down run (#1667), split out of settle_stopped.py. `groom` runs once before a run's first drain and once more when a repo's
open stories have grown by a quarter. A groom less than a day old is skipped unless the backlog has grown, and each groom reads only the stories that changed (#2600). One fresh reviewer reads the repo's own open stories and the board sweep's findings and proposes operations: a move
between P1 and P2, a blocker added or a completed one removed, an exact duplicate closed as not planned, or stage 0 of an open story sized L or XL with
no `Unsplittable:` line (#2966). `groom` writes only those, after reading each story and its claim again, and queues every other question.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

from lib import agent_loop, cmd_dispatch, cmd_drain, drain_io, failure_log, gh_budget, intake, local_config, outsiders, repo_name_guard
from lib.open_issues import priority, size_match
from lib.settle_stopped import (card_check, frozen, has_security_label, read_open, record_change,
                                unsafe, write_body)

from check_story_format import STAGE_SIZES, check_body, UNSPLITTABLE_LINE  # noqa: E402  the lib imports above put the backlog skill's scripts on the path


GROOM_BRIEF = ("You are the groomer of one repo's open backlog stories, read once while a heads down run starts or its backlog grows. You get the stories the "
               "repo's own people wrote and the board sweep's findings, and you may read and search the repo. Change nothing. Propose only these operations, "
               "one per line, each after its name, then `|`, then the reason:\n"
               "MOVE: #N to P1 or P2 | a move between P1 and P2 so the run builds in a sound order\n"
               "BLOCK: #N by #M | N must wait for M, which is open and in this repo\n"
               "UNBLOCK: #N from #M | M is closed as completed and N still names it\n"
               "DUPLICATE: #N of #M | every scenario, Files area path and Creates and Renames line of N already stands word for word in M\n"
               "STAGE: #N | N is sized L or XL, names no Unsplittable line and names its exact files, so stage 0 tables the files, functions and "
               "tests the job touches before any later stage is filed\n"
               "ASK: #N | the question only the owner can answer | the option you recommend, for any other merge or cut, a change to or from P0, or the "
               "removal of an open blocker\n"
               "Reply with `VERDICT: groom` on the first line when you propose any operation, or `VERDICT: nothing` when none is needed, then the lines. "
               "Write nothing else: no story body and no other text is read.\n\nThe stories:\n{task}\n\nThe board sweep's findings:\n{tail}")
GROOM_SESSION = "headsdown-groom"  # the reviewer's session, whose cost counts toward the repo's spending (#1667)
GROW = 1.25  # the open stories grow by this share before one more groom runs in the run (#1667)
DAY = 24 * 3600  # a groom this recent holds, unless the backlog has grown by a quarter (#2600)
SWEEP = Path(local_config.OC_ROOT) / "skills" / "backlog" / "scripts" / "check_board_hygiene.py"
# close-gate reads every closed-as-not-planned story, 77 of the sweep's 111 seconds (#2600), and drift reads the board again. A groom only moves,
# blocks, stages and closes open stories, which these three dimensions cover.
SWEEP_DIMENSIONS = ("fields", "duplicates", "groom")
GROOM_OPS = re.compile(r"^[ \t>*_-]*(MOVE|BLOCK|UNBLOCK|DUPLICATE|STAGE|ASK)[ \t*_]*:[ \t*_]*(.*?)[ \t*_]*$", re.I | re.M)
GROOM_ARGS = {"MOVE": re.compile(r"#(\d+) to (P\d)\b"), "BLOCK": re.compile(r"#(\d+) by #(\d+)\b"), "UNBLOCK": re.compile(r"#(\d+) from #(\d+)\b"),
              "DUPLICATE": re.compile(r"#(\d+) of #(\d+)\b"), "STAGE": re.compile(r"#(\d+)\b"), "ASK": re.compile(r"#(\d+)\b")}
STEP = re.compile(r"^\s*(?:Given|When|Then|And|But|Examples|\|)")  # the lines a scenario holds under its title
EPIC_NUMBER = re.compile(r"^\s*Epic:\s*#(\d+)\s*$", re.M)  # a story's own same-repo Epic line; stage 0 files under the same epic (#2966)


def sweep_findings(repo: dict) -> list[str] | None:
    """The board sweep's findings for the repo, one line each, [] when it is clean, or None when it did not run. The sweep runs as its own process, since
    its helpers exit on a failed read (#1667)."""
    config = Path(repo["path"]) / "docs" / "backlog-config.json"
    dimensions = [flag for name in SWEEP_DIMENSIONS for flag in ("--dimension", name)]
    try:
        ran = subprocess.run([sys.executable, str(SWEEP), "--config", str(config), *dimensions], capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.SubprocessError):
        return None
    if ran.returncode == 0:
        return []
    if ran.returncode == 1 and "finding(s)" in ran.stdout:
        return [line.strip()[2:] for line in ran.stdout.splitlines() if line.startswith("  - ")]
    return None


def record_path() -> Path:
    """Where each repo's last groom is kept: its count, when it ran and what it read of each story (#2600)."""
    return failure_log.home() / "headsdown" / "groomed.json"


def recorded(slug: str) -> dict:
    """The last groom of the repo's backlog, from an earlier run, or {} when none is recorded."""
    return failure_log.read_json(record_path()).get(slug, {})


def digest(issue: dict) -> str:
    """The part of a story the reviewer reads, its title, card and body, so a change to any of them makes it read again (#2600)."""
    return hashlib.sha256(json.dumps([issue.get("title"), issue.get("status"), issue.get("body")]).encode()).hexdigest()


def groom_ops(text: str) -> list[dict] | None:
    """The operations of a groomer's reply in order, or None when it gives no verdict. A line is `OP: args | reason`, and ASK is `ASK: #N | question |
    recommended`. A line that does not parse is skipped, and nothing else in the reply is read."""
    if not agent_loop.verdict_line(text, r"verdict (?:groom|nothing)")[0]:
        return None
    ops = []
    for name, rest in GROOM_OPS.findall(text):
        name, (head, _, tail) = name.upper(), rest.partition("|")
        found = GROOM_ARGS[name].match(head.strip())
        if not found:
            continue
        args = [int(value) if value.isdigit() else value for value in found.groups()]
        if name == "ASK":
            question, _, recommend = tail.partition("|")
            if question.strip() and recommend.strip():
                ops.append({"op": name, "args": args, "question": question.strip(), "reason": recommend.strip()})
        else:
            ops.append({"op": name, "args": args, "reason": tail.strip()})
    return ops


def groomable(io, issue: dict, snapshot: str | None) -> str:
    """Why a groom may not write to the story now, or ''. `snapshot` is its body when the reviewer read it, which the groom checks again before each write."""
    if why := card_check(io, issue):
        return why
    if cmd_drain.is_epic(issue):
        return "it is an epic"
    if snapshot is None or (issue.get("body") or "") != snapshot:
        return "it changed since it was read"
    return io.claimed(issue)


def ask(io, repo: dict, n: int, question: str, recommend: str) -> str:
    """Queue the owner's question about story n with the groom's recommendation, and change nothing else (#1667)."""
    if why := unsafe(f"{question} {recommend}", repo):
        return f"Not asked about #{n}, since {why}."
    drain_io.queue(io, "groom", n, f"Story #{n} needs your decision: {question}", recommend=recommend, waits=f"#{n}")
    return f"Asked the owner about #{n}: {question}"


def groom_move(io, repo: dict, fresh: dict, snapshot: dict, n: int, target: str, reason: str) -> str:
    issue = fresh.get(n)
    if issue is None:
        return f"Not moved: #{n} is not open."
    if why := groomable(io, issue, snapshot.get(n)):
        return f"#{n} is left alone, since {why}."
    current, body = priority(issue), issue.get("body") or ""
    if "P0" in (current, target):
        return ask(io, repo, n, f"Should #{n} move from {current or 'no priority'} to {target}?", reason)
    if current not in ("P1", "P2") or target not in ("P1", "P2") or current == target:
        return f"Not moved: #{n} is {current or 'unset'}, and a move is only between P1 and P2."
    new = re.sub(r"(?im)^(\s*(?:\*\*)?Priority:?(?:\*\*)?\s*)P[0-9]\b", rf"\g<1>{target}", body, count=1)
    if new == body:
        return f"Not moved: #{n} has no Priority line in its body."
    if not write_body(io, n, new):
        return f"GitHub refused #{n}'s body, so its priority is unchanged."
    io.set_card(n, {"priority": target})  # the body line and the card change together
    record_change(repo, n, "Priority", current, target)
    return f"Moved #{n} from {current} to {target}."


def groom_block(io, repo: dict, fresh: dict, snapshot: dict, n: int, m: int) -> str:
    issue = fresh.get(n)
    if issue is None or m not in fresh or n == m:
        return f"Not blocked: #{n} and #{m} must both be open."
    if why := groomable(io, issue, snapshot.get(n)):
        return f"#{n} is left alone, since {why}."
    seen, todo = set(), [m]  # true when #m already waits on #n through the open stories' Blocked by lines, which a block would turn into a cycle
    while todo:
        number = todo.pop()
        if number == n:
            return f"Not blocked: #{n} would wait on #{m} in a cycle."
        if number in seen or number not in fresh:
            continue
        seen.add(number)
        todo += intake.named_blockers(fresh[number].get("body") or "", io.slug)
    body, old, new = intake.blocker_edit(issue.get("body") or "", io.slug, add=m)
    if not body or new == old:
        return f"Not blocked: #{n} has no Blocked by line to add #{m} to."
    if not write_body(io, n, body):
        return f"GitHub refused #{n}'s body, so nothing changed."
    record_change(repo, n, "Blocked by", old, new)
    return f"#{n} now waits on #{m}."


def groom_unblock(io, repo: dict, fresh: dict, snapshot: dict, n: int, m: int, reason: str) -> str:
    issue = fresh.get(n)
    if issue is None:
        return f"Not unblocked: #{n} is not open."
    if why := groomable(io, issue, snapshot.get(n)):
        return f"#{n} is left alone, since {why}."
    if m in fresh:
        return ask(io, repo, n, f"Should #{n} stop waiting for #{m}, which is still open?", reason)
    state = io.gh(["api", f"repos/{io.slug}/issues/{m}", "--jq", ".state_reason"])
    if state.returncode or state.stdout.strip() != "completed":
        return ask(io, repo, n, f"Should #{n} stop waiting for #{m}, which is not closed as completed?", reason)
    body, old, new = intake.blocker_edit(issue.get("body") or "", io.slug, drop=m)
    if not body or m not in intake.named_blockers(issue.get("body") or "", io.slug):
        return f"Not unblocked: #{n} does not name #{m}."
    if not write_body(io, n, body):
        return f"GitHub refused #{n}'s body, so nothing changed."
    record_change(repo, n, "Blocked by", old, new)
    return f"#{n} no longer waits on #{m}, which is closed as completed."


def scenario_blocks(body: str) -> set[str]:
    """Each scenario of `body` as one text, its title line and the Given, When, Then and And lines under it, so two stories compare whole blocks and never a prefix."""
    lines, blocks = body.replace("\r\n", "\n").splitlines(), set()
    for i, line in enumerate(lines):
        if re.match(r"\s*Scenario(?: Outline)?:", line):
            block = [line]
            for step in lines[i + 1:]:
                if not STEP.match(step):  # shortcut: an Examples table is compared as its rows, and a scenario's steps end at the first other line
                    break
                block.append(step)
            blocks.add(" ".join(" ".join(block).split()))
    return blocks


def groom_duplicate(io, repo: dict, fresh: dict, snapshot: dict, n: int, m: int, reason: str) -> str:
    """Close #n as a duplicate of #m when every part of it already stands in #m, no label or higher priority bars it and every story that waits on #n can
    be repointed to #m first (#1667). Anything else is the owner's question."""
    issue, kept = fresh.get(n), fresh.get(m)
    if issue is None or kept is None or n == m:
        return f"Not closed: #{n} and #{m} must both be open."
    if why := groomable(io, issue, snapshot.get(n)):
        return f"#{n} is left alone, since {why}."
    question = f"Should #{n} close as a duplicate of #{m}?"
    pn, pm = priority(issue), priority(kept)
    if has_security_label(issue) or not (pn and pm) or pn == "P0" or int(pn[1:]) < int(pm[1:]):  # no higher priority than the story it joins
        return ask(io, repo, n, question, reason)
    dup, kept_body = issue.get("body") or "", kept.get("body") or ""
    steps, kept_steps = scenario_blocks(dup), scenario_blocks(kept_body)
    dup_parts, kept_parts = frozen(dup), frozen(kept_body)
    # whether every scenario, Files area path and Creates and Renames line of #n already stands word for word in #m (#1667)
    same = (steps and steps <= kept_steps
            and not set(intake.files_area(dup)) - set(intake.files_area(kept_body))
            and all(set(dup_parts[name]) <= set(kept_parts[name]) for name in ("Renames", "Creates")))
    if n in intake.named_blockers(kept_body, io.slug) or not same:
        return ask(io, repo, n, question, reason)
    edits = {}
    for x in sorted(x for x in fresh if x != n and n in intake.named_blockers(fresh[x].get("body") or "", io.slug)):
        if why := groomable(io, fresh[x], snapshot.get(x)):
            return ask(io, repo, n, f"{question} #{x} waits on it and cannot be repointed, since {why}.", reason)
        body, old, new = intake.blocker_edit(fresh[x].get("body") or "", io.slug, drop=n, add=m)
        if not body:
            return ask(io, repo, n, f"{question} #{x} waits on it and its Blocked by line cannot be repointed.", reason)
        edits[x] = (body, old, new)
    for x, (body, old, new) in edits.items():  # every waiting story is repointed before the close
        if not write_body(io, x, body):
            return f"GitHub refused #{x}'s body, so #{n} stays open."
        record_change(repo, x, "Blocked by", old, new)
    closed = io.write(["api", "-X", "PATCH", f"repos/{io.slug}/issues/{n}", "-f", "state=closed", "-f", "state_reason=not_planned"])
    if closed.returncode:
        return f"GitHub refused to close #{n}, so it stays open."
    text = (f"Closed as a duplicate by the heads down run's backlog groom: every scenario, Files area path and Creates and Renames line of "
            f"this story already stands word for word in #{m}, which keeps the work.")
    io.comment(n, text)
    io.set_card(n, {"status": "Complete"})
    record_change(repo, n, "State", "open", "closed as not planned")
    record_change(repo, n, "Status", issue.get("status"), "Complete")
    return f"Closed #{n} as a duplicate of #{m}."


def stage0_body(epic: str, subject: str, feature: str, files: list[str], pri: str, given: str, coverage: str) -> str:
    """Stage 0 of a job over size M, the story template's "A job over size M": its only job is the impact table of each
    file, function and test the job touches, which keeps its own size at most M regardless of the job's size.
    `subject` names the job, `given` is the scenario's Given line and `coverage` the whole coverage paragraph."""
    changes = "".join(f"Change: edit {p}, list its impact in the table below\n" for p in files)
    joined = ", ".join(files)
    return (f"**As the owner**, I want stage 0 of {subject} to name the exact files, functions and tests it touches, "
            f"so that the later stages start with no guessing.\n\n"
            f"```gherkin\nFeature: {feature[:70]}\n  Scenario: Stage 0 tables the impact\n"
            f"    Given {given}\n"
            f"    When the builder lists each file, function and test it touches\n"
            f"    Then the table names the change to each, and stage 1 is filed from it\n```\n\n"
            f"Epic: #{epic}\nBlocked by: none.\nPriority: {pri}. Size: S. Work type: Story.\n\n"
            f"{coverage}"
            f"Fit: extends {joined}, to table its impact before any stage edits it. Nothing runs only for the maintainer.\n\n"
            f"Deletes: nothing, because stage 0 only tables the impact; the stages filed from it remove the code.\n\n"
            f"Repeatable: no: one job, one impact table.\n\n"
            f"Left out: the job itself, because that is stage 1 and up, filed from this stage's table once it closes.\n\n"
            f"{changes}Tests: none, because this stage writes a table, not a code change\n"
            f"Files area: {joined}\n")


def groom_stage(io, repo: dict, fresh: dict, snapshot: dict, n: int) -> str:
    """File stage 0 of #n, an open story sized L or XL with no Unsplittable line, and hold #n behind it in Backlog
    (#2966). The size, the Unsplittable line, the Epic line and the Files area the reviewer's claim rests on are all
    checked again here before anything is filed or written. #n's own write turns it from unblocked to blocked on its
    stage 0, but that write does not drop the STAGE trigger the way MOVE/BLOCK/UNBLOCK's writes drop theirs, so a
    later groom pass (including the same run's growth re-groom, which filing the stage 0 can itself trigger) would
    otherwise hand #n back for a second, duplicate stage 0; an open Blocked by story already titled "Stage 0 of #n:"
    is read as that stage 0 and stops it."""
    issue = fresh.get(n)
    if issue is None:
        return f"Not staged: #{n} is not open."
    if why := groomable(io, issue, snapshot.get(n)):
        return f"#{n} is left alone, since {why}."
    body = issue.get("body") or ""
    stage_title = f"Stage 0 of #{n}:"
    if any((fresh.get(m) or {}).get("title", "").startswith(stage_title) for m in intake.named_blockers(body, io.slug)):
        return f"Not staged: #{n} already waits on an open stage 0."
    size = size_match({"body": body})
    if not size or size.group(1).upper() not in STAGE_SIZES:
        return f"Not staged: #{n} is not sized L or XL."
    if UNSPLITTABLE_LINE.search(body):
        return f"Not staged: #{n} names Unsplittable, so it is accepted whole."
    epic = EPIC_NUMBER.search(body)
    if not epic:
        return f"Not staged: #{n} names no same-repo Epic line."
    files = intake.files_area(body)
    if not files:
        return f"Not staged: #{n} has no Files area to table."
    title = f"Stage 0 of #{n}: {issue.get('title', '')}"[:80]
    joined = ", ".join(files)
    coverage = (f"Existing coverage checked: #{n} already names {joined} in its own Files area; the backlog groom's own "
                f"size and Unsplittable check is the second reading. Second opinion skipped: that check is the second reading.\n\n")
    stage_body = stage0_body(epic.group(1), f"#{n}", title, files, priority(issue) or "P2",
                             f"#{n} is sized L or XL with no Unsplittable line", coverage)
    if problems := check_body(stage_body, line_numbers=True, root=io.repo, files=True, fit=True, new=True):
        return f"Not staged: stage 0's own body fails its format check: {'; '.join(part for part, _ in problems)}."
    number = intake.file_story(io.slug, io.repo, title, stage_body, gh=lambda args: io.write(["api", *args]))
    if number is None:
        return f"Not staged: GitHub refused to file #{n}'s stage 0."
    new_body, old, new = intake.blocker_edit(body, io.slug, add=number)
    if not new_body:
        return f"#{number} is filed as #{n}'s stage 0, but #{n} has no Blocked by line to add it to."
    if not write_body(io, n, new_body):
        return f"GitHub refused #{n}'s body, so it is not blocked by its new stage 0 #{number}."
    io.set_card(n, {"status": "Backlog"})
    record_change(repo, n, "Blocked by", old, new)
    if (old_status := issue.get("status")) != "Backlog":
        record_change(repo, n, "Status", old_status, "Backlog")
    why = f"its size is {size.group(1).upper()} with no Unsplittable line"
    io.comment(n, f"The backlog groom filed #{number} as its stage 0, since {why}. This story now waits on #{number} "
                  f"and its card is in Backlog; the later stages are filed from #{number}'s table once it closes, and "
                  f"this story then closes as split.")
    io.comment(number, f"Stage 0 of #{n}, filed by the backlog groom since {why}. Its only job is the impact table of "
                        f"each file, function and test #{n} touches; the later stages are filed from that table once "
                        f"this one closes.")
    return f"Filed #{number} as stage 0 of #{n}, which now waits on it in Backlog."

STAGE_ZERO = re.compile(r"^Stage 0 of #(\d+): (.*)", re.S)
PLAN_COLUMNS = {"stage": ("stage",), "file": ("file", "module", "entry"), "function": ("function",), "change": ("change",), "test": ("test",)}


def plan_stages(body: str) -> dict[int, list[dict]]:
    """The stages of a closed stage 0's table: its rows by the number each row's Stage cell starts with, each row a dict of
    file, function, change and test. {} when the body holds no table with Stage, File and Change columns, or a row is short."""
    rows, cols = [], None
    for line in body.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.strip().startswith("|") else []
        if not cells or set("".join(cells)) <= set("-: "):
            continue
        heads = {key: next((i for i, c in enumerate(cells) if c.lower() in names), None) for key, names in PLAN_COLUMNS.items()}
        if heads["stage"] is not None and heads["change"] is not None and heads["file"] is not None:
            cols = heads
        elif cols and len(cells) > max(i for i in cols.values() if i is not None):
            rows.append({key: cells[i] if i is not None else "" for key, i in cols.items()})
    stages: dict[int, list[dict]] = {}
    for row in rows:
        number = re.match(r"\d+", row["stage"])
        if not number or not row["file"] or not row["change"]:
            return {}
        stages.setdefault(int(number.group()), []).append(row)
    return stages


def plan_body(plan: dict, k: int, rows: list[dict], waits: int) -> str:
    """Stage k's story, from its table rows: each row's Change cell verbatim, blocked by the stage before it."""
    files = list(dict.fromkeys(r["file"] for r in rows))
    tests = list(dict.fromkeys(t for r in rows for t in re.split(r"[ ,]+", r["test"]) if t.endswith(".py")))
    joined = ", ".join(files)
    changes = "".join(f"Change: edit {r['file']}{'::' + r['function'] if r['function'] else ''}, {r['change']}\n" for r in rows)
    test_line = f"Tests: change {', '.join(tests)}, as its row names" if tests else "Tests: none, because its table rows name no test"
    return (f"**As the owner**, I want stage {k} of #{plan['n']} built, so that the plan of stage 0 #{plan['stage0']} is carried out.\n\n"
            f"```gherkin\nFeature: {plan['title'][:70]}\n  Scenario: Stage {k} is built\n"
            f"    Given stage 0 #{plan['stage0']} tabled stage {k}\n    When the builder makes the changes its rows name\n"
            f"    Then each row's change is in place\n```\n\n"
            f"Epic: #{plan['epic']}\nBlocked by: {'#' + str(waits) + '.' if waits else 'none.'}\nPriority: {plan['pri']}. Size: M. Work type: Story.\n\n"
            f"Existing coverage checked: stage 0 #{plan['stage0']} tabled the code, tests and docs of this stage. Second opinion skipped: "
            f"stage 0's table is the reading.\n\n"
            f"Fit: extends {joined}, as stage 0 #{plan['stage0']} tabled. Nothing runs only for the maintainer.\n\n"
            f"Repeatable: no: one stage of one plan.\n\n"
            f"Left out: the other stages of the plan, filed as their own stories.\n\n"
            f"{changes}{test_line}\nFiles area: {', '.join(dict.fromkeys(files + tests))}\n")


def groom_plans(io, repo: dict, say) -> None:
    """File the stages of each closed stage 0 whose table has stages and which no later story names, once each, in Backlog under the
    stage 0's epic, each blocked by the stage before it (#3079). A table it cannot read, or a stage whose body fails its format check,
    files none and queues one owner line naming the plan. Nothing is made Ready: starting the spend is the owner's.
    shortcut: one read of every issue each groom, upgrade to a `since` read when a repo's history grows large."""
    rows = outsiders.rest_rows(f"repos/{io.slug}/issues?state=all&per_page=100")
    if rows is None or io.write_refusal():
        return
    rows = [r for r in rows if "pull_request" not in r]
    for issue in rows:
        found = STAGE_ZERO.match(issue.get("title") or "")
        s = issue["number"]
        if not found or issue.get("state") != "closed" or issue.get("state_reason") == "not_planned" or not cmd_dispatch.own_people(issue):
            continue
        parent = int(found.group(1))  # groom_stage's own write names the stage 0 in the parent's Blocked by line, which is no filed stage
        if any(r["number"] not in (s, parent) and re.search(rf"#{s}(?!\d)", r.get("body") or "") for r in rows):
            continue
        body = issue.get("body") or ""
        epic = EPIC_NUMBER.search(body)
        stages = plan_stages(body)
        plan = {"n": int(found.group(1)), "stage0": s, "title": found.group(2), "epic": epic and epic.group(1), "pri": priority(issue) or "P2"}
        waits, filed = 0, []
        problem = "" if epic and stages else "its table gives no stages, or no Epic line is on it"
        bodies = {k: plan_body(plan, k, stages[k], 0) for k in sorted(stages)} if not problem else {}
        for k, text in bodies.items():
            if bad := check_body(text, line_numbers=True, root=io.repo, files=True, fit=True, new=True):
                problem = f"stage {k} fails its format check: {'; '.join(part for part, _ in bad)}"
        if problem:
            say(ask(io, repo, s, f"Stage 0 #{s} of #{plan['n']} is closed but {problem}, so no stage is filed.",
                    f"Read #{s}'s table and file its stages by hand."))
            continue
        for k in sorted(stages):
            number = intake.file_story(io.slug, io.repo, f"Stage {k} of #{plan['n']}: {plan['title']}"[:80], plan_body(plan, k, stages[k], waits),
                                       gh=lambda args: io.write(["api", *args]), status="Backlog")
            if number is None:
                say(f"Stage {k} of #{plan['n']} was not filed: GitHub refused it" + (f", and #{', #'.join(map(str, filed))} stand." if filed else "."))
                break
            filed.append(number)
            waits = number
            say(f"Filed #{number} as stage {k} of #{plan['n']}, from stage 0 #{s}, in Backlog.")


def skip(state: dict, slug: str, why: str, say) -> None:
    """Keep why the backlog was not groomed, for the run report, and say it."""
    state["skipped"] = why
    say(f"The backlog of {slug} was not groomed: {why}.")


def groom(repo: dict, io, may_review, review=agent_loop.review, sweep=sweep_findings, say=print) -> bool:
    """Groom the repo's open stories once when the run starts, and once more when their number has grown by a quarter (#1667). One fresh reviewer, never
    below Sonnet, reads the repo's own stories and the board sweep's findings, and proposes operations. Each is read again and its claim checked before it
    is written, and a reply with no verdict or a secret changes nothing; another repo's name in it is replaced by "another repo" first (#2554). `may_review` is asked before the reviewer starts. Where
    OliverCode may write nothing, one line says why, no reviewer starts and a later call tries again (#1744). Returns True when the reviewer was asked,
    which the growth groom counts as the run's one."""
    if gh_budget.refusal() or (issues := read_open(io)) is None:
        return False
    groom_plans(io, repo, say)
    # the stories the reviewer reads now, gated the same way `pending` once was: a restart reads the last groom back from disk, and a groom less
    # than a day old holds unless the backlog has grown by a quarter, with only one growth groom a run
    state = repo.setdefault("groom", {})
    count = sum(1 for issue in issues.values() if not cmd_drain.is_epic(issue))
    if not state:
        state.update(recorded(io.slug))
    recent = "count" in state and time.time() - state["at"] < DAY
    grew = recent and count > state["count"] and count >= state["count"] * GROW
    if state.get("grown") or (recent and not grew):
        when = local_config.local_time(state["at"], "%H:%M %Z")
        why = ("it was groomed once more already in this run" if state.get("grown") else
               f"it was groomed at {when}, less than a day ago, and has not grown by a quarter")
        skip(state, io.slug, why, say)
        return False
    if why := io.write_refusal():
        say(f"The backlog of {io.slug} is not groomed: {why}.")
        return False
    stories = {n: issue for n, issue in issues.items() if not cmd_drain.is_epic(issue) and cmd_dispatch.own_people(issue)}
    if not stories:
        return False
    changed = {n: issue for n, issue in stories.items() if state.get("read", {}).get(str(n)) != digest(issue)}
    if not changed:
        when = local_config.local_time(state["at"], "%H:%M %Z")
        skip(state, io.slug, f"none of its {len(stories)} stories changed since the groom at {when}", say)
        return False
    if not may_review():
        return False
    state.update(count=count, at=time.time(), read={str(n): digest(issue) for n, issue in stories.items()})
    state.pop("skipped", None)
    if grew:
        state["grown"] = True
    snapshot = {n: issue.get("body") or "" for n, issue in issues.items()}
    findings = sweep(repo)
    if findings is None:
        tail = "The board sweep did not run."
    else:
        tail = "\n".join(f"- {line}" for line in findings) or "The board sweep found nothing."
    task_stories = [f"Story #{n}: {issue.get('title', '')}\n"
                     f"Card: {issue.get('status') or 'none'}\n{issue.get('body') or ''}"
                     for n, issue in sorted(changed.items())]
    task = f"Repo: {io.slug}\n\n" + "\n\n".join(task_stories)
    # the reviewer's cost counts toward this repo's spending
    agent_loop.STORY_SLUG[GROOM_SESSION] = io.slug
    reply = review(task, io.repo, GROOM_SESSION, tail, say=lambda *_: None, brief=GROOM_BRIEF,
                   attempts=1, model_name=agent_loop.READER)
    # another repo's name is replaced before the reply is read
    reply["text"] = repo_name_guard.scrub(reply["text"], repo_name_guard.others(io.slug))
    ops = None if reply["verdict"] == "none" else groom_ops(reply["text"])
    if ops is None:
        say(f"The backlog groom of {io.slug} gave no verdict, so nothing changed.")
        return True
    # a reply with no verdict leaves no record above, so it is read again; this one is kept now that it parsed
    grooms = failure_log.read_json(record_path())
    grooms[io.slug] = {key: state[key] for key in ("count", "at", "read")}
    failure_log.write_private(record_path(), json.dumps(grooms))
    if why := unsafe(reply["text"], repo):
        say(f"The backlog groom of {io.slug} is not applied, since {why}.")
        return True
    changes = len(repo.get("changes", []))
    for op in ops:  # the reviewer's operations in order, reading the board again before each one
        if (fresh := read_open(io)) is None:
            say(f"The backlog groom of {io.slug} stopped: the board could not be read.")
            break
        n = op["args"][0]
        if op["op"] == "ASK":
            say(ask(io, repo, n, op["question"], op["reason"]))
        elif op["op"] == "MOVE":
            say(groom_move(io, repo, fresh, snapshot, n, op["args"][1], op["reason"]))
        elif op["op"] == "BLOCK":
            say(groom_block(io, repo, fresh, snapshot, n, op["args"][1]))
        elif op["op"] == "UNBLOCK":
            say(groom_unblock(io, repo, fresh, snapshot, n, op["args"][1], op["reason"]))
        elif op["op"] == "STAGE":
            say(groom_stage(io, repo, fresh, snapshot, n))
        else:
            say(groom_duplicate(io, repo, fresh, snapshot, n, op["args"][1], op["reason"]))
    if len(repo.get("changes", [])) > changes:
        io.send_cards()  # the next drain reads the board, so the cards are sent before it starts
    return True
