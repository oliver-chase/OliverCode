"""Launcher commands `watch` and `where` (where things stand, from local logs, claims and the owner queue) and the figures they share with the drain, heads down, landing, intake and the session hooks, from local logs and gh REST, with no model call.
The needs-you and landings text that cmd_owner, cmd_land and report_days import lives here too. When a heads down run ends, `write_report` saves one report of every repo it worked to `headsdown/report.md` in the OliverCode home, and `olivercode report --run` prints it on request."""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from lib import agent_loop, cmd_owner, failure_log, figures, intake, local_config, open_issues, owner_queue, run_lock, saved_state
from lib.claims import read_claims
from lib.drain_io import DROUGHT
from lib.local_config import OC_ROOT
from lib.status_rows import CLEAN_STOPS, kept_file_lines, kept_rows, safe, story_rows, tag_repos

sys.path.insert(0, str(OC_ROOT / "skills" / "backlog" / "scripts"))
import log_action  # noqa: E402

STALL_MINUTES = run_lock.STALL_MINUTES  # a building story with no claim or run-log row newer than this is reported as stalled
SHARED_SECONDS = 25  # a `where --json` answer is reused by every session for this long; a Stop asks with --fresh


def claims(now: float, slug: str = "") -> dict:
    """The dispatch claims younger than the claim window, by story key 'owner/repo#N', each with its agent and its time, of SLUG's repo or of every repo
    with no slug."""
    held = read_claims()
    limit = log_action.CLAIM_HOURS * 3600
    return {key: mine for key, mine in held.items() if isinstance(mine, dict) and now - float(mine.get("at", 0)) < limit
            and (not slug or key.rsplit("#", 1)[0] == slug)}


def runner_alive(repo: str = "") -> bool:
    """True when a drain process runs on this machine, read from the process table: REPO's drain when named (its name or a path ending in it), else any. No model call."""
    # -a: on macOS a plain pgrep skips its caller's ancestors, so a drain that rewrites a page never finds itself.
    # The pattern takes `olivercode` as the program's own path, so a process that only names `olivercode drain` in its arguments is not a drain
    pattern = f"(^|/)olivercode drain (\\S*/)?{re.escape(repo)}( |$)" if repo else "(^|/)olivercode (drain)( |$)"
    try:
        return subprocess.run(["pgrep", "-fa", pattern], capture_output=True).returncode == 0
    except OSError:
        return False


def next_ready(log: list[dict], slug: str = "", claims: dict = {}) -> str | None:
    """The first story with no live claim in CLAIMS among those SLUG's drain last said it can start, or of any repo's drain with no slug.
    None when no drain has recorded a queue for it, '' when the last drain said it can start none, and a story landed or closed since then is left out."""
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
            f"Stop that run with `kill {pid}`: its SIGTERM releases the claim and the run lock, and the story stops on Backlog until a reader, the owner or the run puts it on Ready.")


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


def _landed_last(rows: list[dict]) -> bool:
    """True when a story's newest stage row is landed or closed: its claim is held only until the release, so nothing is building for it."""
    return [r["stage"] for r in rows if r.get("stage")][-1:] in (["landed"], ["closed"])


def building_line(n: str, slug: str, claim_at: float, log: list[dict], now: float) -> str:
    """'#7 in repo: validating for 3 minutes, 5 minutes in all' from the story's stage rows. The stage time runs from the latest stage row and the total from the
    claimed row."""
    stage, repo, since, began = story_stage(n, claim_at, log)
    rows = _story_rows(log, f"story-{n}")
    spent = figures.spend_words(figures.row_tokens(rows), figures.row_cost(rows))
    return (f"#{n} in {repo or slug.rsplit('/', 1)[-1]}: {stage} for {figures.minutes(now - since)}, {figures.minutes(now - began)} in all" + (f", {spent} so far." if spent else "."))


LONG_MINUTES = 45  # a story worked on longer than this is called long: nine in ten landings finish within it


def banner(now: float, began: float, counts: tuple[int, int, int], building: list[tuple[str, float, float]], lead: str = "") -> str:
    """The one text of every drain notification, state first: LEAD when the caller has one, else that the longest idle story is stuck, that the longest story runs long, or that the run works and needs nothing.
    Then how long the run has gone, its (landed, stopped, left) COUNTS and, unless LEAD named it, the current story; BUILDING holds each story's (title, claimed at, last progress at)."""
    title, claimed, progress = max(building, key=lambda b: (now - b[2], now - b[1]), default=("", now, now))
    words, total, idle = figures.short_title(title), int((now - claimed) // 60), int((now - progress) // 60)
    named = not lead and bool(building) and (idle >= STALL_MINUTES or total > LONG_MINUTES)
    lead = lead or (f"Stuck: {words}, no progress for {idle} minutes." if building and idle >= STALL_MINUTES
                    else f"Running long: {words}, {total} minutes." if building and total > LONG_MINUTES else "Working, nothing needs you.")
    landed, stopped, left = counts
    now_on = f" Now: {words}, {total} min." if building and not named else ""
    return f"{lead} Run {figures.minutes(now - began)}: {landed} landed, {stopped} stopped, {left} left.{now_on}"


def since_rows(log: list[dict], slug: str, since: float) -> list[dict]:
    """SLUG's stage rows written since SINCE, when its run began."""
    return [r for r in own_rows(log, slug) if r.get("stage") and figures.epoch(r.get("at")) >= since]


def where_banner(now: float, held: dict, log: list[dict], slug: str, since: float) -> str:
    """The banner of SLUG's live run, from the log and the claims alone: the rows since SINCE, when the run began, and for each story HELD its title
    (from its claimed row) and its last log row."""
    rows = since_rows(log, slug, since)
    building = []
    for key, mine in held.items():
        n = key.rpartition("#")[2]
        mine_rows = [r for r in own_rows(log, slug, n) if r.get("story") == f"story-{n}"]
        if _landed_last(mine_rows):
            continue
        title = next((r["title"] for r in reversed(mine_rows) if r.get("title")), "a story")
        building.append((title, float(mine.get("at", 0)), max([float(mine.get("at", 0)), *(figures.epoch(r.get("at")) for r in mine_rows)])))
    queued = next((r for r in reversed(rows) if r.get("stage") == "queue"), {})
    count = lambda stage: sum(r.get("stage") == stage for r in rows)
    began = figures.epoch(rows[0].get("at")) if rows else now
    left = max(0, queued.get("waiting", len(queued.get("ready", []))) - len(held))
    last = max((figures.epoch(r.get("at")) for r in rows if r.get("stage") == "landed"), default=began)
    dry = f"No story has landed for {int((now - last) // 60)} minutes." if (building or left) and now - last >= DROUGHT else ""  # a drought never reads as "nothing needs you"
    return banner(now, began, (count("landed"), count("stopped"), left), building, dry)


def landings(log: list[dict]) -> list[dict]:
    """The stories the runner landed, newest first, each as {story, repo, at, build, check, land, total, cost}; a stage's time is the `seconds` of the row after it, summed over repeats.
    A story is keyed by its repo as well, so a number two repos reuse is two stories."""
    found, tagged, mine = [], tag_repos(log), {}
    for repo, r in tagged:  # one pass: a scan of the log for each landing grew with the square of the log
        mine.setdefault((repo, str(r.get("story")).removesuffix("-review")), []).append(r)
    for repo, story in dict.fromkeys((repo, str(r.get("story"))) for repo, r in tagged if r.get("stage") == "landed"):
        rows = _story_rows(mine[repo, story.removesuffix("-review")], story, upto="landed")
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


def _restarting(rows: list[dict]) -> bool:
    """True when ROWS end in the run-end row of a drain that starts itself again."""
    return [r["stage"] for r in rows[-2:]] == ["restarting", "run-end"]


def _drain_holds(repo: str, rows: list[dict], alive) -> bool:
    """True while a drain holds REPO: its run lock, or its drain process between a restart's two runs."""
    return alive() or (_restarting(rows) and runner_alive(repo))


def run_rows(log: list[dict], repo: str) -> list[dict]:
    """REPO's stage rows of its latest run, with the runs before it that restarted into it."""
    rows = [r for r in log if r.get("repo") == repo and r.get("stage")]
    start = 0
    for i in range(len(rows) - 1):
        if rows[i]["stage"] == "run-end" and not _restarting(rows[max(i - 1, 0):i + 1]):
            start = i + 1
    return rows[start:]


def next_step(repo: str, counted: dict, skipped: dict, limited: bool, held: bool = False, ended: bool = False, capped: str = "", owner_stopped: bool = False) -> str:
    """The `Next:` line after a run's end: a run that landed a story and left one to build or retry tells the session to start the drain again, unless a usage limit, a GitHub hold, its end time or its spending cap stopped it.
    Otherwise the step names the owner's work, or the step that needs no owner, and one that stopped ten stories names the step that fixes them; CAPPED is that step's line, or ""."""
    if capped:
        return capped
    if owner_stopped:
        return "Next: start no new run, since the owner stopped this one."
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
    return f"{run_end_line(counted)} {' '.join(why.split())}{skip_text(last)}\n{next_step(repo, counted, last.get('skipped', {}), limited, held, ended, cap_next(last), cmd_drain.OWNER_STOPPED in (last.get("reason") or ""))}"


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
        idle = 0 if _drain_holds(repo, rows, alive) else idle + 1
        sleep(10)  # each check parses the whole run log, so a short pause costs processor time all run long
    out(exit_line(repo, run_rows(run_log(), repo)))
    return 0


def command_watch(argv: list[str], sleep=time.sleep, out=print, alive=None) -> int:
    """`watch REPO --until-exit` prints only the one line of wait_for_exit, which is the form a session runs in the background to learn that a run ended.
    The progress read is `where`."""
    from lib import cmd_drain, drain_io
    repo = drain_io.resolve_repo(argv[0]) if len(argv) == 2 and argv[1] == "--until-exit" else None
    if not repo:
        out("Usage: olivercode watch REPO --until-exit")
        return 1
    slug = cmd_drain.slug_of(repo)
    return wait_for_exit(repo.name, alive or (lambda: bool(live_run(slug, time.time()))), sleep, out)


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


def clock(at: float, now: float) -> str:
    """'4:15 p.m. EST' for AT in the owner's timeZone (this computer's when none is set) and its own zone name, with the date ahead of it when AT is not today."""
    then, today = datetime.fromtimestamp(at).astimezone(local_config.zone()), datetime.fromtimestamp(now).astimezone(local_config.zone())
    text = f"{then.hour % 12 or 12}:{then:%M} {'a.m.' if then.hour < 12 else 'p.m.'} {then:%Z}"
    return text if then.date() == today.date() else f"{then:%Y-%m-%d} {text}"


def day_spend(today: list[dict], stamp: float) -> str:
    """Today's spend in words. It is kept in the OliverCode home, and a day's figure never goes down when the log rolls rows away."""
    kept = saved_state.read(file := saved_state.path("spend-today.json"))
    same = kept.get("day") == figures.day(stamp)
    tokens, cost = max(figures.row_tokens(today), kept.get("tokens", 0) * same), max(figures.row_cost(today), kept.get("cost", 0) * same)
    with contextlib.suppress(OSError):  # a home that cannot be written still reads
        saved_state.write(file, {"day": figures.day(stamp), "tokens": tokens, "cost": cost})
    return figures.spend_words(tokens, cost) or "none recorded"


def run_entries(stamp: float, log: list[dict], held: dict, heads: dict) -> list[dict]:
    """One row for each repo with a run lock, live or dead, for the status band: {repo, state, detail, stories, landed, left, heads_down}; `state` is building, stopping, waiting, stuck (nothing landed for STALL_MINUTES) or died.
    `left` comes from the repo's last queue row, so it reads no board."""
    # shortcut: how long a run waits for a builder is counted from its last log row, since the lock holds no time for it, upgrade when it records one.
    named = {r["slug"]: r for r in heads.get("repos", [])}
    entries = []
    for slug, rec, why in run_lock.locks(stamp):
        since = float(rec.get("since", stamp))
        rows = since_rows(log, slug, since)
        quiet = max([since, *(figures.epoch(r.get("at")) for r in rows if r.get("stage") == "landed")])
        idle = max([since, *(figures.epoch(r.get("at")) for r in rows)])
        queued = next((r for r in reversed(own_rows(log, slug)) if r.get("stage") == "queue"), {})
        done = {r.get("story") for r in own_rows(log, slug) if r.get("stage") in ("landed", "closed") and r.get("at", "") > queued.get("at", "")}
        listed = queued.get("ready", [])
        left = queued.get("waiting", len(listed)) - sum(f"story-{n}" in done for n, _ in listed)
        state, detail = "building", ""
        if why:
            state, detail = "died", f"at {clock(float(rec.get('beat', since)), stamp)}"
        elif rec.get("stopping"):
            state, detail = "stopping", "after its work in progress"
        elif rec.get("waiting"):
            state, detail = "waiting", f"for a free builder, {int((stamp - idle) // 60)} min"
        elif (stamp - quiet) / 60 > STALL_MINUTES:
            state, detail = "stuck", f"nothing landed in {int((stamp - quiet) // 60)} min"
        stories = [f"#{key.rpartition('#')[2]} {story_stage(key.rpartition('#')[2], float(mine.get('at', 0)), own_rows(log, slug, key.rpartition('#')[2]))[0]}"
                   for key, mine in sorted(held.items()) if key.rpartition("#")[0] == slug] if not why else []
        tag = ""
        if slug in named:
            until = f"until {clock(heads['until'], stamp)}" if heads.get("until") else "no end time"
            tag = f"heads down, {until}, " + (f"${heads['cap']:.2f} cap" if heads.get("cap") else "no cap")
        entries.append({"repo": slug.rsplit("/", 1)[-1], "slug": slug, "state": state, "detail": detail, "stories": stories,
                        "landed": sum(r.get("stage") == "landed" for r in rows), "left": left, "heads_down": tag})
    for slug, rec in run_lock.finishers(stamp):
        entries.append({"repo": slug.rsplit("/", 1)[-1], "slug": slug, "state": "building", "detail": "", "stories": [f"#{n}" for n in rec.get("building") or []],
                        "landed": 0, "left": 0, "heads_down": ""})
    return sorted(entries, key=lambda e: e["repo"])


_TOOL = re.compile(r"`[^`]*`|\S*[/\\]\S*")  # a command or a path: a Needs me line leaves it out


def short_line(step: str) -> str:
    """The first sentence of a step in plain words, with no path, command, output or `Fix:` trailer, cut at a word near 120 characters.
    A step with no sentence to cut shows its first line."""
    head = re.split(r"\s+Fix:|\n", str(step).strip(), maxsplit=1)[0]
    first = re.split(r"(?<=[.?!])\s", head, maxsplit=1)[0]
    flat = " ".join(_TOOL.sub("", first).split()) or head
    return safe(flat[:120].rsplit(" ", 1)[0] + "..." if len(flat) > 120 else flat, None)


def needs_list(items: list[dict]) -> list[dict]:
    """The owner's open items as decisions (cmd_owner.decision_groups): one decision is one line, with its count, repos and story numbers when it
    holds several. `line` is the question in plain words and the recommendation or `Your choice.`; `full` is each item's whole text, which Details opens."""
    out = []
    for group in cmd_owner.decision_groups(items):
        repos = sorted({str(i.get("repo") or "") for i in group} - {""})
        rec = next((i["recommend"] for i in group if i.get("recommend")), "")
        choice = f"Recommended: {_sentence(short_line(rec))}" if rec else "Your choice."
        question = _sentence(short_line(group[0]["step"]))
        if len(group) > 1:
            refs = ", ".join(dict.fromkeys(f"#{i['story']}" if i.get("story") else f"#{i['id']}" for i in group))
            question = f"{len(group)} items{' in ' + ', '.join(repos) if repos else ''} ({refs}): {question}"
        out.append({"repo": repos[0] if len(repos) == 1 else "", "line": f"{question} {choice}",
                    "full": "\n".join(f"#{i['id']} {i['step']}" for i in group)})
    return sorted(out, key=lambda o: (not o["repo"], o["repo"]))


def needs_line(needs: list[dict], others: int, name: str = "") -> str:
    """The `Needs you:` line from needs_list's NEEDS. With no NAME each decision names its repo first; with one, the line says how many of the
    OTHERS are in other repos. Three decisions show and the rest are counted."""
    see = "see `olivercode owner list`"
    texts = [f"{n['repo']}: {n['line']}" if n["repo"] and not name else n["line"] for n in needs]
    notes = ([f"and {len(texts) - 3} more"] if len(texts) > 3 else []) + ([f"{others} in others"] if name and others else [])
    note = f" ({'; '.join(notes)}; {see})" if notes else ""
    if not texts:
        return f"Needs you: nothing in this repo{note}." if name and others else "Needs you: nothing."
    return "Needs you: " + "; ".join(texts[:3]) + note


def plan_line(plan: dict) -> str:
    """What a heads down run is building, what is queued and why, from the plan it keeps in its record."""
    building, queued = plan.get("building") or [], plan.get("queued") or []
    cause = f" because {plan['cause']}" if plan.get("cause") else ""
    return (f"Building {', '.join(building) or 'nothing'}; {len(queued)} queued{': ' + ', '.join(queued) if queued else ''}; "
            f"{plan.get('limit')} {'builder' if plan.get('limit') == 1 else 'builders'} at once{cause}.")


def run_line(record: dict, now: float) -> str:
    """The heads down run's repos, spend, cap and end time, or ''."""
    if not record:
        return ""
    repos = ", ".join(r["slug"] for r in record.get("repos", []))
    spent = f"${record.get('spent', 0.0):.2f}"
    cap = f"${record['cap']:.2f} cap" if record.get("cap") else "no spending cap"
    until = f"until {clock(record['until'], now)}" if record.get("until") else "no end time"
    plan = f" {plan_line(record['plan'])}" if record.get("plan") else ""
    return f"Heads down: {repos}, spent {spent}, {cap}, {until}.{plan}"


def command_where(argv: list[str], out=print, alive=None) -> int:
    """`where [REPO] [--json]` answers where things stand (what is building, what landed, the next Ready story, what waits on the owner, today's spend and the last check's problem) from the log, claims, owner queue and maintenance log only: no model and no GitHub call.
    With --json it prints {"lines", "needs", "spend", "problem", "building", "landed", "landed_by", "updated", "runs"} for other surfaces to read.
    Without a repo, that answer is saved and reused for SHARED_SECONDS; --fresh recomputes it."""
    from lib import cmd_drain, cmd_headsdown, drain_io
    as_json = "--json" in argv
    fresh = "--fresh" in argv
    argv = [a for a in argv if a not in ("--json", "--fresh")]
    repo = drain_io.resolve_repo(argv[0]) if argv else None
    if (argv and not repo) or len(argv) > 1:
        out("Usage: olivercode where [REPO] [--json]")
        return 1
    stamp = time.time()
    cache = saved_state.path("where-json.json")
    if as_json and not repo and not fresh:  # the strip's answer is shared: a session that asked moments ago is answered from the saved one
        kept = saved_state.read(cache)
        if isinstance(kept.get("answer"), dict) and isinstance(kept.get("at"), (int, float)) and 0 <= stamp - kept["at"] < SHARED_SECONDS:
            out(json.dumps(kept["answer"]))
            return 0
    slug = cmd_drain.slug_of(repo) if repo else ""
    alive = alive or (lambda: bool(live_run(slug, time.time())) if slug else runner_alive())
    every = failure_log.run_log_rows()  # unfiltered: the validation rows carry the turns figures
    log = [row for row in every if "check" not in row]
    held = claims(stamp, slug)
    running = alive()
    lines = activity(stamp, held, every, running, next_ready(log, slug, held), run_holders(held, slug, stamp), slug)
    if slug and running:
        lines.insert(0, where_banner(stamp, held, log, slug, float(live_run(slug, stamp).get("since", stamp))))
    open_items = owner_queue.open_items()
    name = repo.name if repo else ""
    here = [i for i in open_items if not name or not i.get("repo") or i["repo"] == name]  # an item with no repo is for every repo
    needs = needs_list(here)
    today = [r for r in log if figures.day(figures.epoch(r.get("at"))) == figures.day(stamp)]
    spend = day_spend(today, stamp)
    problem = problem_line()
    run_record = cmd_headsdown.active(stamp)
    if as_json:
        landed_by: dict[str, list[str]] = {}
        for r in today:
            if r.get("stage") == "landed":
                landed_by.setdefault(str(r.get("repo")), []).append(_number(r))
        runs = run_entries(stamp, log, claims(stamp), run_record)
        answer = {"lines": lines, "needs": needs, "spend": spend, "problem": problem, "building": sum(len(r["stories"]) for r in runs),
                  "landed": sum(map(len, landed_by.values())), "landed_by": landed_by,
                  "updated": clock(max(figures.epoch(r.get("at")) for r in log), stamp) if log else None, "runs": runs}
        if not repo:
            with contextlib.suppress(OSError):  # a home that cannot be written still answers
                saved_state.write(cache, {"at": stamp, "answer": answer})
        out(json.dumps(answer))
        return 0
    run_msg = run_line(run_record, stamp)
    for line in [*lines, needs_line(needs, len(open_items) - len(here), name), f"Drain spend today: {spend}.", *(([run_msg] if run_msg else [])), *([problem] if problem else [])]:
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


def live_run(slug: str, now: float) -> dict:
    """The live run's record for SLUG's repo, else its live finishing run, else {}."""
    return run_lock.active(slug, now) or run_lock.finisher(slug)


def run_holders(claims: dict, slug: str, now: float) -> dict:
    """The live run's record, or {}, for SLUG's repo and for each repo a claim in CLAIMS names, by slug."""
    return {repo: live_run(repo, now) for repo in {slug, *(key.rpartition("#")[0] for key in claims)} if repo}


def building_block(now: float, claims: dict, log: list[dict], alive: bool, holders: dict | None = None,
                   slug: str = "") -> tuple[list[str], list[str]]:
    """The Building lines and their warnings: one line for each story building (stage, time in that stage and in all), or the idle or running line, and a warning for a stalled builder, a claim with no runner or a last run that did not stop cleanly.
    A story whose newest stage row is landed or closed raises nothing, `holders` holds each repo's live run by slug, and it reads only what it is given."""
    lines, warnings, holders = [], [], holders or {}
    for key, mine in sorted(claims.items()):
        repo, _, n = key.rpartition("#")
        rows = own_rows(log, repo, n)
        if _landed_last(rows):
            continue
        progress = max([float(mine.get("at", 0))]  # a reader's round is spend only
                       + [figures.epoch(r.get("at")) for r in rows if r["story"] == f"story-{n}"])
        if not alive:
            clears = datetime.fromtimestamp(float(mine.get("at", 0)) + log_action.CLAIM_HOURS * 3600, timezone.utc)
            lines.append(f"#{n} is claimed but nothing is building. The claim clears by itself at {local_config.local_time(clears)}.")
        elif (now - progress) / 60 <= STALL_MINUTES:
            lines.append(building_line(n, repo, float(mine.get("at", 0)), rows, now))
        elif not mine.get("release"):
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
    """The building lines, then the last three landings, the last run of SLUG's repo and the next Ready line, then the warnings.
    LOG is every run-log row and it reads only what it is given: with a SLUG only that repo's story rows, so another repo's stop or landing never shows."""
    stories = [row for row in log if "check" not in row]
    mine = own_rows(stories, slug) if slug else stories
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
    return story_rows(agent_loop.run_log_lines())


def _number(row: dict) -> str:
    return str(row.get("story")).rsplit("-", 1)[-1]


REPORT_NOTHING = "- Nothing."


def report_path() -> Path:
    return saved_state.path("headsdown/report.md")


def _sentence(text: str) -> str:
    return text if text.endswith((".", "?", "!")) else text + "."


def board_open(repo: dict) -> tuple[list[dict] | None, str]:
    """(the open stories of one repo of a run, read from its board now, ''), or (None, why they were not read). Each story carries `blocked_by`, the open
    stories that block it, and `held`, why a drain would not start it now, or ''. Epics are left out."""
    from lib import cmd_drain, drain_io
    io = cmd_drain.Io(Path(repo["path"]), repo["slug"])
    io.reread = True  # the shared board copy can be older than the run's last landing
    issues = io.list_open()
    if issues is None:
        return None, getattr(io, "unread", "") or "the board or the issues did not answer"
    numbers = {i["number"] for i in issues}
    found = []
    for issue in issues:
        if intake.is_epic(issue):
            continue
        blocked = io.blockers(issue, numbers)
        held = drain_io.skip_reason(issue, io.repo)[1] or (f"it is blocked by open {', '.join(f'#{n}' for n in blocked)}" if blocked else "")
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
    """The rewrites and backlog changes the run record holds for REPO, each marked unverified unless the record says it was checked.
    A step records them in the repo's entry: `rewrites` [{story, what}] and `changes` [{story, field, old, new}], each with `checked` true once the run read the result back."""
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
                          f"Answer them all: `olivercode owner done {shlex.quote(kind)} --answer \"WORD\"`.")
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
    period = record.get("period")
    lines = [f"# Report for the last {period:g} hours" if period else "# Heads down run report", ""]
    if live := cmd_headsdown.active(time.time()):
        if live.get("start") > start:
            lines.append(f"A heads down run is in progress, started {figures.minute(live['start'])}.")
            lines.append("")
    if period:
        lines.append(f"The period started {figures.minute(start)} and ends {figures.minute(end)}.")
    else:
        lines.append(f"The run started {figures.minute(start)} and ended {figures.minute(end)}. {record.get('why', '')}".rstrip())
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


def report_text(record: dict, opened=board_open) -> str:
    """The report of RECORD, a run's or a period's, with each board, the run log, the owner queue and the maintenance log read now."""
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
    return build_report(record, read(kept_rows), boards, read(owner_queue.open_items), read(lambda: maintenance_changes(record["start"], record["ended"])))


def period_record(hours: float, now: float, rows: list[dict]) -> dict:
    """A record for the last HOURS up to NOW, for build_report: the repos of the drains' ROWS in those hours and what they cost. A check row or a row naming no repo adds no repo, and only an unpriced round makes the spend partial."""
    from lib import drain_io
    start = now - hours * 3600
    mine = [r for r in rows if intake.runner(r) == "drain" and start <= figures.epoch(r.get("at")) <= now]
    repos = {}
    for r in mine:
        slug = r.get("slug") or r.get("repo")
        if not slug or r.get("check"):
            continue
        found = drain_io.resolve_repo(str(slug).rsplit("/", 1)[-1])
        repos.setdefault(slug, {"slug": slug, "name": str(slug).rsplit("/", 1)[-1], **({"path": str(found)} if found else {})})
    costs = [r.get("cost_usd") for r in mine if "round" in r]
    return {"start": start, "ended": now, "period": hours, "cap": None, "spent": sum(c for c in costs if c), "partial": None in costs, "repos": list(repos.values())}


def write_report(record: dict, opened=board_open) -> Path:
    """Write the ended run's report, save its day and return the path."""
    path = report_path()
    failure_log.write_private(path, report_text(record, opened))
    from lib import report_days  # it imports this module
    with contextlib.suppress(Exception):  # the report is written; a figure fault never loses it
        report_days.save_day(figures.day(record["ended"]))
    return path
