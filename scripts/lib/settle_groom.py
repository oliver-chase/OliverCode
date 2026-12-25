"""The backlog groom of a heads down run (#1667), split out of settle_stopped.py. `groom` runs once when a run starts and files only stages, with no reviewer:
the stages of each closed stage 0 whose table names them (#3079), and stage 0 of each of the repo's own open stories sized L or XL with exact files, an
epic and no `Unsplittable:` line (#2966). It reads each story and its claim again before a write, and changes no priority. A card or Blocked by change is a move on an open story (story_state.move).
"""

from __future__ import annotations

import re

from lib import board_api, claims, gh_budget, intake, outsiders
from lib.open_issues import priority, size_match
from lib.settle_stopped import card_check, read_open, record_change, unsafe
from lib.story_state import Story, move

from check_story_format import STAGE_SIZES, check_body, home_for, UNSPLITTABLE_LINE  # noqa: E402  the lib imports above put the backlog skill's scripts on the path


EPIC_NUMBER = re.compile(r"^\s*Epic:\s*#(\d+)\s*$", re.M)  # a story's own same-repo Epic line; stage 0 files under the same epic (#2966)


def groomable(io, issue: dict, snapshot: str | None) -> str:
    """Why a groom may not write to the story now, or ''. `snapshot` is its body when the run read the board, which the groom checks again before each write."""
    if why := card_check(io, issue):
        return why
    if intake.is_epic(issue):
        return "it is an epic"
    if snapshot is None or (issue.get("body") or "") != snapshot:
        return "it changed since it was read"
    return io.claimed(issue)


def ask(io, repo: dict, n: int, question: str, recommend: str) -> str:
    """Queue the owner's question about story n with the groom's recommendation, and change nothing else (#1667)."""
    if why := unsafe(f"{question} {recommend}", repo):
        return f"Not asked about #{n}, since {why}."
    move(Story(io, n, "open"), "owner-waits", "the backlog groom",
         line={"kind": "groom", "n": n, "step": f"Story #{n} needs your decision: {question}", "recommend": recommend, "waits": f"#{n}", "decision": "permission"})
    return f"Asked the owner about #{n}: {question}"


def stage0_body(epic: str, subject: str, feature: str, files: list[str], pri: str, given: str, coverage: str, home: str = "") -> str:
    """Stage 0 of a job over size M, the story template's "A job over size M": its only job is the impact table of each
    file, function and test the job touches, which keeps its own size at most M regardless of the job's size.
    `home` is the story's Home line, "" for a repo with no system map. `subject` names the job, `given` is the scenario's Given line and `coverage` the whole coverage paragraph."""
    changes = "".join(f"Change: edit {p}, list its impact in the table below\n" for p in files)
    joined = ", ".join(files)
    return (f"**As the owner**, I want stage 0 of {subject} to name the exact files, functions and tests it touches, "
            f"so that the later stages start with no guessing.\n\n"
            f"```gherkin\nFeature: {feature[:70]}\n  Scenario: Stage 0 tables the impact\n"
            f"    Given {given}\n"
            f"    When the builder lists each file, function and test it touches\n"
            f"    Then the table names the change to each, and stage 1 is filed from it\n```\n\n"
            f"Epic: #{epic}\nBlocked by: none.\nPriority: {pri}. Size: S. Work type: Story.\n\n"
            f"{coverage}{home and home + chr(10) * 2}"
            f"Fit: extends {joined}, to table its impact before any stage edits it. Nothing runs only for the maintainer.\n\n"
            f"Deletes: nothing, because stage 0 only tables the impact; the stages filed from it remove the code.\n\n"
            f"Repeatable: no: one job, one impact table.\n\n"
            f"Left out: the job itself, because that is stage 1 and up, filed from this stage's table once it closes.\n\n"
            f"{changes}Tests: none, because this stage writes a table, not a code change\n"
            f"Files area: {joined}\n")


def unstaged(body: str) -> str:
    """Why no stage 0 may be filed for a story with this body, or ''. The groom checks it on the first read, before the board is read again."""
    size = size_match({"body": body})
    if not size or size.group(1).upper() not in STAGE_SIZES:
        return "is not sized L or XL"
    if UNSPLITTABLE_LINE.search(body):
        return "names Unsplittable, so it is accepted whole"
    if not EPIC_NUMBER.search(body):
        return "names no same-repo Epic line"
    if not intake.files_area(body):
        return "has no Files area to table"
    return ""


def groom_stage(io, repo: dict, fresh: dict, snapshot: dict, n: int) -> str:
    """File stage 0 of #n, an open story sized L or XL with no Unsplittable line, and hold #n behind it in Backlog (#2966). The size, the
    Unsplittable line, the Epic line and the Files area are checked here before anything is filed or written. An open story titled
    "Stage 0 of #n:" is the existing stage 0 and stops a second one, whether or not #n's Blocked by line names it yet."""
    issue = fresh.get(n)
    if issue is None:
        return f"Not staged: #{n} is not open."
    if why := groomable(io, issue, snapshot.get(n)):
        return f"#{n} is left alone, since {why}."
    body = issue.get("body") or ""
    stage_title = f"Stage 0 of #{n}:"
    if any(i.get("title", "").startswith(stage_title) for i in fresh.values()):
        return f"Not staged: #{n} already waits on an open stage 0."
    if why := unstaged(body):
        return f"Not staged: #{n} {why}."
    epic = EPIC_NUMBER.search(body)
    files = intake.files_area(body)
    title = f"Stage 0 of #{n}: {issue.get('title', '')}"[:80]
    joined = ", ".join(files)
    coverage = (f"Existing coverage checked: #{n} already names {joined} in its own Files area; the backlog groom's own "
                f"size and Unsplittable check is the second reading. Second opinion skipped: that check is the second reading.\n\n")
    stage_body = stage0_body(epic.group(1), f"#{n}", title, files, priority(issue) or "P2",
                             f"#{n} is sized L or XL with no Unsplittable line", coverage, home_for(files[0], io.repo))
    if problems := check_body(stage_body, line_numbers=True, root=io.repo, files=True, fit=True, new=True, home=True):
        return f"Not staged: stage 0's own body fails its format check: {'; '.join(part for part, _ in problems)}."
    if not intake.blocker_edit(body, io.slug, add=n)[0]:  # a probe; #n stands in for the stage 0's number, unknown until it is filed
        return f"Not staged: #{n} has no Blocked by line to add its stage 0 to."
    number = board_api.file_story(io.slug, io.repo, title, stage_body, gh=lambda args: io.write(["api", *args]))
    if number is None:
        return f"Not staged: GitHub refused to file #{n}'s stage 0."
    new_body, old, new = intake.blocker_edit(body, io.slug, add=number)
    if not new_body:
        return f"#{number} is filed as #{n}'s stage 0, but #{n} has no Blocked by line to add it to."
    if move(Story(io, n, "open"), "open", "the backlog groom", body=new_body, card="Backlog") == "body":
        return f"GitHub refused #{n}'s body, so it is not blocked by its new stage 0 #{number}."
    record_change(repo, n, "Blocked by", old, new)
    if (old_status := issue.get("status")) != "Backlog":
        record_change(repo, n, "Status", old_status, "Backlog")
    why = "it is sized L or XL with no Unsplittable line"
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
    """The stages of a closed stage 0's table: its rows by the number each row's Stage cell starts with, or, in a table with no
    Stage column, the nearest "Stage N" heading above it. Each row is a dict of file, function, change and test. {} when the body
    holds no table with File and Change columns under such a stage, or a row is short."""
    rows, cols, heading = [], None, ""
    for line in body.splitlines():
        if found := re.match(r"#+\s*Stage\s+(\d+)", line.strip(), re.I):
            heading = found.group(1)
        cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.strip().startswith("|") else []
        if not cells or set("".join(cells)) <= set("-: "):
            continue
        heads = {key: next((i for i, c in enumerate(cells) if c.lower() in names), None) for key, names in PLAN_COLUMNS.items()}
        if heads["change"] is not None and heads["file"] is not None and (heads["stage"] is not None or heading):
            cols = heads
        elif cols and len(cells) > max(i for i in cols.values() if i is not None):
            rows.append({key: cells[i] if i is not None else "" for key, i in cols.items()})
            if cols["stage"] is None:
                rows[-1]["stage"] = heading
    stages: dict[int, list[dict]] = {}
    for row in rows:
        number = re.match(r"\d+", row["stage"])
        if not number or not row["file"] or not row["change"]:
            return {}
        stages.setdefault(int(number.group()), []).append(row)
    return stages


def plan_body(plan: dict, k: int, rows: list[dict], waits: int, home: str) -> str:
    """Stage k's story, from its table rows: each row's Change cell verbatim, blocked by the stage before it. `home` is its Home line, "" for a repo with no system map."""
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
            f"stage 0's table is the reading.\n\n{home and home + chr(10) * 2}"
            f"Fit: extends {joined}, as stage 0 #{plan['stage0']} tabled. Nothing runs only for the maintainer.\n\n"
            f"Discovery: stage 0 #{plan['stage0']}'s table already searched and named every file, function and test this "
            f"stage touches, so this stage follows that reading with no further search.\n\n"
            f"Options considered: splitting this stage further, versus building it as stage 0 tabled it; stage 0's table "
            f"was picked as the one reading, so there is nothing further to weigh.\n\n"
            f"Existing candidates: {joined}.\n\n"
            f"Measure: a later audit finding this stage's change incomplete, from the audit's own findings log, over 30 "
            f"days, target zero.\n\n"
            f"Repeatable: no: one stage of one plan.\n\n"
            f"Left out: the other stages of the plan, filed as their own stories.\n\n"
            f"{changes}{test_line}\nFiles area: {', '.join(dict.fromkeys(files + tests))}\n")


def groom_plans(io, repo: dict, say) -> None:
    """File the stages of each closed stage 0 whose parent is open, whose table has stages and which no later story names, once each, in Backlog
    under the stage 0's epic, each blocked by the stage before it (#3079). A closed parent ends its plan: it files nothing and asks no one (#3386).
    A table it cannot read, or a stage whose body fails its format check,
    files none and queues one owner line naming the plan. A stage whose "Stage k of #n:" title already exists is skipped, and the stage after
    it is blocked by that one; a refused stage stops the plan, which the next groom files on from there. Nothing is made Ready: starting the spend is the owner's.
    shortcut: one read of every issue each groom, upgrade to a `since` read when a repo's history grows large."""
    rows = outsiders.rest_rows(f"repos/{io.slug}/issues?state=all&per_page=100")
    if rows is None or io.write_refusal():
        return
    rows = [r for r in rows if "pull_request" not in r]
    states = {r["number"]: r.get("state") for r in rows}
    for issue in rows:
        found = STAGE_ZERO.match(issue.get("title") or "")
        s = issue["number"]
        if not found or issue.get("state") != "closed" or issue.get("state_reason") == "not_planned" or not claims.own_people(issue):
            continue
        parent = int(found.group(1))
        if states.get(parent) == "closed":
            continue  # the parent epic is closed: its plan needs no stages and no owner line (#3386)
        body = issue.get("body") or ""
        epic = EPIC_NUMBER.search(body)
        stages = plan_stages(body)
        existing = {k: next((r["number"] for r in rows if (r.get("title") or "").startswith(f"Stage {k} of #{parent}:")), None) for k in stages}
        if stages and all(existing.values()):
            continue  # every stage of the plan is filed already
        plan = {"n": parent, "stage0": s, "title": found.group(2), "epic": epic and epic.group(1), "pri": priority(issue) or "P2"}
        homes = {k: home_for(stage[0]["file"], io.repo) for k, stage in stages.items()}
        problem = "" if epic and stages else "its table gives no stages, or no Epic line is on it"
        bodies = {k: plan_body(plan, k, stages[k], 0, homes[k]) for k in sorted(stages) if not existing[k]} if not problem else {}
        for k, text in bodies.items():
            if bad := check_body(text, line_numbers=True, root=io.repo, files=True, fit=True, new=True, home=True):
                problem = f"stage {k} fails its format check: {'; '.join(part for part, _ in bad)}"
        if problem:
            say(ask(io, repo, s, f"Stage 0 #{s} of #{plan['n']} is closed but {problem}, so no stage is filed.",
                    f"Read #{s}'s table and file its stages by hand."))
            continue
        waits, filed = 0, []
        for k in sorted(stages):
            if existing[k]:  # a stage already filed is skipped, and the stage after it is blocked by that one
                waits = existing[k]
                continue
            number = board_api.file_story(io.slug, io.repo, f"Stage {k} of #{parent}: {plan['title']}"[:80], plan_body(plan, k, stages[k], waits, homes[k]),
                                       gh=lambda args: io.write(["api", *args]), status="Backlog")
            if number is None:
                say(f"Stage {k} of #{parent} was not filed: GitHub refused it" + (f", and #{', #'.join(map(str, filed))} stand." if filed else "."))
                break
            filed.append(number)
            waits = number
            say(f"Filed #{number} as stage {k} of #{parent}, from stage 0 #{s}, in Backlog.")


def groom(repo: dict, io, say=print) -> None:
    """File the finished plans' stages, then stage 0 of each of the repo's own open stories that groom_stage accepts, once when the run starts (#1667). Each
    story is read again with its claim before a write. Where OliverCode may write nothing, one line says why and a later call tries again (#1744)."""
    if gh_budget.refusal() or (issues := read_open(io)) is None:
        return
    if why := io.write_refusal():
        say(f"The backlog of {io.slug} is not groomed: {why}.")
        return
    groom_plans(io, repo, say)
    snapshot = {n: issue.get("body") or "" for n, issue in issues.items()}
    changes = len(repo.get("changes", []))
    for n in sorted(n for n, issue in issues.items()
                    if not intake.is_epic(issue) and claims.own_people(issue) and not unstaged(issue.get("body") or "")):
        if (fresh := read_open(io)) is None:
            say(f"The backlog groom of {io.slug} stopped: the board could not be read.")
            break
        result = groom_stage(io, repo, fresh, snapshot, n)
        if result.startswith(("Filed", "GitHub refused")) or "filed as" in result or "format check" in result or "refused to file" in result:
            say(result)
    if len(repo.get("changes", [])) > changes:
        io.send_cards()  # the next drain reads the board, so the cards are sent before it starts
