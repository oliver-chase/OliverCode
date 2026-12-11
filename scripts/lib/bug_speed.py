"""Rise and speed helpers of bug intake: a slowdown in a repo's run log, a scheduled task's rise, and the speed story for a slow validation."""

from __future__ import annotations

import datetime
import json
import math
import statistics
import time
from pathlib import Path

from lib import agent_loop, cmd_owner, failure_log, gitfiles, smoke_runner
from lib import slowdowns as slow_check  # the alias: this module defines slowdowns()
from lib.intake import landing
from lib.local_config import OC_ROOT, backlog_config, claude_dir, local_time


VALIDATION_CODE = [f"scripts/lib/{n}.py" for n in
                   ("smoke_runner", "validate_gates", "validated", "agent_loop", "cmd_land")]
SLOWEST_MODULES = 5  # the saved test modules a speed story and the reader of a test run rise are given


VALIDATION_BUDGET = 300  # seconds, when the repo's backlog config names no validationBudgetSeconds and no usual time is measured
VALIDATION_FLOOR = 60  # seconds, the least a measured budget may be
SLOW_RUNS = 3  # the newest counted drain validations that must each run past the budget before a repo is reported slow
USUAL_RUNS = 10  # counted drain validations that measure a repo's usual time on this computer


def counted_validations(rows: list[dict], name: str, slug: str, timed: bool = False) -> list:
    """The seconds of each drain validation the run log counts for repo NAME (slug owner/name), oldest first. A story's validating row runs to its
    queued row, or its landing row where none was logged, whose `seconds` is that validation. A
    reader
    of the story, or a landing of another story of the repo, between the two leaves it out.
    A chat build's rows carry a runner and are never counted. With `timed`, each is (seconds, the landing row's time, the story)."""
    waiting: dict[str, bool] = {}  # story -> True once a reader or another landing sits between its validating row and now
    counted = []
    for row in rows:
        if "runner" in row:
            continue
        story = str(row.get("story") or "")
        if row.get("repo") == name:
            if row.get("stage") == "validating":
                waiting[story] = False
            elif row.get("stage") in ("queued", "landing"):
                if story in waiting and not waiting.pop(story):
                    seconds = int(row.get("seconds") or 0)
                    counted.append((seconds, row.get("at"), story) if timed else seconds)
                for other in waiting if row.get("stage") == "landing" else ():
                    waiting[other] = True
        elif story.endswith("-review") or "review" in row:  # a reader's cost row or its verdict, matched by story and slug
            base = story.removesuffix("-review")
            if base in waiting and row.get("slug", slug) == slug:
                waiting[base] = True
    return counted


def slowest_modules(root: Path) -> list[str]:
    """Up to SLOWEST_MODULES of the test runner's saved timings of ROOT, slowest first, each as "name at 1.0s"."""
    ranked = sorted(smoke_runner.load_timings(root).items(), key=lambda item: -item[1])[:SLOWEST_MODULES]
    return [f"{module} at {seconds:.1f}s" for module, seconds in ranked]


def validation_budget(root: Path, cfg: dict, counted: list[int]) -> tuple[float, str]:
    """(budget, where it came from) for ROOT: the backlog config's validationBudgetSeconds, else a
    margin over the usual time, rounded up and kept between VALIDATION_FLOOR and VALIDATION_BUDGET,
    else VALIDATION_BUDGET. slow_validation calls this. The usual time is kept in bug-seen.json
    under "usual": the lower of the recorded one and the median of the newest USUAL_RUNS counted
    validations, so it only tightens; None until a record or USUAL_RUNS counted validations."""
    budget = cfg.get("validationBudgetSeconds")
    if isinstance(budget, (int, float)) and not isinstance(budget, bool) and budget > 0:
        return budget, "validationBudgetSeconds in the backlog config"
    from lib import bug_intake  # local import: bug_intake loads this module
    data = bug_intake.read_seen()
    usual = data.setdefault("usual", {}).get(root.name)
    if len(counted) >= USUAL_RUNS:
        median = round(statistics.median(counted[-USUAL_RUNS:]))
        if usual is None or median < usual:
            usual = data["usual"][root.name] = median
            failure_log.write_private(bug_intake.seen_path(), json.dumps(data, indent=1))
    if usual is None:
        return VALIDATION_BUDGET, "the default; validationBudgetSeconds in the backlog config overrides it"
    budget = min(VALIDATION_BUDGET, max(VALIDATION_FLOOR, math.ceil(usual * 1.25 / 10) * 10))
    return budget, f"1.25 times the usual {usual}s on this computer; validationBudgetSeconds in the backlog config overrides it"


def slow_validation(root: Path, rows: list[dict]) -> dict | None:
    """{"repo", "times", "budget", "budget_from", "slowest"} when each of ROOT's newest SLOW_RUNS
    counted drain validations ran past its budget, else None. `times` are those SLOW_RUNS, oldest
    first, `budget_from` is validation_budget's source and `slowest` is slowest_modules. It reads
    ROWS (the run log) and the repo's files, and it makes no model call."""
    try:
        cfg = backlog_config(root)
    except (OSError, ValueError):
        return None
    slug = f"{cfg.get('repoOwner')}/{cfg.get('repoName')}"
    counted = counted_validations(rows, root.name, slug)
    budget, source = validation_budget(root, cfg, counted)
    newest = counted[-SLOW_RUNS:]
    if len(newest) < SLOW_RUNS or min(newest) <= budget:
        return None
    return {"repo": root.name, "times": newest, "budget": budget, "budget_from": source, "slowest": slowest_modules(root)}


def speed_story_text(slow: dict, root: Path, sig: str) -> tuple[str, str]:
    """(title, body) of the speed story for SLOW, a slow_validation result, written with no model call. It has no Files area line, so the drain
    names its files, and its epic is #0 until it is filed."""
    from lib import cmd_fleet  # local import: cmd_fleet loads the modules that import this one
    name, budget = slow["repo"], f"{slow['budget']:g}"
    older = cmd_fleet._runner_state(OC_ROOT, root) == "older"
    facts = [f"Budget: {budget}s, from {slow['budget_from']}.",
             f"The newest {SLOW_RUNS} counted drain validations, oldest first: {', '.join(f'{s}s' for s in slow['times'])}.",
             f"Slowest test modules the test runner saved: {', '.join(slow['slowest']) or 'none recorded'}."]
    if older:
        facts.append(f"{cmd_fleet.RUNNER} is an older copy of OliverCode's test runner.")
    body = (f"**As the owner**, I want {name}'s validation to run faster, so that test time comes down.\n\n"
            "```gherkin\nFeature: Faster validation\n  Scenario: The slow parts run faster\n"
            f"    Given each of the newest {SLOW_RUNS} drain validations ran past the {budget} second budget\n"
            f"    When the slowest modules{' and the older test runner copy' if older else ''} named below are made to run faster\n"
            "    Then the validation time is recorded before and after the change\n"
            "    And every test and assertion is kept\n"
            "    And closing the story does not require reaching the budget\n```\n\n" + "\n".join(facts) + "\n\n" +
            "Existing coverage checked: bug intake found no open speed story and no open slowdown story for this test run. "
            "Second opinion skipped: bug intake wrote this from the run log with no model call.\n\n"
            "Fit: the smallest change that speeds up the parts named, in the code that exists.\n\n"
            "Repeatable: yes, once for each repo and budget.\n\n"
            "Left out: the test modules the run log does not name, because the budget breach comes from the slowest ones.\n\n"
            f"Epic: #0\nBlocked by: none.\nPriority: P1. Size: S. Work type: Story.\n\nFound by bug intake ({sig}).\n")
    return f"Speed up {name} validation, which runs past its {budget}s budget"[:120], body


def repo_rows(rows: list[dict], slug: str) -> list[dict]:
    """The ROWS of repo SLUG (owner/name), whatever folder wrote them: each that names it, each with no slug from a folder another row gives it, and each that
    names neither, such as a reader's verdict."""
    folders = {str(r["repo"]): str(r["slug"]) for r in rows if r.get("slug") and r.get("repo")}
    return [r for r in rows if not (r.get("slug") or r.get("repo")) or str(r.get("slug") or folders.get(str(r.get("repo")), "")).lower() == slug.lower()]


def rise_candidates(series: list[dict], rows: tuple | list = ()) -> list[dict]:
    """A candidate for each of SERIES that is a confirmed rise, highest score first, each with the run-log ROWS its reader is given."""
    return [{"sig": one["sig"], "series": one, "rows": list(rows), "branch": "", "at": max(one["points"])[0], "text": line}
                    for line, one in slow_check.confirmed(series)]


def slowdowns(slug: str) -> tuple[list[dict], list[dict]]:
    """(the series, their rise_candidates) of every comparison of repo SLUG over the kept run log, each with its signature. A kept log that cannot be read raises OSError or
    ValueError."""
    from lib import cmd_status
    rows = repo_rows(cmd_status.kept_rows(), slug)
    series = slow_check.figure_series(rows)
    for one in series:
        one["sig"] = ":".join(filter(None, ("slowdown", slug.lower(), one["size"], one["what"])))
    return series, rise_candidates(series, rows)


def task_slowdowns() -> tuple[list[dict], list[dict]]:
    """(the series, their rise_candidates) of every scheduled task's comparison. A signature names the task and the measure and no repo, so each repo's bug intake shares it.
    Records that cannot be read raise OSError or ValueError."""
    series = slow_check.task_series() or []
    for one in series:
        one["sig"] = f"slowdown:task:{one['task']}:{one['what']}"
    return series, rise_candidates(series)


def close_recovered(seen: dict, series: list[dict]) -> None:
    """Close the owner line of each read rise whose newest figures are back inside the mark against the earlier figure kept at its reading, and mark it
    recovered, so a later rise is read again."""
    for one in series:
        entry = seen.get(one["sig"])
        if not entry or entry.get("recovered") or len(one["points"]) < one["newest"]:
            continue
        now = slow_check.middle(slow_check.sides(one["points"], one["newest"])[1], one["floor"])
        if not slow_check.inside_mark(now, entry["then"], one["floor"]):
            continue
        for item in cmd_owner.open_items():
            if item.get("key") == one["sig"]:
                cmd_owner.close(item["id"], f"Recovered: the newest {one['newest']} are at {one['words'](now)} against {one['words'](entry['then'])} at the first reading.")
        entry["recovered"] = failure_log.stamp()


def landed_commits(root: Path, ref: str, since: float) -> list[tuple[str, float, str]] | None:
    """(subject, commit time, 'sha subject: changed-line counts') of each commit on REF made from SINCE on, newest first, or None when git cannot read them."""
    ran = gitfiles.run(root, "log", ref, f"--since={datetime.datetime.fromtimestamp(since, datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                       "--format=%x00%ct%x09%h%x09%s", "--shortstat", timeout=60)
    if ran.returncode:
        return None
    found = []
    for block in ran.stdout.split("\0")[1:]:
        head, _, stat = block.partition("\n")
        at, sha, subject = head.split("\t", 2)
        found.append((subject, float(at), f"{sha} {subject}: {stat.strip() or 'no line changed'}"))
    return found


def scheduled_task(rise: dict) -> str | None:
    """What the reader of one scheduled task's rise gets: the figures, both sets of runs with their tokens and models, and the task's SKILL.md text.
    None when that file cannot be read."""
    series = rise["series"]
    try:
        instructions = (claude_dir() / "scheduled-tasks" / series["task"] / "SKILL.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    before, new = slow_check.sides(series["points"], series["newest"])
    parts = [f"The slowdown:\n{rise['text']}"]
    for title, side in ((f"{len(before)} earlier runs", before), (f"{len(new)} recent runs", new)):
        parts.append(f"The {title}, oldest first:\n" + "\n".join(
            f"- {local_time(at, '%Y-%m-%d %H:%M %Z')}, {series['words'](used)}. Models: {', '.join(series['models'][session]) or 'not recorded'}."
            for at, used, session in side))
    return "\n\n".join(parts + [f"The task's instructions, from its SKILL.md:\n{instructions}"])


def slowdown_task(root: Path, rise: dict) -> str | None:
    """What the reader of one slowdown gets: the figures, both sets of stories with their landed commits, changed-line counts, models, stop reasons and
    the OliverCode commits their rows name, and for a test run rise every commit landed across both sets of runs and the slowest saved test modules. The reader
    runs no git command, so git is read here. None when it cannot be."""
    from lib import cmd_status
    series = rise["series"]
    before, new = slow_check.sides(series["points"], series["newest"])
    mine: dict[str, list[dict]] = {}
    for row in rise["rows"]:
        mine.setdefault(str(row.get("story", "")).removesuffix("-review"), []).append(row)
    rows = [r for p in before + new for r in mine.get(p[2], [])]
    start = min([p[0] for p in before + new]
                + [at for r in rows if (at := cmd_status.epoch(r.get("at")))])
    _, ref, note = landing(root)
    commits = landed_commits(root, ref, start - 3600) if ref else None
    if commits is None:
        return None

    def story(point) -> str:
        at_rows, number = mine.get(point[2], []), point[2].rsplit("-", 1)[-1]
        sessions = [r for r in at_rows if "round" in r and "stage" not in r]
        used = sorted({str(r["model"]) for r in sessions if r.get("model")})
        stops = [str(r["stop"]) for r in sessions if r.get("stop") and r["stop"] not in cmd_status.CLEAN_STOPS]
        stops += [cmd_status.text(r.get("reason")) for r in at_rows if r.get("stage") == "stopped"]
        engine = sorted({str(r["commit"])[:12] for r in at_rows if r.get("commit")})
        figure = series["words"](point[1]) if series["floor"] is not None else "passed first time" if point[1] else "did not pass first time"
        own = [f"  landed {line}" for subject, _, line in commits if f"(#{number})" in subject]
        return "\n".join([f"- story #{number}, {figure}. Models: {', '.join(used) or 'not recorded'}. Stop reasons: {'; '.join(stops) or 'none'}. "
                          f"OliverCode commits: {', '.join(engine) or 'not recorded'}.", *(own or ["  no landed commit names it"])])

    parts = [f"The slowdown, in {root.name}:\n{rise['text']}"] + ([note] if note else [])
    parts += [f"The {title}, oldest first:\n" + "\n".join(story(p) for p in side)
              for title, side in ((f"{len(before)} earlier stories", before), (f"{len(new)} recent stories", new))]
    if not series["size"]:
        across = [f"- {line}" for _, at, line in commits if before[0][0] - 3600 <= at <= new[-1][0] + 3600]
        parts.append("Every commit landed across both sets of runs:\n" + ("\n".join(across) or "none"))
        parts.append("The slowest test modules the test runner saved: " + (", ".join(slowest_modules(root)) or "not recorded"))
    shas = sorted({str(r["commit"]) for r in rows if r.get("commit")})
    if shas and (named := gitfiles.out(OC_ROOT, "log", "--no-walk", "--ignore-missing", "--format=%h %s", *shas).strip()):
        parts.append(f"The OliverCode commits named above:\n{named}")
    return "\n\n".join(parts)


def queue_slowdown(slug: str, series: dict, then: float, now: float, outcome: str) -> None:
    """One owner line for a slowdown, marked as one and naming no `story`, so a chat never says a drain handed it back. The caller passes the reader's own
    words through cmd_status._safe. A scheduled task's line names the task in place of the repo."""
    where = f"{series['size']} stories, " if series["size"] else ""
    subject = f"scheduled task {series['task']}" if "task" in series else slug
    step = f"Slowdown in {subject}, {where}{series['what']}: {series['words'](then)} before, {series['words'](now)} now. {outcome}"
    cmd_owner.add("bug-intake", step, extra={"slowdown": True}, key=series["sig"])


def _since(seconds: float) -> str:
    """The run log stamp `seconds` before now."""
    then = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)
    return then.strftime("%Y-%m-%dT%H:%M:%SZ")


def run_pace(landed: int, began: float) -> dict:
    """The landings per hour of the run that began at `began`, and the median seconds and test
    processes of its full test runs (at least half the most tests any of them ran). A figure with
    no run is left out, and {} when the run log cannot be read."""
    seconds = max(time.time() - began, 60)
    try:
        start = _since(seconds)
        runs = [r for r in agent_loop.run_log_rows() if r.get("check") == "validation"
                and r.get("at", "") >= start and r.get("exit") == 0 and r.get("tests")]
    except Exception:  # noqa: BLE001 -- a figure never hides the run's end
        return {}
    pace: dict = {"perHour": round(landed * 3600 / seconds, 1)}
    full = [r for r in runs if r["tests"] * 2 >= max(x["tests"] for x in runs)]
    for key, field in (("smokeSeconds", "seconds"), ("processes", "processes")):
        if values := [r[field] for r in full if r.get(field)]:
            pace[key] = statistics.median(values)
    return pace


def _fall(rows: list[dict], name: str) -> list[str]:
    """How the last day's runs of repo NAME are slower than the 7 days before: median full-run
    seconds over 1.5 times, or landings per hour under two thirds."""
    day, week = _since(86400), _since(8 * 86400)
    ends = [r for r in rows if r.get("stage") == "run-end" and r.get("repo") == name
            and r.get("landed") and r.get("at", "") >= week]
    said = []
    for key, what, low, high in (("smokeSeconds", "median test seconds", 0, 1.5),
                                 ("perHour", "landings per hour", 2 / 3, float("inf"))):
        now = [r[key] for r in ends if key in r and r["at"] >= day]
        was = [r[key] for r in ends if key in r and r["at"] < day]
        if now and was:
            new, old = statistics.median(now), statistics.median(was)
            if not old * low <= new <= old * high:
                said.append(f"{what} {old:g} before, {new:g} now")
    return said


def pace_said(root: Path, pace: dict) -> str:
    """The closing line's pace figures. A slower day also gets one owner line naming both figures
    and the validation commits of that day."""
    try:
        if said := _fall(agent_loop.run_log_rows(), root.name):
            commits = gitfiles.out(root, "log", "--since=1 day ago", "--format=%h %s", "--",
                                   *VALIDATION_CODE)
            changed = "; ".join(commits.splitlines()[:5]) or "none"
            cmd_owner.add("bug-intake", f"The drain of {root.name} slowed: {', '.join(said)}. "
                          f"Validation code changed in the last day: {changed}",
                          extra={"slowdown": True}, key=f"drain-pace-{root.name}")
    except Exception:  # noqa: BLE001 -- as above
        pass
    if "smokeSeconds" not in pace:
        return ""
    return (f" Pace: {pace['perHour']:g} landings per hour, tests {pace['smokeSeconds']:g}s on "
            f"{pace.get('processes', 0):g} processes.")
