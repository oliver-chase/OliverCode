"""Launcher command `watch` and the figures it shares with the drain, heads down, landing, intake and the session hooks, from local logs and gh REST, with no model call.

When a heads down run ends, `write_report` saves one report of every repo it worked to `headsdown/report.md` in the OliverCode home, and the next new chat shows
it once. It reads the run record, the run log, the transcripts on this computer, the owner queue, the open stories on each board and the maintenance
log, with no model call. `figures.window_split` splits a window's time, tokens and API-price dollars into chats, builders, readers, drain overhead and keep-awake.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from lib import agent_loop, cmd_owner, failure_log, figures, gh_budget, local_config, intake, open_issues, run_lock, saved_state
from lib.local_config import OC_ROOT

sys.path.insert(0, str(OC_ROOT / "skills" / "backlog" / "scripts"))
import log_action  # noqa: E402

STALL_MINUTES = run_lock.STALL_MINUTES  # a building story with no claim or run-log row newer than this is reported as stalled
CLEAN_STOPS = ("", "end_turn", "completed")  # the stop reasons that end a round without trouble


def claims(now: float, slug: str = "") -> dict:
    """The dispatch claims younger than the claim window, by story key 'owner/repo#N', each with its agent and its time, of SLUG's repo or of every repo
    with no slug."""
    held = gh_budget.read_claims()
    limit = log_action.CLAIM_HOURS * 3600
    return {key: mine for key, mine in held.items() if isinstance(mine, dict) and now - float(mine.get("at", 0)) < limit
            and (not slug or key.rsplit("#", 1)[0] == slug)}


def runner_alive() -> bool:
    """True when a drain process runs on this machine, read from the process table. No model call."""
    try:
        # -a: on macOS a plain pgrep skips its caller's ancestors, so a drain that rewrites a page never finds itself.
        # The pattern takes `olivercode` as the program's own path, so a process that only names `olivercode drain` in its arguments is not a drain
        return subprocess.run(["pgrep", "-fa", "(^|/)olivercode (drain)( |$)"], capture_output=True).returncode == 0
    except OSError:
        return False


def next_ready(log: list[dict], slug: str = "", claims: dict = {}) -> str | None:
    """The first story with no live claim in CLAIMS among those SLUG's drain last said it can start, or of any repo's drain with no slug.
    None when no drain has recorded a queue for it, so it is unknown. '' when the last drain said it can start none. A story landed or closed since then is left out.
    A queue row outside its repo's latest run is not read, so a run that stopped before it recorded a queue leaves it unknown."""
    # shortcut: the list is as old as the drain's last pass, so a card moved while no drain runs shows after the next run; read the board when status may spend a call.
    latest = {r.get("slug"): i for i, r in enumerate(log) if r.get("stage") == "queue" and (not slug or r.get("slug") == slug)}
    current = [i for i in sorted(latest.values(), reverse=True) if any(r is log[i] for r in run_rows(log, log[i].get("repo")))]
    if not current:
        return None
    for i in current:
        row = log[i]
        done = {r.get("story") for r in log[i + 1:] if r.get("repo") == row.get("repo") and r.get("stage") in ("landed", "closed")}
        for n, line in row.get("ready", []):
            if f"{row.get('slug')}#{n}" not in claims and f"story-{n}" not in done:
                return line
    return ""


def next_line(ready: str | None, slug: str = "") -> str:
    """The one `Next Ready` line status and watch print: the story the drain can start, nothing left to build when the last drain said none,
    or unknown until a drain has recorded a queue. It names SLUG's repo when one is given."""
    name = f" for {slug}" if slug else ""
    if ready is None:
        return f"Next Ready{name}: unknown until a drain runs."
    return f"Next Ready{name}: {ready}." if ready else f"Next Ready{name}: nothing is left to build."


def stall_line(n: str, mine: dict, minutes: int, holder: dict | None) -> str:
    """The warning for a claim with no progress for STALL_MINUTES. While a run holds the repo, the warning names that run's process and the kill that
    stops it, which releases the claim. A new drain would only join that run's queue, so it is named only when no run holds the repo."""
    if not holder:
        return f"Warning: the runner has stalled on #{n}. Nothing has moved for {minutes} minutes. Resume it with `olivercode drain REPO`."
    pid = holder.get("pid")
    return (f"Warning: #{n} holds a claim by {mine.get('agent')} with no progress for {minutes} minutes, while process {pid} holds the repo. "
            f"Stop that run with `kill {pid}`: its SIGTERM releases the claim and the run lock, and the story goes back to Ready. Then `olivercode drain REPO` builds it again.")


def _story_rows(log: list[dict], story: str, upto: str = "") -> list[dict]:
    """The log rows of one story (its builder and reader rounds and its stage rows) from its latest claimed row, so an earlier attempt is not counted. `upto`
    ends them at the story's latest row of that stage."""
    rows = [r for r in log if r.get("story") in (story, f"{story}-review")]
    if upto:
        rows = rows[: max(i for i, r in enumerate(rows) if r.get("stage") == upto) + 1]
    return rows[max((i for i, r in enumerate(rows) if r.get("stage") == "claimed"), default=0):]


def story_stage(n: str, claim_at: float, log: list[dict]) -> tuple[str, str | None, float, float]:
    """(stage, repo, since, began) for story N from its stage rows: `since` is when its latest stage began and `began` when it was claimed. A claim with no
    stage rows yet counts as claimed at the claim's own time."""
    stages = [r for r in _story_rows(log, f"story-{n}") if r.get("stage")]
    if not stages:
        return "claimed", None, claim_at, claim_at
    began = figures.epoch(stages[0]["at"]) if stages[0]["stage"] == "claimed" else claim_at
    return stages[-1]["stage"], stages[-1].get("repo"), figures.epoch(stages[-1]["at"]), began


def building_line(n: str, slug: str, claim_at: float, log: list[dict], now: float) -> str:
    """'#7 in repo: validating for 3 minutes, 5 minutes in all' from the story's stage rows. The stage time runs from the latest stage row and the total from the
    claimed row."""
    stage, repo, since, began = story_stage(n, claim_at, log)
    rows = _story_rows(log, f"story-{n}")
    spent = figures.spend_words(figures.row_tokens(rows), figures.row_cost(rows))
    return (f"#{n} in {repo or slug.rsplit('/', 1)[-1]}: {stage} for {figures.minutes(now - since)}, {figures.minutes(now - began)} in all" + (f", {spent} so far." if spent else "."))


LONG_MINUTES = 45  # a story worked on longer than this is called long: nine in ten landings finish within it


def banner(now: float, began: float, counts: tuple[int, int, int], building: list[tuple[str, float, float]], lead: str = "") -> str:
    """The one text of every drain notification, state first: LEAD when the caller has one (what is needed, what it waits for, that it is done), else that
    the longest idle story is stuck, that the longest story runs long, or that the run works and needs nothing. Then how long the run has gone, its
    (landed, stopped, left) COUNTS and, unless LEAD named it, the current story. BUILDING holds each story's (title, claimed at, last progress at)."""
    title, claimed, progress = max(building, key=lambda b: (now - b[2], now - b[1]), default=("", now, now))
    words, total, idle = figures.short_title(title), int((now - claimed) // 60), int((now - progress) // 60)
    named = not lead and bool(building) and (idle >= STALL_MINUTES or total > LONG_MINUTES)
    lead = lead or (f"Stuck: {words}, no progress for {idle} minutes." if building and idle >= STALL_MINUTES
                    else f"Running long: {words}, {total} minutes." if building and total > LONG_MINUTES else "Working, nothing needs you.")
    landed, stopped, left = counts
    now_on = f" Now: {words}, {total} min." if building and not named else ""
    return f"{lead} Run {figures.minutes(now - began)}: {landed} landed, {stopped} stopped, {left} left.{now_on}"


def where_banner(now: float, held: dict, log: list[dict], slug: str) -> str:
    """The banner of SLUG's live run, from the log and the claims alone: the run's rows since it began, and for each story HELD its title (from its claimed row)
    and its last log row."""
    rows = run_rows(own_rows(log, slug), slug.rsplit("/", 1)[-1])
    building = []
    for key, mine in held.items():
        n = key.rpartition("#")[2]
        mine_rows = [r for r in own_rows(log, slug, n) if r.get("story") == f"story-{n}"]
        title = next((r["title"] for r in reversed(mine_rows) if r.get("title")), "a story")
        building.append((title, float(mine.get("at", 0)), max([float(mine.get("at", 0)), *(figures.epoch(r.get("at")) for r in mine_rows)])))
    ready = next((r["ready"] for r in reversed(rows) if r.get("stage") == "queue"), [])
    count = lambda stage: sum(r.get("stage") == stage for r in rows)
    return banner(now, figures.epoch(rows[0].get("at")) if rows else now, (count("landed"), count("stopped"), max(0, len(ready) - len(held))), building)


def landings(log: list[dict]) -> list[dict]:
    """The stories the runner landed, newest first, each as {story, repo, at, build, check, land, total, cost}. A stage's time is the `seconds` of the row after
    it, summed when the story built or validated more than once, and the cost is the log's rounds between the claim and the landing. A story is keyed by
    its repo as well, so a number two repos reuse is two stories."""
    found, tagged = [], tag_repos(log)
    for repo, story in dict.fromkeys((repo, str(r.get("story"))) for repo, r in tagged if r.get("stage") == "landed"):
        rows = _story_rows([r for heading, r in tagged if heading == repo], story, upto="landed")
        done = rows[-1]
        took = {**dict.fromkeys(figures.STAGES, 0), **figures.stage_seconds(rows)}
        at = figures.epoch(done.get("at"))
        found.append({"story": story, "repo": done.get("repo", ""), "at": at, "build": took["building"], "check": took["validating"], "land": took["landing"],
                      "total": at - figures.epoch(next(r for r in rows if r.get("stage")).get("at")), "cost": figures.row_cost(rows), "tokens": figures.row_tokens(rows)})
    return sorted(found, key=lambda f: f["at"], reverse=True)


def landing_detail(row: dict) -> str:
    """'Building took 3 minutes and $0.77, validation 1 minute, landing 2 minutes, 7 minutes in all.' for a landed row from landings."""
    spent = figures.spend_words(row.get("tokens", 0), row["cost"])
    cost = f" and {spent}" if spent else ""
    return f"Building took {figures.minutes(row['build'])}{cost}, validation {figures.minutes(row['check'])}, landing {figures.minutes(row['land'])}, {figures.minutes(row['total'])} in all."


def landing_line(row: dict, label: str) -> str:
    """'Last landed: #5 in r at 2026-11-22 04:17 EST. Building took ...', the landing's time in the owner's zone."""
    return f"{label}: #{_number(row)} in {row['repo']} at {figures.minute(row['at'])}. {landing_detail(row)}"


CAP_NEXT = "Next: ask the owner before another drain starts."
STOPS_NEXT = "Next: read the stopped stories' comments and fix what they share, then start the drain again."


def cap_next(row: dict) -> str:
    """The `Next:` line of a run-end row that reached its spending cap, or stopped ten stories with none landed, else ''."""
    from lib import cmd_headsdown  # it imports this module
    reason = row.get("reason") or ""
    return CAP_NEXT if cmd_headsdown.CAP_REACHED in reason else STOPS_NEXT if cmd_headsdown.STOPS_REACHED in reason else ""


def cap_text(row: dict) -> str:
    """' The spending cap was reached. ... Next: ...' for the run-end row of a drain that reached its cap, or the same with its own next step for ten stopped stories, else ''."""
    return f" {row['reason']} {step}" if (step := cap_next(row)) else ""


def run_end_line(row: dict) -> str:
    """'Last run of o/r ended 2026-01-02 03:04 EST: 3 stories landed, 1 stopped.' from a drain's run-end row. It names the row's slug, or its repo
    for a row written before run-end rows carried a slug."""
    name = row.get("slug") or row.get("repo")
    return (f"Last run of {name} ended {figures.minute(figures.epoch(row.get('at')))}: "
            f"{row.get('landed', 0)} {'story' if row.get('landed', 0) == 1 else 'stories'} "
            f"landed, {row.get('stopped', 0)} stopped.")


def run_total(rows: list[dict]) -> dict:
    """The last row of ROWS, one run from run_rows, with its landed and stopped counts summed over the run and the runs that restarted into it. A story a restart carried over counts once."""
    ends = [r for r in rows if r["stage"] == "run-end"]
    landed = sum(r.get("landed", 0) for r in ends)
    return {**rows[-1], "landed": landed, "stopped": sum(r.get("stopped", 0) - r.get("carried", 0) for r in ends)}


def last_run(log: list[dict], slug: str = "") -> list[str]:
    """run_end_line for the latest run-end row of SLUG's repo, or of any repo with no slug, counting only that repo's run, or nothing. A row
    written before run-end rows named their slug is matched by the repo's name."""
    for i in range(len(log) - 1, -1, -1):
        row = log[i]
        if row.get("stage") == "run-end" and (not slug or (row["slug"] == slug if "slug" in row else row.get("repo") == slug.rsplit("/", 1)[-1])):
            return [run_end_line(run_total(run_rows(log[:i + 1], row.get("repo")))) + cap_text(row)]
    return []


def skip_text(row: dict) -> str:
    """' Skipped #1: its board Status is Backlog, not Ready.' for each story a run-end row says the run did not start, or ''."""
    return "".join(f" Skipped #{n}: {why}." for n, why in row.get("skipped", {}).items())


def watch_line(row: dict, log: list[dict]) -> str:
    """One plain line for a new stage row, stamped with the row's time in the owner's zone: '14:40 EST #7 in repo: validating', '14:40 EST #7 in repo:
    landed. Building took ...', '14:40 EST #7 in repo: stopped (Landing refused: weakened-test)'. A run-end row already carries its time,
    counts the runs in LOG that restarted into it and is followed by the stories its run skipped. LOG ends at a run-end ROW."""
    if row["stage"] == "run-end":
        return run_end_line(run_total(run_rows(log, row.get("repo")))) + skip_text(row) + cap_text(row)
    stamp = local_config.local_time(figures.epoch(row.get("at")) or time.time(), "%H:%M %Z")
    n = _number(row)
    if row["stage"] == "landed":
        done = next((f for f in landings(log) if f["story"] == row["story"] and f["repo"] == row.get("repo")), None)
        return f"{stamp} #{n} in {row.get('repo')}: landed" + (f". {landing_detail(done)}" if done else ".")
    return f"{stamp} #{n} in {row.get('repo')}: {row['stage']}" + (f" ({row['reason']})" if row.get("reason") else "")


def _restarting(rows: list[dict]) -> bool:
    """True when ROWS end in the run-end row of a drain that starts itself again."""
    return [r["stage"] for r in rows[-2:]] == ["restarting", "run-end"]


def _drain_holds(rows: list[dict], alive) -> bool:
    """True while a drain holds the repo: its run lock, or a drain process between a restart's two runs."""
    # shortcut: between a restart's two runs any drain process counts as alive, so match this repo's process if another repo's drain ever holds a watch open.
    return alive() or (_restarting(rows) and runner_alive())


def run_rows(log: list[dict], repo: str) -> list[dict]:
    """REPO's stage rows of its latest run, with the runs before it that restarted into it."""
    rows = [r for r in log if r.get("repo") == repo and r.get("stage")]
    start = 0
    for i in range(len(rows) - 1):
        if rows[i]["stage"] == "run-end" and not _restarting(rows[:i + 1]):
            start = i + 1
    return rows[start:]


def next_step(repo: str, counted: dict, skipped: dict, limited: bool, held: bool = False, ended: bool = False, capped: str = "") -> str:
    """The `Next:` line after a run's end. A run that landed a story and left one to build or retry tells the session to start the drain
    again, unless a usage limit or GitHub hold stopped it. A run a GitHub hold stopped waits for the hold, then starts again, whatever it landed,
    since it never read the queue. Otherwise the step names the owner's work, or the step that needs no owner. A run that reached its end time
    never says to start the drain again. A run that reached its spending cap leaves the next drain to the owner, and one that stopped ten stories names the step that fixes them. CAPPED is that step's line, or ""."""
    if capped:
        return capped
    if ended:
        return "Next: start no new run, since this one reached its end time."
    if held:
        return f"Next: wait for GitHub's hold to lift, then start the drain again: `olivercode drain {repo}`."
    can_build = counted["stopped"] > 0 or any(k in ("blocker", "other") for k in skipped.values())
    if not can_build:
        owner = ", ".join(f"#{n}" for n, k in skipped.items() if k == "owner")
        return f"Next: name {owner} to the owner once, as owner-gated." if owner else "Next: nothing is left to build."
    if counted["landed"] and not limited:
        return f"Next: start the drain again without asking the owner: `olivercode drain {repo}`."
    return "Next: wait for the usage limit or GitHub hold to clear, or diagnose the failure and file it; no owner step is needed."


def exit_line(repo: str, rows: list[dict]) -> str:
    """The lines `watch --until-exit` prints for the run in ROWS: its landed and stopped counts and why it ended, then each story it
    skipped and why, then a `Next:` line. A run with no run-end row is counted from its story rows."""
    from lib import cmd_drain
    if not rows:
        return f"No drain is running for {repo}."
    last = rows[-1]
    ended = cmd_drain.END_REACHED in (last.get("reason") or "")
    if last["stage"] == "run-end":
        counted = run_total(rows)
        why = "It logged a restart and the new run never started." if _restarting(rows) else last.get("reason") or "No story it could start was left."
        limited = any(word in (last.get("reason") or "") for word in ("usage limit", "rate limit"))
        held = "GitHub" in (last.get("reason") or "") and "hold" in (last.get("reason") or "")  # a hold stops the run before it reads the queue
    else:
        done = {r.get("story") for r in rows if r["stage"] in ("landed", "closed")}
        stopped = {r.get("story") for r in rows if r["stage"] == "stopped" and str(r.get("story")).startswith("story-")} - done
        counted = {**last, "landed": len(done), "stopped": len(stopped)}
        why = "It logged no run-end row, so no drain finished it."
        limited = held = False
    return f"{run_end_line(counted)} {' '.join(why.split())}{skip_text(last)}\n{next_step(repo, counted, last.get('skipped', {}), limited, held, ended, cap_next(last))}"


def wait_for_exit(repo: str, alive, sleep, out) -> int:
    """Print nothing while REPO's drain runs, then exit_line once: at a new run-end row, or when no drain holds the run lock for three checks in a row.
    A run that ends by restarting is followed into the new run."""
    def ends(log: list[dict]) -> list[dict]:
        return [r for r in log if r.get("repo") == repo and r.get("stage") == "run-end"]

    before = ends(run_log())[-1:]
    idle = 0
    while idle < 3:
        log = run_log()
        rows = run_rows(log, repo)
        if rows and rows[-1]["stage"] == "run-end" and ends(log)[-1:] != before and not _restarting(rows):
            break
        idle = 0 if _drain_holds(rows, alive) else idle + 1
        sleep(2)
    out(exit_line(repo, run_rows(run_log(), repo)))
    return 0


def command_watch(argv: list[str], sleep=time.sleep, out=print, alive=None) -> int:
    """`watch REPO --until-exit` prints only the one line of wait_for_exit, which is the form a session runs in the background to learn that a run ended.
    The progress read is `where`."""
    from lib import cmd_drain
    repo = cmd_drain.resolve_repo(argv[0]) if len(argv) == 2 and argv[1] == "--until-exit" else None
    if not repo:
        out("Usage: olivercode watch REPO --until-exit")
        return 1
    slug = cmd_drain.slug_of(repo)
    return wait_for_exit(repo.name, alive or (lambda: bool(run_lock.active(slug, time.time()))), sleep, out)


def problem_line() -> str:
    """The first thing the last maintenance run, which holds the health check, left unfixed, with how many more, or ''. A log that cannot be read says so."""
    try:
        lines = kept_file_lines(failure_log.home_path() / "maintenance.log")
    except FileNotFoundError:
        return ""
    except OSError:
        return "The maintenance log could not be read, so the last check's result is unknown."
    heads = [i for i, line in enumerate(lines) if line.startswith("OliverCode maintain ")]
    left = [m[1] for line in lines[heads[-1]:] if (m := re.match(r"  \[(?!FIXED|OK)[^\]]+\] (.+)", line))] if heads else []
    return (f"Problem: {left[0]}" + (f" (and {len(left) - 1} more; see `olivercode health`)" if len(left) > 1 else "")) if left else ""


def command_where(argv: list[str], out=print, alive=None) -> int:
    """`where [REPO] [--json]` answers where things stand: what is building, what landed, the next Ready story, what waits on the owner, today's spend
    and the last check's problem. It reads the log, the claims, the owner queue and the maintenance log only: no model and no GitHub call. With --json
    it prints {"lines", "needs", "spend", "problem", "building", "landed", "age"} for other surfaces to read: the stories building, the stories landed today
    and the seconds since the newest log row (null with no log)."""
    from lib import cmd_drain
    as_json = "--json" in argv
    argv = [a for a in argv if a != "--json"]
    repo = cmd_drain.resolve_repo(argv[0]) if argv else None
    if (argv and not repo) or len(argv) > 1:
        out("Usage: olivercode where [REPO] [--json]")
        return 1
    slug = cmd_drain.slug_of(repo) if repo else ""
    alive = alive or (lambda: bool(run_lock.active(slug, time.time())) if slug else runner_alive())
    log = run_log()
    stamp = time.time()
    held = claims(stamp, slug)
    lines = activity(stamp, held, log, alive(), next_ready(log, slug, held), run_holders(held, slug, stamp), slug)
    if slug and alive():
        lines.insert(0, where_banner(stamp, held, log, slug))
    needs = [f"#{i['id']} {i['step']}" for i in cmd_owner.open_items()]
    today = [r for r in log if figures.day(figures.epoch(r.get("at"))) == figures.day(stamp)]
    spend = figures.spend_words(figures.row_tokens(today), figures.row_cost(today)) or "none recorded"
    problem = problem_line()
    if as_json:
        age = int(stamp - max(figures.epoch(r.get("at")) for r in log)) if log else None
        out(json.dumps({"lines": lines, "needs": needs, "spend": spend, "problem": problem, "building": len(held) * bool(alive()),
                        "landed": sum(r.get("stage") == "landed" for r in today), "age": age}))
        return 0
    for line in [*lines, "Needs you: " + ("; ".join(needs[:3]) + (f" (and {len(needs) - 3} more; see `olivercode owner list`)" if len(needs) > 3 else "") if needs else "nothing."), f"Spend today: {spend}.", *([problem] if problem else [])]:
        out(line)
    return 0


def own_rows(log: list[dict], slug: str, n: str = "") -> list[dict]:
    """The log rows of SLUG's repo, whatever their story, since two repos reuse a number, or of story N in it, its reader's rounds included. A row's
    repo is its slug. A row with none belongs to the slug a queue or run-end row links to its folder, else to the repo of the folder's name."""
    # shortcut: a row that names no slug and no folder counts for every repo, as in logged_spend; upgrade if one repo's old round rows hide another's stall.
    linked = {r.get("repo"): r["slug"] for r in log if r.get("stage") in ("queue", "run-end") and r.get("slug")}

    def own(row: dict) -> bool:
        folder = row.get("repo")
        named = row.get("slug") or linked.get(folder)
        if named:
            return named == slug
        return not folder or folder == slug.rsplit("/", 1)[-1]

    return [r for r in log if own(r) and (not n or r.get("story") in (f"story-{n}", f"story-{n}-review"))]


def run_holders(claims: dict, slug: str, now: float) -> dict:
    """The live run's record, or {}, for SLUG's repo and for each repo a claim in CLAIMS names, by slug."""
    return {repo: run_lock.active(repo, now) for repo in {slug, *(key.rpartition("#")[0] for key in claims)} if repo}


def building_block(now: float, claims: dict, log: list[dict], alive: bool, holders: dict | None = None,
                   slug: str = "") -> tuple[list[str], list[str]]:
    """The Building lines and their warnings. One line for each story building (its stage, its time in that stage and its time in all), or the idle or running
    line. A warning names a stalled builder, a claim with no runner and a last run that did not stop cleanly. A claim marked for release, or
    whose newest stage row is landed or closed, raises no stall warning. `holders` holds each repo's live run by slug, and `slug` is the repo
    status runs for. It reads only what it is given."""
    lines, warnings, holders = [], [], holders or {}
    for key, mine in sorted(claims.items()):
        repo, _, n = key.rpartition("#")
        rows = own_rows(log, repo, n)
        progress = max([float(mine.get("at", 0))]  # a reader's round is spend only
                       + [figures.epoch(r.get("at")) for r in rows if r["story"] == f"story-{n}"])
        if not alive:
            clears = datetime.fromtimestamp(float(mine.get("at", 0)) + log_action.CLAIM_HOURS * 3600, timezone.utc)
            lines.append(f"#{n} is claimed but nothing is building. The claim clears by itself at {local_config.local_time(clears)}.")
        elif (now - progress) / 60 <= STALL_MINUTES:
            lines.append(building_line(n, repo, float(mine.get("at", 0)), rows, now))
        elif not mine.get("release") and [r["stage"] for r in rows if r.get("stage")][-1:] not in (["landed"], ["closed"]):
            warnings.append(stall_line(n, mine, int((now - progress) // 60), holders.get(repo)))
    if not lines:
        lines.append("The runner is running and no story is building." if alive else "Runner idle: no story is building. Start it with `olivercode drain REPO`.")
    if log and log[-1].get("kind") != "overhead" and log[-1].get("stop", "") not in CLEAN_STOPS:  # no drain resumes an overhead call
        story = str(log[-1].get("story", ""))
        resume = "" if holders.get(slug) else " Resume it with `olivercode drain REPO`."
        warnings.append(f"Warning: the last run on {story} stopped with {log[-1].get('stop')}.{resume}")
    return lines, warnings


def activity(now: float, claims: dict, log: list[dict], alive: bool, ready: str | None, holders: dict | None = None,
             slug: str = "") -> list[str]:
    """The building lines, then the last three landings from the run log's landed rows, the last run of SLUG's repo and the next Ready line, then the
    warnings. It reads only what it is given, and with a SLUG only that repo's rows, so another repo's stop or landing never shows."""
    mine = own_rows(log, slug) if slug else log
    lines, warnings = building_block(now, claims, mine, alive, holders, slug)
    done = landings(mine)[:3]
    lines += [landing_line(row, "Last landed" if i == 0 else "Landed before that") for i, row in enumerate(done)] or ["Last landed: none recorded yet."]
    lines += last_run(mine, slug)
    held: dict[str, int] = {}
    hour = [row for row in log if row.get("check") == "validation" and "holder" in row
            and figures.epoch(row.get("at")) > now - 3600]
    for row in hour:
        held[row["holder"]] = held.get(row["holder"], 0) + row.get("seconds", 0)
    if total := sum(held.values()):
        lines.append("Validation turns, the last hour: " + ", ".join(f"{kind} {100 * sec // total}%" for kind, sec in sorted(held.items(), key=lambda kv: -kv[1]))
                     + f" of the held seconds. Longest wait {max(row.get('waited', 0) for row in hour)} seconds.")
    notes = [n for name in agent_loop.LIMITS if (n := agent_loop.limit_note(name))]
    return lines + [next_line(ready, slug)] + notes + warnings


def run_log() -> list[dict]:
    """The run-log rows, oldest first, its backup before the live log. A line that is not a JSON object is skipped, and a missing log reads as empty.
    The daily check's row is left out, since it records no story or run."""
    return _rows(agent_loop.run_log_lines())


def grow_log(log: list[dict], state: dict) -> None:
    """Bring LOG, the run-log rows so far, up to date. STATE remembers the live file's inode and the byte offset read, so a pass reads only the bytes
    added since the last one. A roll (a new inode) or a shorter file reads the whole log again. The stat comes before the read, so a row written during
    a roll is read twice rather than missed."""
    path = failure_log.home() / "run-log.jsonl"
    try:
        st = path.stat()
    except OSError:
        st = None
    if st is None or state.get("ino") != st.st_ino or st.st_size < state.get("at", 0):
        log[:] = run_log()
        state.update(ino=st.st_ino if st else None, at=st.st_size if st else 0)
        return
    with path.open("rb") as fh:
        fh.seek(state["at"])
        text = fh.read()
    end = text.rfind(b"\n") + 1  # a line still being written waits for its newline
    log.extend(_rows(text[:end].decode("utf-8", errors="ignore").splitlines()))
    state["at"] += end


def _number(row: dict) -> str:
    return str(row.get("story")).rsplit("-", 1)[-1]


def _rows(lines: list[str]) -> list[dict]:
    """The story and run rows among the run-log LINES."""
    return [row for row in agent_loop.json_objects(lines) if "check" not in row]


def kept_file_lines(path: Path) -> list[str]:
    """Every line PATH keeps, oldest first: the copies a roll or cut saved in its backups/ folder, then its one backup `<name>.1`, then PATH.
    It creates nothing, and a file that is there and cannot be read raises OSError, so no part of the history goes missing unsaid. When none of them is there,
    PATH's FileNotFoundError stands."""
    folder = path.parent / "backups"
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        names = []
    older = sorted((n for n in names if re.fullmatch(re.escape(path.name) + r"\.\d+", n)), key=lambda n: int(n.rsplit(".", 1)[1]))
    lines, found = [], False
    for part in [folder / n for n in older] + [path.with_name(path.name + ".1"), path]:
        try:
            lines += part.read_text(encoding="utf-8", errors="replace").splitlines()
            found = True
        except FileNotFoundError:
            pass
    if not found:
        raise FileNotFoundError(str(path))
    return lines


def kept_lines() -> list[str]:
    """Every run-log line this computer keeps, oldest first. A run log that is not there yet reads as no lines."""
    try:
        return kept_file_lines(failure_log.home_path() / "run-log.jsonl")
    except FileNotFoundError:
        return []


def kept_rows() -> list[dict]:
    """The story and run rows of kept_lines, oldest first."""
    return _rows(kept_lines())


def repo_headings(rows: list[dict]) -> dict[str, str]:
    """For each folder name that a row gives with an origin `slug`, the origin's repo name, so a repo's main checkout folder and drain folder share it."""
    # shortcut: two origins with one repo name share a heading, key on owner/name once one computer builds both
    return {str(r["repo"]): str(r["slug"]).rsplit("/", 1)[-1] for r in rows if r.get("slug") and r.get("repo")}


def tag_repos(rows: list[dict]) -> list[tuple[str, dict]]:
    """Each row with its repo's heading. Its folder is its own `repo`, else the one another row gives its `slug`, else that of its story's latest row that names
    one, and repo_headings turns the folder into the heading."""
    headings = repo_headings(rows)
    named = {r["slug"]: r["repo"] for r in rows if r.get("slug") and r.get("repo")}
    latest, found = {}, []
    for row in rows:
        story, slug = str(row.get("story", "")).removesuffix("-review"), str(row.get("slug") or "")
        repo = row.get("repo") or named.get(slug) or latest.get(story) or slug.rsplit("/", 1)[-1] or "no repo named"
        if row.get("repo"):
            latest[story] = repo
        found.append((headings.get(str(repo), str(repo)), row))
    return found


REPORT_NOTHING = "- Nothing."
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def report_path() -> Path:
    return saved_state.path("headsdown/report.md")


@functools.cache
def secret_shapes() -> list[re.Pattern]:
    """The commit gate's secret patterns, read from the file it is built from, in Python's spelling."""
    text = (OC_ROOT / "core" / "hooks" / "secret-patterns.sh").read_text(encoding="utf-8")
    block = text.partition("SECRET_PATTERNS=(\n")[2].partition("\n)\n")[0]
    return [re.compile(found[1].replace("'\\''", "'").replace("[:space:]", r"\s")) for found in re.finditer(r"^  '(.*)'(?:\s+#.*)?$", block, re.M)]


def safe(value, limit: int | None = 160) -> str:
    """VALUE as text gives it, for text a person or a tool wrote: an email address is left
    out, and so is the whole of a value that looks like it holds a secret. Both are checked
    before the cut, so no part of one slips through."""
    flat = " ".join(str(value or "").split())
    try:
        held = cmd_owner.holds_secret(flat)
    except OSError:  # without the patterns a value cannot be checked, so it is withheld and the report still finishes
        return "(left out, since the secret patterns could not be read)"
    if held:
        return "(left out, since it looks like it holds a secret)"
    return figures.text(EMAIL.sub("(email left out)", flat), limit)


def _sentence(text: str) -> str:
    return text if text.endswith((".", "?", "!")) else text + "."


def board_open(repo: dict) -> tuple[list[dict] | None, str]:
    """(the open stories of one repo of a run, read from its board now, ''), or (None, why they were not read). Each story carries `blocked_by`, the open
    stories that block it, and `held`, why a drain would not start it now, or ''. Epics are left out."""
    from lib import cmd_drain
    io = cmd_drain.Io(Path(repo["path"]), repo["slug"])
    io.reread = True  # the shared board copy can be older than the run's last landing
    issues = io.list_open()
    if issues is None:
        return None, getattr(io, "unread", "") or "the board or the issues did not answer"
    numbers = {i["number"] for i in issues}
    found = []
    for issue in issues:
        if cmd_drain.is_epic(issue):
            continue
        blocked = io.blockers(issue, numbers)
        held = cmd_drain.skip_reason(issue, io.repo)[1] or (f"it is blocked by open {', '.join(f'#{n}' for n in blocked)}" if blocked else "")
        found.append({**issue, "blocked_by": blocked, "held": held})
    return found, ""


def maintenance_changes(start: float, end: float) -> list[str]:
    """What the maintenance runs between START and END say they fixed, from the maintenance log's FIXED lines, each once. A log that cannot be read raises
    OSError, and a computer with none has no line."""
    try:
        lines = kept_file_lines(failure_log.home_path() / "maintenance.log")
    except FileNotFoundError:
        return []
    inside, found = False, []
    for line in lines:
        if head := re.match(r"OliverCode maintain (\S+) \(", line):
            inside = int(start) <= figures.epoch(head[1]) <= end
        elif inside and (fixed := re.match(r"  \[FIXED\] (.+)", line)):
            found.append(fixed[1])
    return list(dict.fromkeys(found))


def _run_facts(rows: list[dict]) -> dict:
    """From one repo's ROWS of a run: the landed and closed rows, why each story that did not land stopped, why the drains skipped stories (by number, as
    text) and why the last drain ended."""
    done = [r for r in rows if r.get("stage") in ("landed", "closed")]
    stopped, skipped, ended = {}, {}, ""
    for row in rows:
        if row.get("stage") == "stopped" and str(row.get("story")).startswith("story-"):
            stopped[_number(row)] = row.get("reason") or "no reason recorded"
        elif row.get("stage") == "run-end":
            skipped.update(row.get("skipped") or {})
            ended = row.get("reason") or ""
    for row in done:
        stopped.pop(_number(row), None)
        skipped.pop(_number(row), None)
    return {"done": done, "stopped": stopped, "skipped": skipped, "ended": ended}


def _record_lines(repo: dict) -> list[str]:
    """The rewrites and backlog changes the run record holds for REPO, each marked unverified unless the record says it was checked. A step
    that makes one records it in the repo's entry: `rewrites` [{story, what}] and `changes` [{story, field, old, new}], each with
    `checked` true once the run read the result back."""
    def mark(item: dict) -> str:
        return "" if item.get("checked") is True else " (unverified)"

    def value(item: dict, key: str) -> str:
        return "unknown" if item.get(key) is None else safe(item[key], 60).rstrip(".") or "empty"  # a trailing period reads as the line's end

    lines = [f"- Rewrote #{value(i, 'story')}: {safe(i.get('what')) or 'what changed is unknown'}{mark(i)}." for i in repo.get("rewrites") or []]
    return lines + [f"- Changed {value(i, 'field')} on #{value(i, 'story')} from {value(i, 'old')} to {value(i, 'new')}{mark(i)}." for i in repo.get("changes") or []]


def _did_lines(record: dict, facts: dict) -> list[str]:
    # the questions the run answered with their recommendations
    lines = [f"- Answered itself: {_sentence(safe(a['step']))} Recommendation given: "
             f"{_sentence(safe(a['answer']))}" for a in record.get("answered", [])]
    for repo in record["repos"]:
        found = facts.get(repo["slug"])
        lines += ["", f"### {repo['slug']}"]
        if found is None:
            lines.append("- Landed stories: unknown, because the run log could not be read.")
        else:
            landed = sum(1 for r in found["done"] if r["stage"] == "landed")
            closed = sum(1 for r in found["done"] if r["stage"] == "closed")
            counts = []
            if landed:
                counts.append(f"Landed {landed}")
            if closed:
                counts.append(f"closed {closed}")
            if found["stopped"]:
                counts.append(f"stopped {len(found['stopped'])}")
            if counts or not found["done"]:
                lines.append(f"- {', '.join(counts) or 'The run log names no landed story'}.")
            if repo.get("landed", 0) > len(found["done"]):
                lines.append(f"- The run record counts {repo['landed']} landed and the run log names {len(found['done'])}, so the count is unverified.")
            lines += [f"- Stopped #{n}: {_sentence(safe(why, 300))}"  # all a stopped row keeps
                      for n, why in found["stopped"].items()]
            if found["ended"]:
                lines.append(f"- Its last drain said: {_sentence(safe(found['ended']))}")
        lines += _record_lines(repo)
        if repo.get("why"):
            lines.append(f"- The run left this repo because {_sentence(safe(repo['why']))}")
    if all(found is not None for found in facts.values()):
        lines += ["", f"In all: {sum(len(f['done']) for f in facts.values())} landed or closed and {sum(len(f['stopped']) for f in facts.values())} stopped."]
    return lines


QUEUE_BYTES = 4000  # shortcut: the question lines are cut to fit this size and the owner summary lists the rest, when to upgrade: when the gated lines group too (#2593)
QUEUE_POINTER = "- Every open question, with its full text: `olivercode owner summary`."


def _need_lines(record: dict, facts: dict, boards: dict, queued: list[dict] | None) -> list[str]:
    """What waits on the owner: the queued questions, the owner-gated stories the run skipped and a release allowed at the start. Each says what waits on it
    and a recommendation, or that either is unknown. Questions of one kind share a line once there are two of a kind (#2593)."""
    from lib import settle_stopped  # it imports this module
    questions = ["- Queued questions: unknown, because the owner queue could not be read."] if queued is None else []
    groups: dict[str, list[dict]] = {}
    for item in queued or []:
        groups.setdefault(cmd_owner.kind(item), []).append(item)
    individual_questions = []
    for group in groups.values():
        if len(group) > 1:  # one line for a kind: how many, the oldest and the one command that answers them all (#2593)
            oldest = min(group, key=lambda i: (str(i.get("created") or ""), i["id"]))
            kind = cmd_owner.kind(oldest)
            created = oldest.get("created", "").split("T")[0] if oldest.get("created") else ""
            date_text = f" from {created}" if created else ""
            q_count = len(group)
            oldest_id = oldest['id']
            step_text = _sentence(safe(oldest.get('step'), 120))
            group_line = (f"- {q_count} open questions of kind {kind}, the oldest #{oldest_id}"
                          f"{date_text}: {step_text} "
                          f"Answer them all: `olivercode owner done {kind} --answer \"WORD\"`.")
            questions.append(group_line)
            continue
        item = group[0]
        named = settle_stopped.key_slug(item)
        place = f" in {named}" if named else ""
        story = f"story #{item['story']}{place}" if item.get("story") else ""
        waits = story or safe(item.get("after"))
        advice = f"{safe(item['recommend'])} (unverified)" if item.get("recommend") else "unknown"
        tab = f" It is prepared at {safe(item['tab'])}." if item.get("tab") else ""
        waited = f" Waits on it: {_sentence(waits or 'unknown')}" if waits or item.get("recommend") else ""
        q_line = (f"- Question {item['id']}: {_sentence(safe(item.get('step'), None))} "
                  f"Recommendation: {_sentence(advice)}{waited}{tab}")
        individual_questions.append((q_line, item.get("created") or ""))
    questions += [q for q, _ in sorted(individual_questions, key=lambda x: x[1], reverse=True)]
    lines = []
    for repo in record["repos"]:
        slug = repo["slug"]
        issues = boards[slug][0]
        by_number = None if issues is None else {str(i["number"]): i for i in issues}
        for n, why in ((facts.get(slug) or {}).get("skipped") or {}).items():
            if "owner-gated" not in why or (by_number is not None and n not in by_number):  # one closed since the skip waits on nobody
                continue
            if by_number is None:
                title, waits = "", "unknown"
            else:
                title = f" {safe(by_number[n].get('title'), 60)}"
                waits = ", ".join(f"#{i['number']}" for i in issues if int(n) in i["blocked_by"]) or "no open story names it as a blocker"
            lines.append(f"- {slug}#{n}{title}: the run skipped it as owner-gated. Waits on it: {waits}. Recommendation: unknown.")
    if any(facts.get(r["slug"]) is None for r in record["repos"]):
        lines.append("- Skipped owner-gated stories: unknown, because the run log could not be read.")
    if any(len(group) > 1 for group in groups.values()):
        room = QUEUE_BYTES - sum(len(line.encode()) + 1 for line in [*lines, QUEUE_POINTER])
        kept = []
        for line in questions:
            room -= len(line.encode()) + 1
            if room < 0:
                break
            kept.append(line)
        return [*kept, *lines, QUEUE_POINTER]
    return [*questions, *lines] or [REPORT_NOTHING]


def _open_lines(record: dict, facts: dict, boards: dict, queued: list[dict] | None) -> list[str]:
    lines, total, unread = [], 0, False
    for repo in record["repos"]:
        slug = repo["slug"]
        issues, why_unread = boards[slug]
        lines += ["", f"### {slug}"]
        if issues is None:
            unread = True
            lines.append(f"- Open stories: unknown, because they were not read from the board: {_sentence(safe(why_unread))}")
            continue
        total += len(issues)
        found = facts.get(slug) or {"stopped": {}, "skipped": {}}
        waiting = {str(i.get("key") or "").rsplit(":", 1)[-1] for i in queued or []}
        for issue in sorted(issues, key=open_issues.rank):
            n = str(issue["number"])
            if f"{slug}#{n}" in waiting:
                why = "it waits on your answer"
            elif n in found["stopped"]:
                why = f"the run stopped it: {safe(found['stopped'][n])}"
            elif issue["held"]:
                why = safe(issue["held"])
            elif n in found["skipped"]:
                why = f"the run skipped it: {safe(found['skipped'][n])}"
            else:
                why = "unknown, no record says why"
            lines.append(f"- #{n} {safe(issue.get('title'), 60)}: {_sentence(why)}")
        if not issues:
            lines.append(REPORT_NOTHING)
    return lines + ["", f"In all: {total} open" + (" in the repos that were read, so the total is unknown." if unread else ".")]


def _goal_line(record: dict) -> str:
    """The run's stated goal with the verdict its reviewer gave when the run ended, or that no goal was stated. A run whose check is missing says unknown."""
    if not record.get("goal"):
        return "No goal was stated."
    check = record.get("goal_check") or {}
    verdict = check.get("verdict") or "unknown"
    return f"Goal: {_sentence(safe(record['goal']))} Verdict: {verdict}. {_sentence(safe(check.get('evidence') or 'The goal was not checked.', None))}"


def build_report(record: dict, log: list[dict] | None, boards: dict, queued: list[dict] | None, changes: list[str] | None) -> str:
    """The report of an ended run, from its RECORD, the kept run-log rows, each repo's board_open answer by slug, the open owner-queue items and the
    maintenance log's changes. None for any of the last four reads as unknown. It is plain sentences and short lists with no table."""
    from lib import cmd_headsdown  # it imports this module
    start, end = record["start"], record["ended"]
    # only the drains' rows: a story built in a chat during the run is not the run's work
    mine = {repo["slug"]: [r for r in log or [] if intake.runner(r) == "drain"
                           and (r["slug"] == repo["slug"] if r.get("slug") else r.get("repo") == repo["name"])] for repo in record["repos"]}
    facts = {slug: None if log is None else _run_facts(
    [r for r in rows if int(start) <= figures.epoch(r.get("at")) <= end]) for slug, rows in mine.items()}
    lines = ["# Heads down run report", ""]
    if live := cmd_headsdown.active(time.time()):
        if live.get("start") > start:
            lines.append(f"A heads down run is in progress, started {figures.minute(live['start'])}.")
            lines.append("")
    why = record.get("why", "")
    lines.append(f"The run started {figures.minute(start)} and ended {figures.minute(end)}. {why}".rstrip())
    lines.append(_goal_line(record))
    lines += ["", "## What we did", *_did_lines(record, facts)]
    lines += ["", "## Where we need you", "", *_need_lines(record, facts, boards, queued)]
    lines += ["", "## What is still open", *_open_lines(record, facts, boards, queued)]
    lines += ["", "## Speed and cost", "", *figures.speed_lines(record, log, mine, start, end)]
    if notes := [n for name in agent_loop.LIMITS if (n := agent_loop.limit_note(name))]:
        lines += ["", "## Limits", "", *(f"- {n}" for n in notes)]
    lines += ["", "## What changed on the computer", ""]
    stated = []
    if changes is None:
        stated.append("- Maintenance changes: unknown, because the maintenance log could not be read.")
    elif changes:
        stated += ["The maintenance log states these, and the run did not check them, so they are unverified:", *(f"- {_sentence(safe(c))}" for c in changes)]
    lines += stated or ["- No record states a change."]
    lines.append("Only a change that a record states is listed. A change no record states is not here.")
    return "\n".join(lines) + "\n"


def write_report(record: dict, opened=board_open) -> Path:
    """Write the ended run's report, save its day, mark it unshown and return the path."""
    def read(source):
        try:
            return source()
        except (OSError, ValueError, KeyError):
            return None

    boards = {}
    for repo in record["repos"]:
        try:
            boards[repo["slug"]] = opened(repo)
        except Exception as exc:  # noqa: BLE001 -- one board that cannot be read never loses the report
            boards[repo["slug"]] = None, f"{type(exc).__name__}: {exc}"
    text = build_report(record, read(kept_rows), boards, read(cmd_owner.open_items), read(lambda: maintenance_changes(record["start"], record["ended"])))
    path = report_path()
    failure_log.write_private(path, text)
    failure_log.write_private(path.with_suffix(".unshown"), "")
    from lib import report_days  # it imports this module
    with contextlib.suppress(Exception):  # the report is written; a figure fault never loses it
        report_days.save_day(figures.day(record["ended"]))
    return path


def claim_report() -> str:
    """The newest run report that no chat has shown, marked as shown by this call, or ''."""
    try:
        text = report_path().read_text(encoding="utf-8")
        report_path().with_suffix(".unshown").unlink()  # fails when none is marked or another chat took it first
    except OSError:
        return ""
    return text

