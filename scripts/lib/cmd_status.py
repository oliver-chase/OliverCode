"""Launcher command `status`: the open story count, the landing rate, the tokens per closed story and the projected zero date for this repo, from gh REST only, with no model call.

`olivercode status [--root DIR]` reads the repo's open count and the stories opened and closed in the last seven days. A falling count prints the stories
landed per day and the date the count reaches zero at that pace. A flat or rising count prints the same figures and says the date is not reachable.

`olivercode status digest [--root DIR]` writes the same board figures with the open stories in priority order, the last five landed, what waits on the owner
and the run-log rows to `status-digest.md` in the OliverCode home, at most DIGEST_TOKENS tokens. A new owner thread starts from that file
alone (#892), and the session-start hook refreshes it and prints `session_lines` (#985). It calls no model.

`olivercode status usage [--days N | --hours N]` compares the last N days or hours with the same length before, and each OliverCode release the rows name, from
the kept run log, the failure log and the Claude Code transcripts on this computer (#1608). It and the digest name each confirmed rise in a size's figures, a
repo's test run (#1691) or a scheduled task's tokens per run (#1696). A release is the commits on origin/main after one archive/main tag up to the next, and
it lists each release's daily checks beside its rows (#1624). It also compares the user's repos with each other and names one that is far slower or costs far more,
a line only this report holds, and prints the latest daily check, install and update (#1732). It changes no file and makes no network or model call.

When a heads down run ends, `write_report` saves one report of every repo it worked to `headsdown/report.md` in the OliverCode home, and the next new chat shows
it once (#1662). It reads the run record, the run log, the transcripts on this computer, the owner queue, the open stories on each board and the maintenance
log, with no model call. `window_split` splits a window's time, tokens and API-price dollars into chats, builders, readers, drain overhead and keep-awake (#1661).
"""

from __future__ import annotations

import functools
import json
import math
import os
import re
import statistics
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lib import agent_loop, cmd_owner, failure_log, gh_budget, gitfiles, local_config, intake, open_issues, repo_state, run_lock, schedules, usage_sessions
from lib.local_config import OC_ROOT

sys.path.insert(0, str(OC_ROOT / "skills" / "backlog" / "scripts"))
import issue_count  # noqa: E402
import log_action  # noqa: E402

DAYS = 7
STALL_MINUTES = run_lock.STALL_MINUTES  # a building story with no claim or run-log row newer than this is reported as stalled (#987)
CLEAN_STOPS = ("", "end_turn", "completed")  # the stop reasons that end a round without trouble
DIGEST_TOKENS = 1500
DIGEST_CHARS = 3  # characters per token in the estimate: English runs near four, and ids, paths and code run shorter, so three keeps the digest under the limit
OPEN_SHOWN = 10  # the open stories the digest lists, highest priority first
DIGEST_ITEMS = 5  # the latest landed stories, run-log rows and owner items the digest keeps before it trims to the limit
MIN_SIZED = 5  # stories of one size that must reach staging in the window before status compares them (#1301)
PRICE_NOTE = "API-price equivalent, not billed"  # the label on every dollar figure a build produces: builds run on the subscription, so nothing is billed (#1526)
YARDSTICK_NOTE = "API-price yardstick, not spend"  # the label on a benchmark or ceiling dollar figure
BENCHMARKS = {"XS": (21, 0.14)}  # size -> (minutes, dollars) from the 23 Nov baseline in #1246; shortcut: only XS is measured, add a size once its baseline is set
USAGE = "Usage: olivercode status [--root DIR] | olivercode status digest [--root DIR] | olivercode status usage [--days N | --hours N]"
MAX_DAYS = 3650  # the longest period `status usage` compares, which keeps both periods inside the dates Python can print
STAGES = ("building", "validating", "landing")  # the stages whose time a landed story reports
LINE_KEYS = ("test_added", "test_removed", "other_added", "other_removed")  # the changed lines a drain's landed row holds (#1761)
SIZES = ("XS", "S", "M", "L", "XL")
RISE_NEW, RISE_BEFORE, RISE_NEEDED = 15, 30, 30  # the newest figures, the most compared before them and the fewest a comparison needs (#1691)
RISE_RATIO, RISE_SCORE, RISE_POINTS = 1.25, 2, 15  # a rise's least ratio of medians and rank score, and a first-time fall's least points
RISE_STAGE_SECONDS, RISE_TEST_SECONDS = 60, 30  # the least a stage's and a test run's median must grow
RUN_NEW, RUN_NEEDED = 10, 20  # a scheduled task's newest runs, compared with up to RISE_BEFORE before them, and the fewest with recorded tokens (#1696)
DIGEST_RISES = 3
BETWEEN_NEW, BETWEEN_NEEDED = 15, 10  # a repo's newest figures compared with another repo's, and the fewest it needs (#1732)
BETWEEN_RATIO = 2  # the least ratio of a far slower repo's median to the lowest one, beside a floor and a rank score of RISE_SCORE
BETWEEN_LAND_SECONDS, BETWEEN_TEST_SECONDS, BETWEEN_COST = 300, 60, 0.25  # the floors: the least seconds or dollars it must be above the lowest median
NOT_COMMIT_GATES = ("maintain", "policy", "hook-crash", "pre-push")  # failure-log names that are no commit gate's block, as is every name ending in _guard
STOP_KINDS = (  # (pattern in a stopped row's reason, the reason `status usage` counts it under); the first match wins
    (r"(?:Landing refused|waits in Backlog): ([a-z][a-z-]+)", r"landing refused: \1"),
    (r"^Close refused", "close refused"),
    (r"changed nothing in the worktree", "stuck, rounds changed nothing"),
    (r"failed validation the same way", "stuck, validation failed the same way"),
    (r"findings a second time|Held by the fresh reader", "held by the reader"),
    (r"reader failed", "reader failed"),
    (r"backstop", "spend backstop"),
    (r"usage limit", "usage limit"),
    (r"GitHub.*(?:hold|limit|points)", "GitHub limit"),
    (r"crashed or timed out", "builder crashed or timed out"),
    (r"no commit on the branch", "no commit"),
    (r"drain was stopped", "drain stopped by hand"),
)


def recent(slug: str, since: datetime, runner=issue_count.gh_list) -> list[dict] | None:
    """Issues (not pull requests) updated since `since`, or None when the read fails. Any issue closed or opened in the window was updated in it."""
    done = runner(["-X", "GET", f"repos/{slug}/issues", "-f", "state=all", "-f", f"since={since:%Y-%m-%dT%H:%M:%SZ}", "-f", "per_page=100", "--paginate", "--slurp"])
    if done.returncode != 0:
        return None
    try:
        pages = json.loads(done.stdout or "[]")
    except ValueError:
        return None
    rows = [row for page in pages for row in (page if isinstance(page, list) else [page])]
    return [row for row in rows if isinstance(row, dict) and "pull_request" not in row]


def _after(stamp: str | None, since: datetime) -> bool:
    return bool(stamp) and datetime.fromisoformat(stamp.replace("Z", "+00:00")) >= since


def summary(open_now: int, rows: list[dict], now: datetime, days: int = DAYS) -> str:
    """The status lines for an open count and the issues updated in the last `days`."""
    since = now - timedelta(days=days)
    opened = sum(1 for r in rows if _after(r.get("created_at"), since))
    closed = sum(1 for r in rows if r.get("state_reason") == "completed" and _after(r.get("closed_at"), since))
    rate = closed / days
    head = f"{open_now} open. In the last {days} days {closed} closed as completed and {opened} opened, so {rate:.1f} stories landed per day."
    if open_now == 0:
        return head + " The backlog is at zero."
    if closed <= opened:
        return head + " The count is flat or rising, so the projected zero date is not reachable at this rate."
    net = (closed - opened) / days
    zero = (now + timedelta(days=open_now / net)).date()
    return head + f" The count falls {net:.1f} per day, so it reaches zero on {zero:%Y-%m-%d}."


def live_claims(now: float) -> dict:
    """The dispatch claims younger than the claim window, by story key 'owner/repo#N', each with its agent and its time."""
    held = gh_budget.read_claims()
    limit = log_action.CLAIM_HOURS * 3600
    return {key: mine for key, mine in held.items() if isinstance(mine, dict) and now - float(mine.get("at", 0)) < limit}


def runner_alive() -> bool:
    """True when a drain or dispatch process runs on this machine, read from the process table. No model call (#987)."""
    try:
        # -a: on macOS a plain pgrep skips its caller's ancestors, so a drain that rewrites a page never finds itself (#1379).
        # The pattern takes `olivercode` as the program's own path, so a process that only names `olivercode drain` in its arguments is not a drain (#1907)
        return subprocess.run(["pgrep", "-fa", "(^|/)olivercode (drain|dispatch)( |$)"], capture_output=True).returncode == 0
    except OSError:
        return False


def _epoch(value) -> float:
    """A run-log row's time in epoch seconds, or 0 for a row that has none (rows written before #987 carry no time)."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def repo_claims(claims: dict, slug: str) -> dict:
    """The claims of SLUG's repo, or every claim when no slug is given."""
    return {key: mine for key, mine in claims.items() if not slug or key.rsplit("#", 1)[0] == slug}


def next_ready(log: list[dict], slug: str = "", claims: dict = {}) -> str | None:
    """The first story with no live claim in CLAIMS among those SLUG's drain last said it can start (#1486, #1570), or of any repo's drain with no slug.
    None when no drain has recorded a queue for it, so it is unknown (#1574). '' when the last drain said it can start none. A story landed or closed since then is left out.
    A queue row outside its repo's latest run is not read, so a run that stopped before it recorded a queue leaves it unknown (#1578)."""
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


def running_slugs(now: float) -> list[str]:
    """The repos whose drain holds the run lock now, read from the lock files with no GitHub call (#1579)."""
    slugs = []
    for record in sorted((gh_budget.home() / "runs").glob("*.json")):  # the lock file's name is the slug with '/' as '__' (run_lock.path)
        slug = record.stem.replace("__", "/")
        if run_lock.active(slug, now):
            slugs.append(slug)
    return slugs


def status_repos(slug: str, now: float) -> list[str]:
    """SLUG first, then every other repo whose drain runs now, so each one's next and last-run lines can name it (#1579). With no slug, just ''."""
    if not slug:
        return [""]
    return [slug] + [other for other in running_slugs(now) if other != slug]


def next_line(ready: str | None, slug: str = "") -> str:
    """The one `Next Ready` line status and watch print (#1574): the story the drain can start, nothing left to build when the last drain said none,
    or unknown until a drain has recorded a queue. It names SLUG's repo when one is given (#1579)."""
    name = f" for {slug}" if slug else ""
    if ready is None:
        return f"Next Ready{name}: unknown until a drain runs."
    return f"Next Ready{name}: {ready}." if ready else f"Next Ready{name}: nothing is left to build."


def stall_line(n: str, mine: dict, minutes: int, holder: dict | None) -> str:
    """The warning for a claim with no progress for STALL_MINUTES. While a run holds the repo, the warning names that run's process and the kill that
    stops it, which releases the claim (#1076). Dispatch would only join that run's queue, so it is named only when no run holds the repo."""
    if not holder:
        return f"Warning: the runner has stalled on #{n}. Nothing has moved for {minutes} minutes. Resume it with `olivercode dispatch {n}`."
    pid = holder.get("pid")
    return (f"Warning: #{n} holds a claim by {mine.get('agent')} with no progress for {minutes} minutes, while process {pid} holds the repo. "
            f"Stop that run with `kill {pid}`: its SIGTERM releases the claim and the run lock, and the story goes back to Ready. Then `olivercode drain REPO` builds it again.")


def minutes(seconds: float) -> str:
    """SECONDS as whole minutes in words, never negative."""
    count = int(max(0, seconds) // 60)
    return "under a minute" if count == 0 else f"{count} minute{'' if count == 1 else 's'}"


def _story_rows(log: list[dict], story: str, upto: str = "") -> list[dict]:
    """The log rows of one story (its builder and reader rounds and its stage rows) from its latest claimed row, so an earlier attempt is not counted. `upto`
    ends them at the story's latest row of that stage."""
    rows = [r for r in log if r.get("story") in (story, f"{story}-review")]
    if upto:
        rows = rows[: max(i for i, r in enumerate(rows) if r.get("stage") == upto) + 1]
    return rows[max((i for i, r in enumerate(rows) if r.get("stage") == "claimed"), default=0):]


def priced(rows: list[dict]) -> list[dict]:
    """The rows in ROWS that record a cost. A chat build's token rows hold none (#1533), so no cost figure counts them as free."""
    return [r for r in rows if r.get("cost_usd") is not None]


def _cost(rows: list[dict]) -> float:
    return sum(float(r["cost_usd"]) for r in priced(rows) if "round" in r)


def _tokens(rows: list[dict]) -> int:
    """The input, output, cache_read and cache_write tokens of the round rows in ROWS. A chat row that names no session is left out, since the stories one session
    built side by side each summed the same messages into such rows (#1621)."""
    return sum(int(r.get(k) or 0) for r in rows if "round" in r and (intake.runner(r) == "drain" or r.get("session"))
               for k in usage_sessions.TOKENS)


def token_words(count: float) -> str:
    """COUNT as '1.2 million tokens' from a million up, else '310,000 tokens'."""
    count = round(count)
    return f"{count / 1_000_000:.1f} million tokens" if count >= 1_000_000 else f"{count:,} token{'' if count == 1 else 's'}"


def spend_words(tokens: float, cost: float) -> str:
    """'310,000 tokens and $0.77 (API-price equivalent, not billed)', with only the part that was recorded, or '' when neither was."""
    dollars = f"${cost:.2f} ({PRICE_NOTE})" if cost else ""
    return " and ".join(part for part in (token_words(tokens) if tokens else "", dollars) if part)


def story_stage(n: str, claim_at: float, log: list[dict]) -> tuple[str, str | None, float, float]:
    """(stage, repo, since, began) for story N from its stage rows: `since` is when its latest stage began and `began` when it was claimed. A claim with no
    stage rows yet counts as claimed at the claim's own time (#1291)."""
    stages = [r for r in _story_rows(log, f"story-{n}") if r.get("stage")]
    if not stages:
        return "claimed", None, claim_at, claim_at
    began = _epoch(stages[0]["at"]) if stages[0]["stage"] == "claimed" else claim_at
    return stages[-1]["stage"], stages[-1].get("repo"), _epoch(stages[-1]["at"]), began


def building_line(n: str, slug: str, claim_at: float, log: list[dict], now: float) -> str:
    """'#7 in repo: validating for 3 minutes, 5 minutes in all' from the story's stage rows. The stage time runs from the latest stage row and the total from the
    claimed row (#1291)."""
    stage, repo, since, began = story_stage(n, claim_at, log)
    rows = _story_rows(log, f"story-{n}")
    spent = spend_words(_tokens(rows), _cost(rows))
    return (f"#{n} in {repo or slug.rsplit('/', 1)[-1]}: {stage} for {minutes(now - since)}, {minutes(now - began)} in all" + (f", {spent} so far." if spent else "."))


def _stage_seconds(rows: list[dict]) -> dict:
    """The seconds each of STAGES took in one story's ROWS, summed when it ran more than once: a stage's time is the `seconds` of the stage row after it. A stage
    the rows never finished is left out."""
    stages = [r for r in rows if r.get("stage")]
    took = {}
    for before, row in zip(stages, stages[1:]):
        if before["stage"] in STAGES:
            took[before["stage"]] = took.get(before["stage"], 0) + int(row.get("seconds") or 0)
    return took


def landings(log: list[dict]) -> list[dict]:
    """The stories the runner landed, newest first, each as {story, repo, at, build, check, land, total, cost}. A stage's time is the `seconds` of the row after
    it, summed when the story built or validated more than once, and the cost is the log's rounds between the claim and the landing (#1291). A story is keyed by
    its repo as well, so a number two repos reuse is two stories (#1863)."""
    found, tagged = [], tag_repos(log)
    for repo, story in dict.fromkeys((repo, str(r.get("story"))) for repo, r in tagged if r.get("stage") == "landed"):
        rows = _story_rows([r for heading, r in tagged if heading == repo], story, upto="landed")
        done = rows[-1]
        took = {**dict.fromkeys(STAGES, 0), **_stage_seconds(rows)}
        first = next(r for r in rows if r.get("stage"))
        found.append({"story": story, "repo": done.get("repo", ""), "at": _epoch(done.get("at")), "build": took["building"], "check": took["validating"],
                      "land": took["landing"], "total": _epoch(done.get("at")) - _epoch(first.get("at")), "cost": _cost(rows), "tokens": _tokens(rows)})
    return sorted(found, key=lambda f: f["at"], reverse=True)


def landing_detail(row: dict) -> str:
    """'Building took 3 minutes and $0.77, validation 1 minute, landing 2 minutes, 7 minutes in all.' for a landed row from landings (#1291)."""
    spent = spend_words(row.get("tokens", 0), row["cost"])
    cost = f" and {spent}" if spent else ""
    return f"Building took {minutes(row['build'])}{cost}, validation {minutes(row['check'])}, landing {minutes(row['land'])}, {minutes(row['total'])} in all."


def landing_line(row: dict, label: str) -> str:
    """'Last landed: #5 in r at 2026-11-22 04:17 EST. Building took ...', the landing's time in the owner's zone (#1486)."""
    return f"{label}: #{row['story'].rsplit('-', 1)[-1]} in {row['repo']} at {local_config.local_time(row['at'], '%Y-%m-%d %H:%M %Z')}. " + landing_detail(row)


CAP_NEXT = "Next: ask the owner before another drain starts."


def cap_text(row: dict) -> str:
    """' The spending cap was reached. ... Next: ...' for the run-end row of a drain that reached its cap, else '' (#1844)."""
    from lib import cmd_headsdown  # it imports this module
    reason = row.get("reason") or ""
    return f" {reason} {CAP_NEXT}" if cmd_headsdown.CAP_REACHED in reason else ""


def run_end_line(row: dict) -> str:
    """'Last run of o/r ended 2026-01-02 03:04 EST: 3 stories landed, 1 stopped.' from a drain's run-end row (#1276, #1486). It names the row's slug, or its repo
    for a row written before run-end rows carried a slug (#1579)."""
    name = row.get("slug") or row.get("repo")
    return f"Last run of {name} ended {local_config.local_time(_epoch(row.get('at')), '%Y-%m-%d %H:%M %Z')}: {row.get('landed', 0)} {'story' if row.get('landed', 0) == 1 else 'stories'} landed, {row.get('stopped', 0)} stopped."


def run_total(rows: list[dict]) -> dict:
    """The last row of ROWS, one run from run_rows, with its landed and stopped counts summed over the run and the runs that restarted into it (#1490, #1570). A story a restart carried over counts once (#1783)."""
    ends = [r for r in rows if r["stage"] == "run-end"]
    landed = sum(r.get("landed", 0) for r in ends)
    return {**rows[-1], "landed": landed, "stopped": sum(r.get("stopped", 0) - r.get("carried", 0) for r in ends)}


def last_run(log: list[dict], slug: str = "") -> list[str]:
    """run_end_line for the latest run-end row of SLUG's repo, or of any repo with no slug, counting only that repo's run, or nothing (#1570). A row
    written before run-end rows named their slug is matched by the repo's name."""
    for i in range(len(log) - 1, -1, -1):
        row = log[i]
        if row.get("stage") == "run-end" and (not slug or (row["slug"] == slug if "slug" in row else row.get("repo") == slug.rsplit("/", 1)[-1])):
            return [run_end_line(run_total(run_rows(log[:i + 1], row.get("repo")))) + cap_text(row)]
    return []


def skip_text(row: dict) -> str:
    """' Skipped #1: its board Status is Backlog, not Ready.' for each story a run-end row says the run did not start, or '' (#1510)."""
    return "".join(f" Skipped #{n}: {why}." for n, why in row.get("skipped", {}).items())


def watch_line(row: dict, log: list[dict]) -> str:
    """One plain line for a new stage row, stamped with the row's time in the owner's zone (#1486): '14:40 EST #7 in repo: validating', '14:40 EST #7 in repo:
    landed. Building took ...', '14:40 EST #7 in repo: stopped (Landing refused: weakened-test)'. A run-end row already carries its time (#1276),
    counts the runs in LOG that restarted into it (#1570) and is followed by the stories its run skipped (#1510). LOG ends at a run-end ROW."""
    if row["stage"] == "run-end":
        return run_end_line(run_total(run_rows(log, row.get("repo")))) + skip_text(row) + cap_text(row)
    stamp = local_config.local_time(_epoch(row.get("at")) or time.time(), "%H:%M %Z")
    n = str(row.get("story")).rsplit("-", 1)[-1]
    if row["stage"] == "landed":
        done = next((f for f in landings(log) if f["story"] == row["story"] and f["repo"] == row.get("repo")), None)
        return f"{stamp} #{n} in {row.get('repo')}: landed" + (f". {landing_detail(done)}" if done else ".")
    return f"{stamp} #{n} in {row.get('repo')}: {row['stage']}" + (f" ({row['reason']})" if row.get("reason") else "")


def _restarting(rows: list[dict]) -> bool:
    """True when ROWS end in the run-end row of a drain that starts itself again (#1480)."""
    return [r["stage"] for r in rows[-2:]] == ["restarting", "run-end"]


def _drain_holds(rows: list[dict], alive) -> bool:
    """True while a drain holds the repo: its run lock, or a drain process between a restart's two runs (#1494, #1535)."""
    # shortcut: between a restart's two runs any drain process counts as alive, so match this repo's process if another repo's drain ever holds a watch open.
    return alive() or (_restarting(rows) and runner_alive())


def run_rows(log: list[dict], repo: str) -> list[dict]:
    """REPO's stage rows of its latest run, with the runs before it that restarted into it (#1490)."""
    rows = [r for r in log if r.get("repo") == repo and r.get("stage")]
    start = 0
    for i in range(len(rows) - 1):
        if rows[i]["stage"] == "run-end" and not _restarting(rows[:i + 1]):
            start = i + 1
    return rows[start:]


def next_step(repo: str, counted: dict, skipped: dict, limited: bool, held: bool = False, ended: bool = False, capped: bool = False) -> str:
    """The `Next:` line after a run's end (#1571). A run that landed a story and left one to build or retry tells the session to start the drain
    again, unless a usage limit or GitHub hold stopped it. A run a GitHub hold stopped waits for the hold, then starts again, whatever it landed,
    since it never read the queue (#1578). Otherwise the step names the owner's work, or the step that needs no owner. A run that reached its end time
    never says to start the drain again (#1650). A run that reached its spending cap leaves the next drain to the owner (#1844)."""
    if capped:
        return CAP_NEXT
    if ended:
        return "Next: start no new run, since this one reached its end time."
    if held:
        return f"Next: wait for GitHub's hold to lift, then start the drain again: `olivercode drain {repo}`."
    can_build = counted["stopped"] > 0 or any(k in ("blocker", "other") for k in skipped.values())
    if not can_build:
        size = ", ".join(f"#{n}" for n, k in skipped.items() if k == "size")
        owner = ", ".join(f"#{n}" for n, k in skipped.items() if k == "owner")
        steps = ([f"split {size}, which needs splitting"] if size else []) + ([f"name {owner} to the owner once, as owner-gated"] if owner else [])
        return f"Next: {', and '.join(steps)}." if steps else "Next: nothing is left to build."
    if counted["landed"] and not limited:
        return f"Next: start the drain again without asking the owner: `olivercode drain {repo}`."
    return "Next: wait for the usage limit or GitHub hold to clear, or diagnose the failure and file it; no owner step is needed."


def exit_line(repo: str, rows: list[dict]) -> str:
    """The lines `watch --until-exit` prints for the run in ROWS: its landed and stopped counts and why it ended (#1490), then each story it
    skipped and why (#1510), then a `Next:` line (#1571). A run with no run-end row is counted from its story rows."""
    from lib import cmd_drain
    if not rows:
        return f"No drain is running for {repo}."
    last = rows[-1]
    ended = cmd_drain.END_REACHED in (last.get("reason") or "")
    if last["stage"] == "run-end":
        counted = run_total(rows)
        why = "It logged a restart and the new run never started." if _restarting(rows) else last.get("reason") or "No story it could start was left."
        limited = any(word in (last.get("reason") or "") for word in ("usage limit", "rate limit"))
        held = "GitHub" in (last.get("reason") or "") and "hold" in (last.get("reason") or "")  # a hold stops the run before it reads the queue (#1578)
    else:
        done = {r.get("story") for r in rows if r["stage"] in ("landed", "closed")}
        stopped = {r.get("story") for r in rows if r["stage"] == "stopped" and str(r.get("story")).startswith("story-")} - done
        counted = {**last, "landed": len(done), "stopped": len(stopped)}
        why = "It logged no run-end row, so no drain finished it."
        limited = held = False
    return f"{run_end_line(counted)} {' '.join(why.split())}{skip_text(last)}\n{next_step(repo, counted, last.get('skipped', {}), limited, held, ended, bool(cap_text(last)))}"


def wait_for_exit(repo: str, alive, sleep, out) -> int:
    """Print nothing while REPO's drain runs, then exit_line once: at a new run-end row, or when no drain holds the run lock for three checks in a row.
    A run that ends by restarting is followed into the new run (#1490)."""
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
    """`watch [REPO]` opens with what is building, the last three landings and the next Ready story, as status shows them (#1486). Then it prints one
    line per stage row added to the run log from now on, each stamped in the owner's zone, and ends with the run-end row or when no drain holds the repo's
    run lock for three checks in a row. A queue row is not printed. It reads the log and the claims only: no model and no GitHub call (#1276, #1486).
    `watch REPO --until-exit` prints only the one line of wait_for_exit, which is the form a session runs in the background (#1490)."""
    from lib import cmd_drain
    until_exit = "--until-exit" in argv
    argv = [a for a in argv if a != "--until-exit"]
    repo = cmd_drain.resolve_repo(argv[0]) if argv else None
    if (argv and not repo) or len(argv) > 1 or (until_exit and not repo):
        out("Usage: olivercode watch [REPO] | olivercode watch REPO --until-exit")
        return 1
    slug = cmd_drain.slug_of(repo) if repo else ""
    alive = alive or (lambda: bool(run_lock.active(slug, time.time())) if slug else runner_alive())
    if until_exit:
        return wait_for_exit(repo.name, alive, sleep, out)
    log, state = [], {}
    grow_log(log, state)
    stamp = time.time()
    claims = repo_claims(live_claims(stamp), slug)
    for line in activity(stamp, claims, log, alive(), None, next_ready(log, slug, claims), run_holders(claims, slug, stamp), slug):
        out(line)
    seen, idle, prev = len(log), 0, None
    while idle < 3:
        grow_log(log, state)
        for i, row in enumerate(log[seen:], seen):
            if row.get("stage") not in (None, "queue") and (not repo or row.get("repo") == repo.name):
                out(watch_line(row, log[:i + 1]))
                # a run-end right after a restarting row is the old run handing over to the new one, so the watch keeps reading (#1494)
                ends = row["stage"] == "run-end" and prev != "restarting"
                prev = row["stage"]
                if ends:
                    return 0
        seen = len(log)
        # a restart's gap counts as alive too, so the watch keeps following the new run (#1535)
        idle = 0 if _drain_holds(run_rows(log, repo.name) if repo else [], alive) else idle + 1
        sleep(2)
    out("No drain is running" + (f" for {repo.name}" if repo else "") + ".")
    return 0


def idle_text(open_now: int | None) -> str:
    """The idle runner's line. The open count is left out when GitHub could not be read, so no figure is guessed (#1334)."""
    count = "" if open_now is None else f" and {open_now} stories are open"
    return f"Runner idle: no story is building{count}. Start it with `olivercode drain REPO`."


def own_rows(log: list[dict], n: str, slug: str) -> list[dict]:
    """The log rows of story N in SLUG's repo, its reader's rounds included, since two repos reuse a number (#1664). A row's repo is its slug. A row with
    none belongs to the slug a queue or run-end row links to its folder, else to the repo of the folder's name."""
    # shortcut: a row that names no slug and no folder counts for every repo, as in logged_spend; upgrade if one repo's old round rows hide another's stall.
    linked = {r.get("repo"): r["slug"] for r in log if r.get("stage") in ("queue", "run-end") and r.get("slug")}

    def own(row: dict) -> bool:
        folder = row.get("repo")
        named = row.get("slug") or linked.get(folder)
        if named:
            return named == slug
        return not folder or folder == slug.rsplit("/", 1)[-1]

    return [r for r in log if r.get("story") in (f"story-{n}", f"story-{n}-review") and own(r)]


def run_holders(claims: dict, slug: str, now: float) -> dict:
    """The live run's record, or {}, for SLUG's repo and for each repo a claim in CLAIMS names, by slug (#1664)."""
    return {repo: run_lock.active(repo, now) for repo in {slug, *(key.rpartition("#")[0] for key in claims)} if repo}


def building_block(now: float, claims: dict, log: list[dict], alive: bool, open_now: int | None, holders: dict | None = None,
                   slug: str = "") -> tuple[list[str], list[str]]:
    """The Building lines and their warnings. One line for each story building (its stage, its time in that stage and its time in all), or the idle or running
    line. A warning names a stalled builder, a claim with no runner and a last run that did not stop cleanly (#987). A claim marked for release (#1603), or
    whose newest stage row is landed or closed, raises no stall warning (#1664). `holders` holds each repo's live run by slug (#1076), and `slug` is the repo
    status runs for. It reads only what it is given (#1334)."""
    lines, warnings, holders = [], [], holders or {}
    for key, mine in sorted(claims.items()):
        repo, _, n = key.rpartition("#")
        rows = own_rows(log, n, repo)
        progress = max([float(mine.get("at", 0))] + [_epoch(r.get("at")) for r in rows if r["story"] == f"story-{n}"])  # a reader's round is spend only
        if not alive:
            clears = datetime.fromtimestamp(float(mine.get("at", 0)) + log_action.CLAIM_HOURS * 3600, timezone.utc)
            lines.append(f"#{n} is claimed but nothing is building. The claim clears by itself at {local_config.local_time(clears)}.")
        elif (now - progress) / 60 <= STALL_MINUTES:
            lines.append(building_line(n, repo, float(mine.get("at", 0)), rows, now))
        elif not mine.get("release") and [r["stage"] for r in rows if r.get("stage")][-1:] not in (["landed"], ["closed"]):
            warnings.append(stall_line(n, mine, int((now - progress) // 60), holders.get(repo)))
    if not lines:
        lines.append("The runner is running and no story is building." if alive else idle_text(open_now))
    if log and log[-1].get("kind") != "overhead" and log[-1].get("stop", "") not in CLEAN_STOPS:  # no dispatch resumes an overhead call (#1660)
        story = str(log[-1].get("story", ""))
        resume = "" if holders.get(slug) else f" Resume it with `olivercode dispatch {story.rsplit('-', 1)[-1]}`."
        warnings.append(f"Warning: the last run on {story} stopped with {log[-1].get('stop')}.{resume}")
    return lines, warnings


def activity(now: float, claims: dict, log: list[dict], alive: bool, open_now: int | None, ready: str | None, holders: dict | None = None,
             slug: str = "") -> list[str]:
    """The building lines, then the last three landings from the run log's landed rows, the last run of SLUG's repo and the next Ready line, then the
    warnings (#987). It reads only what it is given."""
    lines, warnings = building_block(now, claims, log, alive, open_now, holders, slug)
    done = landings(log)[:3]
    lines += [landing_line(row, "Last landed" if i == 0 else "Landed before that") for i, row in enumerate(done)] or ["Last landed: none recorded yet."]
    lines += last_run(log, slug)
    return lines + [next_line(ready, slug)] + warnings


def tokens_per_story(rows: list[dict], log: list[dict]) -> str:
    """The tokens the runner spent per story closed in ROWS, from the four token counts of each of those stories' rounds in the run log (#982, #1608)."""
    spent = {}
    for entry in log:
        spent[str(entry.get("story"))] = spent.get(str(entry.get("story")), 0) + _tokens([entry])
    counted = [spent[f"story-{r.get('number')}"] for r in landed(rows) if spent.get(f"story-{r.get('number')}")]
    if not counted:
        return f"Tokens per closed story: not recorded for the last {DAYS} days."
    return (f"Tokens per closed story: {sum(counted) // len(counted):,} across the {len(counted)} stories that recorded tokens, "
            f"out of {len(landed(rows))} closed in the last {DAYS} days.")


def _size_rank(size: str) -> int:
    return SIZES.index(size) if size in SIZES else len(SIZES)


def size_lines(log: list[dict], now: float, days: int = DAYS) -> list[str]:
    """One line per story size that reached staging (a landed row) in the last `days`: the median minutes from claim, rounds and cost, and the share that
    passed validation first time, beside the size's benchmark, or the count and 'too few' under MIN_SIZED. Rows with no size are left out (#1301)."""
    by_size: dict[str, list[dict]] = {}
    for story in dict.fromkeys(str(r.get("story")) for r in log if r.get("stage") == "landed"):
        rows = _story_rows(log, story, upto="landed")
        claimed = rows[0] if rows and rows[0].get("stage") == "claimed" else None
        if not claimed or not claimed.get("size") or _epoch(rows[-1].get("at")) < now - days * 86400:
            continue
        by_size.setdefault(claimed["size"], []).append({
            "minutes": (_epoch(rows[-1].get("at")) - _epoch(claimed.get("at"))) / 60, "rounds": sum(1 for r in rows if "round" in r and "stage" not in r),
            "cost": _cost(rows), "priced": bool(priced(rows)), "tokens": _tokens(rows), "first": sum(1 for r in rows if r.get("stage") == "validating") <= 1})
    lines = []
    for size in sorted(by_size, key=_size_rank):
        found = by_size[size]
        if len(found) < MIN_SIZED:
            lines.append(f"{size} stories: {len(found)} reached staging in the last {days} days, too few to compare.")
            continue
        bench = BENCHMARKS.get(size)
        costs = [f["cost"] for f in found if f["priced"]]
        against = f" Benchmark: {bench[0]} minutes and ${bench[1]:.2f} ({YARDSTICK_NOTE})." if bench else " No benchmark is set for this size."
        ceiling = f" Ceiling: ${agent_loop.COST_CEILING[size]:.2f} ({YARDSTICK_NOTE})." if size in agent_loop.COST_CEILING else ""
        lines.append(f"{size} stories: {len(found)} reached staging in the last {days} days. Median {statistics.median([f['minutes'] for f in found]):.1f} minutes, "
                     f"{statistics.median([f['rounds'] for f in found]):g} rounds, "
                     f"{spend_words(statistics.median([f['tokens'] for f in found]), statistics.median(costs) if costs else 0) or 'no tokens or cost recorded'}, "
                     f"{round(100 * sum(f['first'] for f in found) / len(found))}% passed validation first time.{against}{ceiling}")
    return lines


def landed_today(stories: list[dict], now: float) -> list[dict]:
    """The STORIES from landings that landed on today's date in the owner's zone, newest first (#1334, #1486)."""
    today = local_config.local_time(now, "%Y-%m-%d")
    return [f for f in stories if local_config.local_time(f["at"], "%Y-%m-%d") == today]


def live_lines(now: datetime, open_now: int | None, slug: str, log: list[dict] | None, unread: str) -> list[str]:
    """The Building and Landed today sections for this machine, read from the claims, the run log, the process table and the run lock (#1334).
    A next line and a last-run line come for SLUG's repo and for each other repo whose drain runs, each naming its repo (#1579).
    A run log that cannot be read (LOG is None, and UNREAD says why) is named as unknown, and nothing is guessed from it."""
    if log is None:
        return [f"Building and landed today: unknown, because the run log could not be read ({unread})."]
    stamp = now.timestamp()
    claims = live_claims(stamp)
    building, warnings = building_block(stamp, claims, log, runner_alive(), open_now, run_holders(claims, slug, stamp), slug)
    repos = status_repos(slug, stamp)
    nexts = [next_line(next_ready(log, repo, claims), repo) for repo in repos]
    done = landings(log)
    found = landed_today(done, stamp)
    landed_lines = [landing_line(row, "Landed") for row in found] or ["Nothing has landed today."]
    if not found:
        landed_lines.append(landing_line(done[0], "Last landed") if done else "Last landed: none recorded yet.")
    runs = []
    for repo in repos:
        runs += last_run(log, repo) or ([f"Last run of {repo}: none recorded yet."] if repo else [])
    lines = ["Building:"] + building + nexts + warnings
    return lines + ["", "Landed today:"] + landed_lines + runs


def pace_lines(now: datetime, open_now: int | None, rows: list[dict] | None, slug: str, log: list[dict] | None, unread: str) -> list[str]:
    """The Pace section: the open count, the landing rate and the estimated finish from GitHub, then the tokens and the size medians from the run log (LOG).
    A figure that cannot be read is named as unknown with why (UNREAD for the run log), and no figure is guessed (#1334)."""
    if open_now is None or rows is None:
        lines = [f"Open count, landing rate and finish date: unknown, because the issues of {slug} were not read from GitHub."]
    else:
        lines = [f"{slug}: " + summary(open_now, rows, now),
                 "The landing rate counts the stories closed as completed in the last 7 days, per day. The finish date divides the open count by the daily fall, so it is an estimate."]
    if log is None:
        return ["Pace:"] + lines + [f"Tokens and sizes: unknown, because the run log could not be read ({unread})."]
    tokens_line = "Tokens per closed story: unknown, because the closed issues were not read from GitHub." if rows is None else tokens_per_story(rows, log)
    return ["Pace:"] + lines + [tokens_line] + size_lines(log, now.timestamp())


def run(slug: str | None, count=issue_count.count_issues, fetch=recent, now: datetime | None = None, out=print, waiting=lambda: waiting_lines()) -> int:
    """The status page: what needs the owner first, then what is building and what landed today, then the pace. A figure that cannot be read from GitHub
    is printed as unknown, and the exit code is 1 (#1334)."""
    if not slug:
        out("Error: this repo has no GitHub origin.")
        return 1
    held = gh_budget.refusal("rest")
    if held:
        out(held)
        return 1
    now = now or datetime.now(timezone.utc)
    open_now = count(slug, "open")
    rows = fetch(slug, now - timedelta(days=DAYS))
    steps = waiting()  # a story a policy ask stopped waits on the owner, with the gate's name in its step (#1058)
    out("Needs you:")
    for line in steps or ["Nothing."]:
        out(line)
    out("")
    log, unread = None, ""  # the run log is read once for both sections below
    try:
        log = run_log()
    except (OSError, ValueError) as err:
        unread = str(err)
    for line in live_lines(now, open_now, slug, log, unread):
        out(line)
    out("")
    for line in pace_lines(now, open_now, rows, slug, log, unread):
        out(line)
    held = run_lock.active(slug, now.timestamp())
    if held:
        out("Run: " + run_lock.describe(held, now.timestamp()))
    return 0 if open_now is not None and rows is not None else 1


def tokens(text: str) -> int:
    """The token count of TEXT by the estimate of DIGEST_CHARS characters a token. It is a ceiling, so the count never falls short."""
    return -(-len(text) // DIGEST_CHARS)


def digest_path() -> Path:
    return failure_log.home() / "status-digest.md"


def run_log() -> list[dict]:
    """The run-log rows, oldest first, its backup before the live log. A line that is not a JSON object is skipped, and a missing log reads as empty.
    The daily check's row is left out, since it records no story or run (#1607)."""
    return _rows(agent_loop.run_log_lines())


def grow_log(log: list[dict], state: dict) -> None:
    """Bring LOG, the run-log rows so far, up to date. STATE remembers the live file's inode and the byte offset read, so a pass reads only the bytes
    added since the last one. A roll (a new inode) or a shorter file reads the whole log again. The stat comes before the read, so a row written during
    a roll is read twice rather than missed (#1907)."""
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


def _objects(lines: list[str]) -> list[dict]:
    return list(agent_loop.json_objects(lines))


def _rows(lines: list[str]) -> list[dict]:
    """The story and run rows among the run-log LINES."""
    return [row for row in _objects(lines) if "check" not in row]


def _daily_checks(lines: list[str]) -> list[dict]:
    """The daily check rows among the run-log LINES, one for each daily run (#1607, #1732)."""
    return [row for row in _objects(lines) if row.get("check") == "daily"]


def _text(value, limit: int | None = 160) -> str:
    """VALUE on one line, cut to LIMIT characters with an ellipsis. A LIMIT of None is no cut (#1839)."""
    flat = " ".join(str(value or "").split())
    return flat if limit is None or len(flat) <= limit else flat[: limit - 3] + "..."


def _run_line(row: dict) -> str:
    story = _text(row.get("story"), 20)
    if "review" in row:
        finding = "" if row["review"] == "pass" else f" Findings: {_text(row.get('findings'))}"
        return f"- {story} review {_text(row['review'], 20)}.{finding}"
    cost = row.get("cost_usd")
    spent = "cost unknown" if cost is None else f"cost ${float(cost):.2f} ({PRICE_NOTE})"
    return (f"- {story} round {_text(row.get('round'), 5)} on {_text(row.get('model'), 40)}: {row.get('input', 0)} input, {row.get('output', 0)} output, "
            f"{row.get('cache_read', 0)} cache read and {row.get('cache_write', 0)} cache write tokens, {spent}")


def landed(rows: list[dict]) -> list[dict]:
    """The issues closed as completed in ROWS, newest close first. An issue closed as not planned did not land (#1246)."""
    return sorted((r for r in rows if r.get("closed_at") and r.get("state_reason") == "completed"), key=lambda r: r["closed_at"], reverse=True)


def _story_line(row: dict, closed: bool = False) -> str:
    tag = f" ({str(row.get('closed_at'))[:10]})" if closed else ""
    return f"- {open_issues.priority(row) + ' ' if not closed and open_issues.priority(row) else ''}#{row.get('number')} {_text(row.get('title'), 90)}{tag}"


def open_lines(opened: list[dict]) -> list[str]:
    """The open stories in priority order, at most OPEN_SHOWN."""
    return [_story_line(r) for r in sorted(opened, key=open_issues.rank)[:OPEN_SHOWN]]


def waiting_lines() -> list[str]:
    """The owner-queue steps that are open, one line each."""
    try:
        cmd_owner.retire_removed()  # a repeat gate block's old lines close once, here, and are never listed again (#1569)
        found = cmd_owner.open_items()
    except (OSError, ValueError, KeyError):
        return []
    return [f"- #{i['id']} {_text(i.get('step'), 120)}" for i in found[:DIGEST_ITEMS]] + ([f"- and {len(found) - DIGEST_ITEMS} more"] if len(found) > DIGEST_ITEMS else [])


def session_lines(slug: str, open_now: int, log: list[dict], path: Path) -> list[str]:
    """The three lines a new session prints: the open count, the last story landed and the digest to read. The landing is the run log's latest landed row (#1291)."""
    last = landings(log)
    done = (f"Last story landed: #{last[0]['story'].rsplit('-', 1)[-1]} in {last[0]['repo']} at {local_config.local_time(last[0]['at'], '%Y-%m-%d %H:%M %Z')}."
            if last else "No story landing is recorded in the run log yet.")
    return [f"{slug}: {open_now} open stories.", done, f"Read {path} before acting."]


def _render(head: list[str], runs: list[str], total: int) -> str:
    lines = head + [f"## Run log, {len(runs)} of {total}"] + runs
    return "\n".join(lines) + "\n"


def _section(title: str, lines: list[str], none: str) -> list[str]:
    return [f"## {title}"] + (lines or [none]) + [""]


def build_digest(board: str, runs: list[dict], now: datetime, opened: list[dict] | None = None,
                 rows: list[dict] | None = None, waiting: list[str] | None = None, rises: list[str] | None = None) -> str:
    """The digest text: the board line, the open stories in priority order, the last five landed, up to DIGEST_RISES of the confirmed RISES, what waits on the
    owner, then the latest run-log rows, oldest first. It drops the oldest run rows until it fits DIGEST_TOKENS."""
    head = ["# Status digest", f"Written {now:%Y-%m-%d %H:%M} UTC.", f"Board: {board}", ""]
    head += _section(f"Open, {len(opened or [])} in priority order", open_lines(opened or []), "None.")
    head += _section("Landed, the last five", [_story_line(r, True) for r in landed(rows or [])[:DIGEST_ITEMS]], f"None in the last {DAYS} days.")
    if rises:  # below "## Landed", so they never push open stories out of the status hook's answer
        head += _section("Confirmed rises", [f"- {line}" for line in rises[:DIGEST_RISES]] + ["Figures: `olivercode status usage`."], "")
    head += _section("Waits on the owner", waiting or [], "Nothing.")
    run = [_run_line(r) for r in [r for r in runs if "stage" not in r][-DIGEST_ITEMS:]]
    text = _render(head, run, len(runs))
    while tokens(text) > DIGEST_TOKENS and run:
        run = run[1:]
        text = _render(head, run, len(runs))
    return text[: DIGEST_TOKENS * DIGEST_CHARS]


def digest_rises(previous: tuple[str, ...] | list[str] = (), since: float = 0) -> list[str]:
    """The confirmed rises from the kept rows and the scheduled tasks, highest score first, then the PREVIOUS task rise lines of the digest for each task with no
    run started after SINCE, since their scores are not kept (#1907). Rows or task records that cannot be read add none, which `status usage` then says
    (#1691, #1696)."""
    series, tasks = [], []
    try:
        series += figure_series(kept_rows())
    except (OSError, ValueError):
        pass
    try:
        tasks = task_series(since=since) or []
    except (OSError, ValueError):
        pass
    named = {t["task"] for t in tasks}
    reused = [line for line in previous if line.startswith("scheduled task ") and line.split(", ", 1)[0][len("scheduled task "):] not in named]
    return [line for line, _ in confirmed(series + tasks)] + reused


def _last_rises(path: Path) -> tuple[float, list[str]]:
    """When the digest at PATH was last written (epoch seconds, 0 when none) and the lines of its confirmed rises, without their "- " (#1907)."""
    try:
        since = path.stat().st_mtime
        text = path.read_text(encoding="utf-8")
    except OSError:
        return 0, []
    return since, [line[2:] for line in text.partition("## Confirmed rises\n")[2].split("\n\n")[0].splitlines() if line.startswith("- ")]


def write_digest(slug: str | None, count=issue_count.count_issues, fetch=recent, now: datetime | None = None, out=print,
                 runs=run_log, target: Path | None = None, opened=open_issues.fetch, waiting=waiting_lines):
    """Write the status digest. Returns (path, text, session lines), or None after printing why through OUT. It reads gh REST and local logs and calls no model."""
    if not slug:
        out("Error: this repo has no GitHub origin.")
        return None
    held = gh_budget.refusal("rest")
    if held:
        out(held)
        return None
    now = now or datetime.now(timezone.utc)
    open_now = count(slug, "open")
    rows = fetch(slug, now - timedelta(days=DAYS))
    stories = opened(slug)
    if open_now is None or rows is None or stories is None:
        out(f"Error: the issues of {slug} were not read.")
        return None
    path = target or digest_path()
    log = runs()
    since, previous = _last_rises(path)
    text = build_digest(f"{slug}: " + summary(open_now, rows, now), log, now, stories, rows, waiting(), digest_rises(previous, since))
    try:
        path.write_text(text, encoding="utf-8")
    except OSError as err:
        out(f"Error: the digest could not be written to {path}: {err}")
        return None
    return path, text, session_lines(slug, open_now, log, path)


def digest(slug: str | None, out=print, **kw) -> int:
    """Write the status digest and print where it went and its token count."""
    done = write_digest(slug, out=out, **kw)
    if done is None:
        return 1
    path, text, _ = done
    out(f"Digest written to {path} ({tokens(text)} tokens, limit {DIGEST_TOKENS}).")
    return 0


def kept_lines() -> list[str]:
    """Every run-log line this computer keeps, oldest first: the backups a roll moved into backups/ (#1607), then the backup and the live log. Unlike run_log it
    creates nothing, and a file that is there and cannot be read raises OSError or ValueError, so no part of the history goes missing unsaid."""
    home = failure_log.home_path()
    try:
        names = os.listdir(home / "backups")
    except FileNotFoundError:
        names = []
    older = sorted((n for n in names if re.fullmatch(r"run-log\.jsonl\.\d+", n)), key=lambda n: int(n.rsplit(".", 1)[1]))
    lines = []
    for path in [home / "backups" / n for n in older] + [home / "run-log.jsonl.1", home / "run-log.jsonl"]:
        try:
            lines += path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            pass
    return lines


def kept_rows() -> list[dict]:
    """The story and run rows of kept_lines, oldest first (#1607)."""
    return _rows(kept_lines())


def _kept_failure_lines(path: Path) -> list[str]:
    """The failure log's kept lines, oldest first: the copies its cuts saved in backups/ (#1622), then the live log. A copy or the live log that is there and cannot
    be read raises OSError. With no copy and no live log, the live log's FileNotFoundError stands."""
    folder = path.parent / "backups"
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        names = []
    older = sorted((n for n in names if re.fullmatch(re.escape(path.name) + r"\.\d+", n)), key=lambda n: int(n.rsplit(".", 1)[1]))
    lines = []
    for name in older:
        lines += (folder / name).read_text(encoding="utf-8", errors="replace").splitlines()
    try:
        lines += path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        if not older:
            raise
    return lines


def gate_blocks() -> tuple[list[tuple[float, str, str]], float | None]:
    """(time, repo, gate) for each commit gate block in the failure log, and the time of its first line of any kind, None when it holds none. The lines are the
    kept ones, so a cut's copies in backups/ count with the live log, each once. It creates nothing, and a log that is missing or cannot be read raises OSError or ValueError."""
    path = Path(os.environ.get("OLIVERCODE_FAILURE_LOG") or failure_log.home_path() / "failures.log")
    lines = [line.split("\t") for line in _kept_failure_lines(path)]
    found = [(_epoch(r[0]), r[1], r[2]) for r in lines if len(r) == 4 and _epoch(r[0])]
    blocks = [b for b in found if not b[2].endswith("_guard") and b[2] not in NOT_COMMIT_GATES]
    return blocks, min((at for at, _, _ in found), default=None)


def repo_headings(rows: list[dict]) -> dict[str, str]:
    """For each folder name that a row gives with an origin `slug`, the origin's repo name, so a repo's main checkout folder and drain folder share it (#1623)."""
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


def usage_stories(tagged: list[tuple[str, dict]]) -> list[dict]:
    """One record for each landed row, from every kept row of its story since that story's landing before: so an attempt that stopped counts toward the sessions,
    the stage times and the first-time pass. `whole` is False when the kept rows start after the story was claimed. `size` is its latest claimed row's.
    `tokens` is None unless every session recorded its usage, and `cost` unless every session reported its cost (#1732). `costs` holds each session's cost,
    None where unknown, and `lines` the landed row's LINE_KEYS, or None when it holds none (#1761)."""
    waiting, found = {}, []
    for repo, row in tagged:
        key = (repo, str(row.get("story", "")).removesuffix("-review"))
        waiting.setdefault(key, []).append(row)
        if row.get("stage") != "landed":
            continue
        mine = waiting.pop(key)
        stages = [r.get("stage") for r in mine]
        # a resumed row continues a session its earlier row already counts
        sessions = [str(r.get("story")).endswith("-review") for r in mine if "round" in r and "stage" not in r and not r.get("resumed")]
        calls, used, gaps = _session_totals(mine)
        found.append({"repo": repo, "story": key[1], "at": _epoch(row.get("at")), "commit": row.get("commit"), "whole": "claimed" in stages,
                      "chat": any(intake.runner(r) != "drain" for r in mine), "build": sessions.count(False), "review": sessions.count(True),
                      "checked": "validating" in stages, "first": stages.count("claimed") == 1 and stages.count("validating") == 1 and "stopped" not in stages,
                      "stages": _stage_seconds(mine), "size": next((r.get("size") for r in reversed(mine) if r.get("stage") == "claimed"), None),
                      "tokens": sum(used.values()) if used and not gaps else None,
                      "cost": sum(float(r["cost_usd"]) for r in calls) if calls and len(priced(calls)) == len(calls) else None,
                      "costs": [r.get("cost_usd") for r in calls] or [None],
                      "lines": {key: int(row[key]) for key in LINE_KEYS} if all(key in row for key in LINE_KEYS) else None})
    return found


def rank_score(new: list[float], before: list[float]) -> float:
    """The Mann-Whitney U normal approximation of NEW against BEFORE, with the tie correction and no continuity correction: positive when NEW ranks higher, and
    0 when every value ties (#1691)."""
    ranks, below, ties = {}, 0, 0
    for value, count in sorted(Counter(new + before).items()):
        ranks[value] = below + (count + 1) / 2
        below += count
        ties += count ** 3 - count
    n, m, total = len(new), len(before), below
    variance = n * m / 12 * (total + 1 - ties / (total * (total - 1)))
    return (sum(ranks[v] for v in new) - n * (n + 1) / 2 - n * m / 2) / math.sqrt(variance) if variance > 0 else 0.0


def sides(points: list, newest: int = RISE_NEW) -> tuple[list, list]:
    """(the earlier figures, the newest) of POINTS, each (time, figure, story or session): the NEWEST ones and at most RISE_BEFORE before them (#1691)."""
    points = sorted(points)
    return points[-newest - RISE_BEFORE:-newest], points[-newest:]


def middle(points: list, floor: float | None) -> float:
    """The figure POINTS are compared by: their median, or with no FLOOR the percent of them that passed first time."""
    values = [p[1] for p in points]
    return 100 * sum(values) / len(values) if floor is None else statistics.median(values)


def inside_mark(now: float, then: float, floor: float | None) -> bool:
    """True when the figure NOW is inside the mark a rise passes against THEN: under RISE_RATIO times it, or with no FLOOR under RISE_POINTS points below it (#1695)."""
    return then - now < RISE_POINTS - 1e-9 if floor is None else now < RISE_RATIO * then or now <= then


def _rise(points: list, what: str, floor: float | None, words, newest: int, ran: str) -> tuple[float, str] | None:
    """(score, line) when the NEWEST of POINTS are confirmed worse than those before, else None. RAN says what the newest did at their times. With a FLOOR a
    higher figure is worse: its median must be RISE_RATIO times the earlier one and FLOOR above it, and WORDS says a median. With none the figures are first-time passes, 1 or 0,
    and their share must fall RISE_POINTS points."""
    before, new = sides(points, newest)
    newer, older = [p[1] for p in new], [p[1] for p in before]
    now, then = middle(new, floor), middle(before, floor)
    worse = not inside_mark(now, then, floor) and (floor is None or now - then >= floor)
    if floor is None:
        score = -rank_score(newer, older)
        said = (f"{what} fell: {words(now)} of the newest {newest} against {words(then)} of the {len(older)} before them, "
                f"{newer.count(0)} of the {newest} did not pass first time")
    else:
        score = rank_score(newer, older)
        said = (f"{what} rose: median {words(now)} for the newest {newest} against {words(then)} for the {len(older)} before them, "
                f"{sum(v > then for v in newer)} of the {newest} above the earlier median")
    if not worse or score < RISE_SCORE:
        return None
    first, last = (local_config.local_time(at, "%Y-%m-%d %H:%M %Z") for at in (new[0][0], new[-1][0]))
    return score, f"{said}. The {newest} {ran} from {first} to {last}."


def _minute_words(seconds: float) -> str:
    return f"{seconds / 60:.1f} minutes"


def figure_series(rows: list[dict]) -> list[dict]:
    """Every comparison the kept run-log ROWS hold, those of each repo and size first, then each repo's clean test runs. Each is {"repo", "size" ('' for test
    runs), "what", "floor" (None for first-time passes), "words" (a figure in words), "points": [(landing time, figure, story)], "newest" (how many of them are
    compared with those before) and "needed" (the fewest a comparison takes)} (#1691, #1695)."""
    from lib import intake  # local import: bug intake calls this module (#1695)
    rows = [r for r in rows if _epoch(r.get("at"))]
    tagged = tag_repos(rows)
    stories = [s for s in usage_stories(tagged) if s["whole"] and not s["chat"]]
    found = []

    def add(repo: str, size: str, what: str, floor: float | None, words, points: list) -> None:
        found.append({"repo": repo, "size": size, "what": what, "floor": floor, "words": words, "points": points, "newest": RISE_NEW, "needed": RISE_NEEDED})

    for repo, size in sorted({(s["repo"], s["size"]) for s in stories if s["size"]}, key=lambda k: (k[0], _size_rank(k[1]))):
        mine = [s for s in stories if s["repo"] == repo and s["size"] == size]
        for stage in STAGES:
            add(repo, size, f"{stage} minutes", RISE_STAGE_SECONDS, _minute_words,
                [(s["at"], s["stages"][stage], s["story"]) for s in mine if stage in s["stages"]])
        add(repo, size, "tokens per story", 0, token_words, [(s["at"], s["tokens"], s["story"]) for s in mine if s["tokens"] is not None])
        add(repo, size, "first-time passes", None, lambda v: f"{round(v)}%", [(s["at"], int(s["first"]), s["story"]) for s in mine if s["checked"]])
    slugs = {str(r["slug"]).rsplit("/", 1)[-1]: str(r["slug"]) for r in rows if r.get("slug")}
    for repo in sorted({s["repo"] for s in stories}):
        folders = sorted({str(r["repo"]) for heading, r in tagged if heading == repo and r.get("repo")})
        add(repo, "", "test run", RISE_TEST_SECONDS, lambda v: f"{v:g} seconds",
            [(_epoch(at), seconds, story) for folder in folders
             for seconds, at, story in intake.counted_validations(rows, folder, slugs.get(repo, ""), timed=True)])
    return found


def series_rise(series: dict) -> tuple[float, str] | None:
    """(score, line) when one comparison of figure_series or task_series is a confirmed rise, else None."""
    points, task = series["points"], series.get("task")
    if len(points) < series["needed"] or not (rise := _rise(points, series["what"], series["floor"], series["words"], series["newest"],
                                                            "ran" if task else "landed")):
        return None
    where = f"scheduled task {task}" if task else f"{series['repo']}, {series['size']} stories" if series["size"] else series["repo"]
    return rise[0], f"{where}, {rise[1]}"


def confirmed(series: list[dict]) -> list[tuple[str, dict]]:
    """(line, comparison) for each of SERIES that is a confirmed rise, highest score first."""
    found = [(rise, one) for one in series if (rise := series_rise(one))]
    return [(rise[1], one) for rise, one in sorted(found, key=lambda f: -f[0][0])]


def confirmed_rises(rows: list[dict]) -> tuple[list[str], list[str]]:
    """From the kept run-log ROWS: a line for each confirmed rise, highest score first, then a line for each repo and size, and each repo's test run, with too
    few figures to compare. Stories are compared within one repo and size, and clean test runs within one repo (#1691)."""
    series, short = figure_series(rows), {}
    for one in series:
        if (held := len(one["points"])) < one["needed"]:
            short.setdefault((one["repo"], one["size"]), []).append(f"{one['what']} ({held} held)")
    unknown = [f"{repo}, {size} stories: unknown for {', '.join(what)}. Each needs {RISE_NEEDED}." if size else
               f"{repo}: unknown for {what[0]}. It needs {RISE_NEEDED}." for (repo, size), what in short.items()]
    return [line for line, _ in confirmed(series)], unknown


def repo_series(rows: list[dict]) -> list[dict]:
    """What the repos are compared with each other by, from the kept run-log ROWS (#1732): each repo's time to land and cost per story for each size, over the
    stories the drain built and landed, and its clean test runs over all sizes, each with its newest BETWEEN_NEW points. They are shaped as figure_series
    gives them, and stay out of it, since bug intake and the digest read that and a comparison names two repos."""
    rows = [r for r in rows if _epoch(r.get("at"))]
    stories = [s for s in usage_stories(tag_repos(rows)) if s["whole"] and not s["chat"] and s["size"]]
    measures = (("time to land", BETWEEN_LAND_SECONDS, _minute_words, lambda s: sum(s["stages"].values()) if len(s["stages"]) == len(STAGES) else None),
                ("cost per story", BETWEEN_COST, lambda v: f"${v:.2f} ({PRICE_NOTE})", lambda s: s["cost"]))
    found = []
    for size in sorted({s["size"] for s in stories}, key=_size_rank):
        for what, floor, words, figure in measures:
            for repo in sorted({s["repo"] for s in stories if s["size"] == size}):
                points = [(s["at"], value, s["story"]) for s in stories if (s["repo"], s["size"]) == (repo, size) and (value := figure(s)) is not None]
                found.append({"repo": repo, "size": size, "what": what, "floor": floor, "words": words, "points": points})
    found += [{**s, "what": "validation time", "floor": BETWEEN_TEST_SECONDS} for s in figure_series(rows) if s["what"] == "test run"]
    return [{**one, "points": sorted(one["points"])[-BETWEEN_NEW:]} for one in found if one["points"]]


def between_lines(rows: list[dict]) -> list[str]:
    """What `status usage` says of the repos beside each other (#1732): a line for each repo far slower than the one with the lowest median, or None, then
    each repo's medians with their counts, then each repo with too few figures to compare and each with no other repo to compare it with."""
    held = repo_series(rows)
    if not held:
        return ["unknown, because no repo holds a figure."]

    def named(one: dict) -> str:
        return f"{one['what']} for {one['size']} stories" if one["size"] else one["what"]

    def counted(one: dict) -> str:
        return f"{len(one['points'])} {'stories' if one['size'] else 'test runs'}"

    far, short = [], []
    for name in dict.fromkeys(named(one) for one in held):
        group = [one for one in held if named(one) == name]
        short += [f"{one['repo']}, {name}: left out, since it holds {len(one['points'])} and needs {BETWEEN_NEEDED}."
                  for one in group if len(one["points"]) < BETWEEN_NEEDED]
        enough = [one for one in group if len(one["points"]) >= BETWEEN_NEEDED]
        if len(enough) == 1:
            short.append(f"{enough[0]['repo']}, {name}: there is no other repo to compare it with.")
        if len(enough) < 2:
            continue
        floor, words = enough[0]["floor"], enough[0]["words"]
        low = min(enough, key=lambda one: (middle(one["points"], floor), one["repo"]))
        then = middle(low["points"], floor)
        for one in enough:
            now = middle(one["points"], floor)
            # 1e-9: two dollar medians exactly a floor apart can subtract to a hair under it
            if (now < BETWEEN_RATIO * then - 1e-9 or now - then < floor - 1e-9
                    or rank_score([p[1] for p in one["points"]], [p[1] for p in low["points"]]) < RISE_SCORE):
                continue
            said = "costs far more than" if one["what"] == "cost per story" else "is far slower than"
            dates = [p[0] for p in one["points"] + low["points"]]
            far.append(f"{one['repo']} {said} {low['repo']} in {name}: median {words(now)} over {counted(one)} against {words(then)} over {counted(low)}, "
                       f"from {_day(min(dates))} to {_day(max(dates))}.")
    medians = [f"{one['repo']}, {named(one)}: median {one['words'](middle(one['points'], one['floor']))} over {counted(one)}."
               for one in sorted(held, key=lambda one: one["repo"])]
    return (far or ["None."]) + medians + short


def _run_usage(session: str, projects: Path | None, seen: set) -> tuple[int, list[str]]:
    """(tokens, models) of one session's transcript and its subagents' transcripts, each message id in SEEN counted once, or (0, []) when the session's own
    transcript records none: it is gone, cannot be read or holds no usage (#1696)."""
    path = usage_sessions.transcript(session, projects)
    if not path:
        return 0, []
    # shortcut: a subagent transcript that cannot be read adds nothing, so its run reads low; have usage_between say it failed if one is seen.
    found = [usage_sessions.usage_between(p, 0, math.inf, seen=seen) for p in [path, *sorted(path.with_suffix("").glob("subagents/**/*.jsonl"))]]
    totals = [sum(used[key] for key in usage_sessions.TOKENS) for used in found]
    return (sum(totals), sorted({used["model"] for used in found if used["model"]})) if totals[0] else (0, [])


def task_series(projects: Path | None = None, since: float = 0) -> list[dict] | None:
    """The comparison of each scheduled task's tokens per run, shaped as figure_series gives them, with "task" (its id) and "models" (each session's), over its
    newest finished runs that the desktop app records. A run with no recorded tokens is left out. None when this computer has no scheduled task records (#1696).
    A task with no run started after SINCE (epoch seconds) is left out, so its transcripts are not read (#1907)."""
    runs = schedules.task_runs()
    if not runs:
        return None
    found = []
    for task, held in sorted(runs.items()):
        if since and held[-1].at / 1000 <= since:
            continue
        seen, points, models = set(), [], {}
        for run in held[-RUN_NEW - RISE_BEFORE:]:  # oldest first, so a message a resumed session copied counts in the run that made it
            used, names = _run_usage(run.session, projects, seen)
            if used:
                points.append((run.at / 1000, used, run.session))  # the app records milliseconds
                models[run.session] = names
        found.append({"task": task, "repo": "", "size": "", "what": "tokens per run", "floor": 0, "words": token_words, "points": points, "models": models,
                      "newest": RUN_NEW, "needed": RUN_NEEDED})
    return found


def task_lines(tasks: list[dict] | None) -> list[str]:
    """What `status usage` says of the scheduled TASKS from task_series: each confirmed rise, then each task with too few runs to compare."""
    if tasks is None:
        return ["unknown, because this computer has no scheduled task records."]
    short = [f"scheduled task {t['task']}: unknown for {t['what']}, because {len(t['points'])} of its newest {RUN_NEW + RISE_BEFORE} finished runs have recorded "
             f"tokens and it needs {t['needed']}." for t in tasks if len(t["points"]) < t["needed"]]
    return ([line for line, _ in confirmed(tasks)] or ["None."]) + short


def stop_kind(reason: str) -> str:
    """The short reason a stopped row is counted under: its STOP_KINDS match, else the first clause of its first line."""
    for pattern, kind in STOP_KINDS:
        if found := re.search(pattern, reason):
            return found.expand(kind)
    first = re.sub(r"^Drain (?:blocked|stopped for the owner): ", "", (reason.strip().splitlines() or [""])[0])
    return _text(re.split(r"[.:,] ", first)[0], 80) or "no reason recorded"


def usage_stops(tagged: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
    """The first stopped row of each attempt, since one stop can log a second row that repeats it. A claim, a landing or the run's end starts a new attempt."""
    stopped, found = set(), []
    for repo, row in tagged:
        key = (repo, str(row.get("story")))
        if row.get("stage") in ("claimed", "landed"):
            stopped.discard(key)
        elif row.get("stage") == "run-end":
            stopped = {k for k in stopped if k[0] != repo}
        elif row.get("stage") == "stopped" and key not in stopped:
            stopped.add(key)
            found.append((repo, row))
    return found


NOT_ON_MAIN = "not yet on main"  # the release key of a commit this checkout holds and origin/main does not (#1624)


def _git(*args: str) -> list[str]:
    """The stdout lines of `git ARGS` in the OliverCode checkout. It only reads, and a git that fails raises OSError with its message (#1624)."""
    done = gitfiles.run(OC_ROOT, *args, timeout=60)
    if done.returncode:
        raise OSError(done.stderr.strip() or f"git {args[0]} failed")
    return done.stdout.splitlines()


def release_layout() -> dict:
    """The releases origin/main holds (#1624). A release is the commits after one archive/main tag that origin/main holds, up to the next such tag or to its head.
    `closings` is (closing commit, its time) of each release, oldest first; `where` maps each commit a release holds to its index in `closings`; `main` is every
    commit origin/main holds; `why` says why no release can be told, else ''. It fetches nothing, and reads only this checkout's git."""
    layout = {"head": "", "closings": [], "where": {}, "main": set(), "why": ""}
    if gitfiles.run(OC_ROOT, "rev-parse", "-q", "--verify", "origin/main^{commit}", timeout=60).returncode:
        return {**layout, "why": "unknown, because this checkout has no origin/main."}
    try:
        head = _git("rev-parse", "origin/main^{commit}")[0]
        main = set(_git("rev-list", head))
        held = []
        for name in _git("tag", "--list", "archive/main-*"):
            sha = _git("rev-parse", f"refs/tags/{name}^{{commit}}")[0]
            if sha in main:
                held.append((sha, set(_git("rev-list", sha))))
        held.sort(key=lambda pair: len(pair[1]))  # an ancestor reaches fewer commits than its descendant, so this is their order along main
        reach = {**dict(held), head: main}
        bounds = [sha for sha, _ in held] + [head]
        seen, where, closings = set(), {}, []
        for k, sha in enumerate(bounds):
            new = reach[sha] - seen
            seen |= new
            if k:  # the commits first reached at bounds[k] lie after bounds[k - 1] and up to bounds[k]: that is release k - 1
                where.update(dict.fromkeys(new, k - 1))
                closings.append((sha, float(_git("log", "-1", "--format=%ct", sha)[0])))
    except (OSError, IndexError, ValueError) as err:
        return {**layout, "why": f"unknown, because git could not read this checkout ({err})."}
    return {"head": head, "closings": closings, "where": where, "main": main, "why": ""}


def placed(commits: set[str], layout: dict) -> dict[str, str | None]:
    """The release each of COMMITS falls in, as its closing commit's full sha; NOT_ON_MAIN for a commit this checkout holds that origin/main does not; None when no
    release can be told: no origin/main, no commit or a commit this checkout lacks, or a commit that origin/main holds before its first archive/main tag (#1624)."""
    found = {}
    for commit in commits:
        full = ""
        if not layout["why"] and re.fullmatch(r"[0-9a-f]{4,40}", commit):
            done = gitfiles.run(OC_ROOT, "rev-parse", "-q", "--verify", f"{commit}^{{commit}}", timeout=60)
            full = done.stdout.strip() if done.returncode == 0 else ""
        if not full:
            found[commit] = None
        elif full in layout["where"]:
            found[commit] = layout["closings"][layout["where"][full]][0]
        elif full in layout["main"]:
            found[commit] = None
        else:
            found[commit] = NOT_ON_MAIN
    return found


def landing_commits(tagged: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
    """The tagged rows, where the rows of a story that landed take the commit of its landed row, so a story built across releases counts in the release of its
    landing (#1624). The rows of an attempt that never landed keep their own commit. Each changed row is copied, and the run log is not rewritten."""
    found, pending = [], {}
    for repo, row in tagged:
        key = (repo, str(row.get("story", "")).removesuffix("-review"))
        pending.setdefault(key, []).append(len(found))
        found.append((repo, row))
        if row.get("stage") == "landed":
            for i in pending.pop(key):
                found[i] = (found[i][0], {**found[i][1], "commit": row.get("commit")})
    return found


def check_figures(check: dict) -> str:
    """'38 tests, 2 health failures, 0 warnings' for one daily check row. A row with no suite field ran no suite (#1732), and a figure it did not record
    says unknown (#1624)."""
    tests, failures, warnings = check.get("tests"), check.get("health_failures"), check.get("health_warnings")
    suite = f"{'unknown' if tests is None else tests} tests" if "suite_exit" in check else "the suite was not run"
    return (f"{suite}, {'unknown' if not isinstance(failures, list) else len(failures)} health failures, "
            f"{'unknown' if not isinstance(warnings, list) else len(warnings)} warnings")


def latest_lines(lines: list[str]) -> list[str]:
    """The latest daily check, install and update among the run-log LINES, each with its date and result (#1732)."""
    found = []
    for kind, name in (("daily", "Daily check"), ("install", "Install"), ("update", "Update")):
        rows = [r for r in _objects(lines) if r.get("check") == kind and _epoch(r.get("at"))]
        if not rows:
            found.append(f"{name}: none recorded.")
            continue
        row = max(rows, key=lambda r: _epoch(r["at"]))
        if kind == "daily":
            suite = f"the suite {'failed' if row['suite_exit'] else 'passed'}, " if "suite_exit" in row else ""
            said = suite + check_figures(row)
        else:
            said = "passed" if row.get("code") == 0 else f"failed with exit {row.get('code', 'unknown')} at step {row.get('step') or 'unknown'}"
        found.append(f"{name} on {_day(_epoch(row['at']))}: {said}.")
    return found


def check_line(checks: list[dict]) -> str:
    """The daily checks of one release: how many ran, how many had a failing suite, and the latest check's test count, health failure count and warning count.
    A check that did not record a figure says unknown (#1624)."""
    if not checks:
        return "Daily checks: none recorded."
    latest = max(checks, key=lambda r: _epoch(r.get("at")))
    ran = [r for r in checks if "suite_exit" in r]
    suites = f"{sum(bool(r['suite_exit']) for r in ran)} with a failing suite" if ran else "none ran the suite"
    return f"Daily checks: {len(checks)} run, {suites}. Latest: {check_figures(latest)}."


def _counts(names: list[str]) -> str:
    return ", ".join(f"{name} {names.count(name)}" for name in sorted(set(names), key=lambda n: (-names.count(n), n)))


def token_kinds(total: dict) -> str:
    """The four token counts of TOTAL and the share of the input side that was read from the cache."""
    side = total["input"] + total["cache_read"] + total["cache_write"]
    share = f"{round(100 * total['cache_read'] / side)}%" if side else "unknown"
    return ", ".join(f"{key.replace('_', ' ')} {total[key]:,}" for key in usage_sessions.TOKENS) + f". Cache read share of input: {share}"


def chat_words(chat: dict) -> str:
    """A period's chat steps, the cost per step at API prices over the priced ones (partial when some have no price) and its summaries (#1817)."""
    steps, priced = chat["steps"], chat["priced"]
    if not priced:
        cost = f"unknown, {'no chat reply is recorded' if not steps else 'no reply names a model with a price'}"
    else:
        partial = f", partial: {steps - priced} of {steps} steps have no price" if priced < steps else ""
        cost = f"${chat['dollars'] / priced:.2f} ({PRICE_NOTE}{partial})"
    summaries = chat["summaries"]
    return f"{steps:,}, cost per step {cost}, and {summaries:,} summar{'y' if summaries == 1 else 'ies'}."


def _session_totals(rows: list[dict]) -> tuple[list[dict], dict | None, int]:
    """The session rows among ROWS, the sum of each token kind over those that recorded usage (None when none did) and how many did not. A row marked
    usage_unknown, or with no token that _tokens counts, records none: its zeros are a gap."""
    sessions = [r for r in rows if "round" in r and "stage" not in r]
    counted = [r for r in sessions if not r.get("usage_unknown") and _tokens([r])]
    total = {key: sum(int(r.get(key) or 0) for r in counted) for key in usage_sessions.TOKENS} if counted else None
    return sessions, total, len(sessions) - len(counted)


def _stage_medians(stories: list[dict]) -> str:
    """'building 4.0, validating 2.0, landing unknown': each stage's median minutes over the STORIES that record it."""
    medians = []
    for stage in STAGES:
        took = [s["stages"][stage] for s in stories if stage in s["stages"]]
        medians.append(f"{stage} {statistics.median(took) / 60:.1f}" if took else f"{stage} unknown")
    return ", ".join(medians)


def size_figures(stories: list[dict]) -> list[str]:
    """One line for each size among the drain STORIES one repo landed in a period: how many, the median minutes by stage, the median tokens per story and the
    share that passed first time (#1691)."""
    run = [s for s in stories if s["whole"] and not s["chat"] and s["size"]]
    lines = []
    for size in sorted({s["size"] for s in run}, key=_size_rank):
        mine = [s for s in run if s["size"] == size]
        used, checked = [s["tokens"] for s in mine if s["tokens"] is not None], [s for s in mine if s["checked"]]
        per = f"{token_words(statistics.median(used))}, over {len(used)}" if used else "unknown"
        first = f"{round(100 * sum(s['first'] for s in checked) / len(checked))}% of {len(checked)}" if checked else "unknown"
        lines.append(f"{size} stories: {len(mine)} landed. Median minutes: {_stage_medians(mine)}. Median tokens per story: {per}. Passed first time: {first}.")
    return lines


def line_figures(stories: list[dict]) -> list[str]:
    """Work minutes (the stage minutes) and reported cost per 100 changed lines, then the lines added and removed per story, over the STORIES whose landed row
    holds changed lines (#1761). A story claimed before the kept rows is left out too, since its minutes and cost are not whole."""
    sized = [s for s in stories if s["whole"] and s["lines"]]
    left = len(stories) - len(sized)
    out = f" Left out, with no changed lines recorded or claimed before the kept rows: {left}." if left else ""  # a count of none is not printed as 0
    total = {key: sum(s["lines"][key] for s in sized) for key in LINE_KEYS}
    changed = sum(total.values())
    if not changed:
        return [f"Per 100 changed lines: unknown, no changed line is counted.{out}", "Changed lines per story: unknown, no changed line is counted."]
    seconds = sum(sum(s["stages"].values()) for s in sized)
    cost = _figure([c for s in sized for c in s["costs"]], lambda dollars: _dollar_words(100 * dollars / changed))
    mean = {key: f"{value / len(sized):.1f}" for key, value in total.items()}
    return [f"Per 100 changed lines: {100 * seconds / 60 / changed:.1f} work minutes. Reported cost ({PRICE_NOTE}): {cost}. Stories counted: {len(sized)}.{out}",
            f"Changed lines per story, the average: test files {mean['test_added']} added and {mean['test_removed']} removed, "
            f"other files {mean['other_added']} added and {mean['other_removed']} removed."]


def repo_figures(rows: list[dict], stories: list[dict], stops: list[dict], since: str = "") -> list[str]:
    """The run-log figures of one repo from its ROWS, the STORIES it landed and its STOPS inside a period or a commit. `since` is the first date covered when
    the rows start part way through, so a count of none is not read as zero for the whole period. A figure with nothing to count is unknown."""
    after = f" since {since}" if since else ""
    if not stories:
        lines = [f"Stories landed: none recorded{after}. Sessions per story, first-time passes and stage minutes: unknown."]
    else:
        run = [s for s in stories if s["whole"] and not s["chat"]]
        built, checked = [s for s in run if s["build"]], [s for s in run if s["checked"]]
        per = (f"{sum(s['build'] for s in built) / len(built):.1f} build and {sum(s['review'] for s in built) / len(built):.1f} review, over {len(built)}"
               if built else "unknown")
        first = f"{round(100 * sum(s['first'] for s in checked) / len(checked))}% of {len(checked)}" if checked else "unknown"
        left = len(stories) - len(run)
        lines = [f"Stories landed: {len(stories)}{after}." + (f" {left} built in a chat or claimed before the kept rows, left out of the next two lines." if left else ""),
                 f"Sessions per story: {per}. Passed first time: {first}.", f"Median minutes: {_stage_medians(run)}."]
    sessions, total, gaps = _session_totals(rows)
    lines.append((f"Tokens: {token_kinds(total)}." if total else "Tokens: unknown, no session usage is recorded.")
                 + (f" Unknown for {gaps} of {len(sessions)} sessions." if gaps else ""))
    costs = priced(sessions)
    lines.append(f"Reported cost: ${sum(float(r['cost_usd']) for r in costs):.2f} ({PRICE_NOTE}), from {len(costs)} of {len(sessions)} sessions."
                 if costs else "Reported cost: unknown, no session reports one.")
    lines += line_figures(stories)
    lines.append(f"Stops by reason: {_counts([stop_kind(str(r.get('reason') or '')) for r in stops]) or 'none recorded' + after}.")
    return lines


def _day(at: float) -> str:
    return local_config.local_time(at, "%Y-%m-%d")


def _minute(at: float) -> str:
    return local_config.local_time(at, "%Y-%m-%d %H:%M %Z")


def coverage(start: float, end: float, first: float | None, what: str, stamp=_day) -> tuple[str, str]:
    """(why the period from START to END is unknown, or '', the first date covered when WHAT starts part way through it, or ''). STAMP words a time."""
    if first is None:
        return f"unknown, because no {what} is kept.", ""
    if end <= first:
        return f"unknown. The {what} starts on {stamp(first)}.", ""
    return "", stamp(first) if first > start else ""


def usage_report(days: int, now: float | None = None, out=print, projects: Path | None = None, hours: int | None = None) -> int:
    """Print the confirmed rises, the repos beside each other (#1732) and the scheduled tasks' rises (#1696), then the usage of the last DAYS days, or HOURS hours when given, beside the same length before, then of each OliverCode release,
    then of all Claude Code sessions (#1608, #1691), then the latest daily check, install and update. It reads local files
    only. Returns 1 when a log or a transcript could not be read, so its figures are unknown."""
    now = time.time() if now is None else now
    span = hours * 3600 if hours else days * 86400
    length = f"{hours} hours" if hours else f"{days} days"
    stamp = _minute if hours else _day
    periods = [("Current period", now - span, now + 1), ("Previous period", now - 2 * span, now - span)]
    code = 0
    try:
        lines = kept_lines()
        rows = [r for r in _rows(lines) if _epoch(r.get("at"))]
        checks = _daily_checks(lines)
        log_error = ""
    except (OSError, ValueError) as err:
        lines, rows, checks, log_error, code = [], [], [], f"unknown, because the run log could not be read ({err}).", 1
    first = min((_epoch(r["at"]) for r in rows), default=None)
    try:
        blocks, gate_first = gate_blocks()
        gate_error = ""
    except FileNotFoundError:
        blocks, gate_first, gate_error = [], None, "unknown, because no failure log is kept."
    except (OSError, ValueError) as err:
        blocks, gate_first, gate_error, code = [], None, f"unknown, because the failure log could not be read ({err}).", 1
    tagged = tag_repos(rows)
    stories, stops = usage_stories(tagged), usage_stops(tagged)
    folders = {**{repo: repo for repo, _ in tagged}, **repo_headings(rows)}

    def heading(folder: str) -> str:
        """The repo heading a gate block in FOLDER counts under, or '' when it belongs to no repo the run log names. A story's worktree is its repo's folder name
        and the story number, and a base worktree that name, `-base-` and the 8 characters mkdtemp adds."""
        worktree = re.fullmatch(r"(.+)-(?:\d+|base-[a-z0-9_]{8})", folder)
        return folders.get(folder) or (folders.get(worktree[1], "") if worktree else "")

    blocks = [(at, heading(folder), folder, gate) for at, folder, gate in blocks]

    def inside(at: float, start: float, end: float) -> bool:
        return start <= at < end

    both = (periods[1][1], periods[0][2])  # from the start of the previous period to the end of the current one

    out(f"Usage: the last {length} beside the {length} before.")
    out(f"Run log: {log_error or (f'kept from {_day(first)}.' if first else 'unknown, because no row is kept.')}")
    out("")
    out(f"Confirmed rises, the newest {RISE_NEW} landings against up to {RISE_BEFORE} before them, from all kept rows:")
    rises, short = ([], []) if log_error else confirmed_rises(rows)
    for line in [log_error] if log_error else (rises or ["None."]) + short:
        out(f"  {line}")
    out("")
    out(f"Between your repos, the newest {BETWEEN_NEW} figures of each from all kept rows. A repo is far slower, or costs far more, when its median is at least "
        f"{BETWEEN_RATIO} times the lowest repo's, past the measure's floor and confirmed by a rank test:")
    for line in [log_error] if log_error else between_lines(rows):
        out(f"  {line}")
    out("")
    out(f"Scheduled tasks, the newest {RUN_NEW} runs against up to {RISE_BEFORE} before them, from the records on this computer:")
    try:
        said = task_lines(task_series(projects))
    except (OSError, ValueError) as err:
        said, code = [f"unknown, because the scheduled task records could not be read ({err})."], 1
    for line in said:
        out(f"  {line}")
    window = [(repo, r) for repo, r in tagged if inside(_epoch(r["at"]), *both)]
    repos = sorted({repo for repo, _ in window} | {repo for at, repo, _, _ in blocks if repo and inside(at, *both)})
    others = [(at, folder, gate) for at, repo, folder, gate in blocks if not repo and inside(at, *both)]
    for name, start, end in periods:
        out("")
        out(f"{name}, {stamp(start)} to {stamp(min(end, now))}:")
        unknown, since = ("", "") if log_error else coverage(start, end, first, "run log", stamp)
        unknown = log_error or unknown
        if unknown:
            out(f"  Run-log figures: {unknown}")
        elif since:
            out(f"  The run log covers this period from {since} only.")
        no_gates, gates_since = ("", "") if gate_error else coverage(start, end, gate_first, "failure log", stamp)
        no_gates = gate_error or no_gates

        def gate_line(gates: list[str]) -> str:
            if no_gates:
                return f"    Commit gate blocks by gate: {no_gates}"
            none = f"none recorded since {gates_since}" if gates_since else "none recorded"
            return f"    Commit gate blocks by gate: {_counts(gates) or none}" + (f" (from {gates_since})." if gates and gates_since else ".")

        if not repos and not others:
            out(f"  Commit gate blocks by gate: {no_gates or 'none recorded.'}")
        for repo in repos:
            out(f"  {repo}:")
            if not unknown:
                mine = [r for who, r in tagged if who == repo and inside(_epoch(r["at"]), start, end)]
                if mine:
                    done = [s for s in stories if s["repo"] == repo and inside(s["at"], start, end)]
                    for line in repo_figures(mine, done, [r for who, r in stops if who == repo and inside(_epoch(r["at"]), start, end)], since) + size_figures(done):
                        out(f"    {line}")
                else:
                    out("    Run-log figures: unknown, no row is recorded for this repo in this period.")
            out(gate_line([gate for at, who, _, gate in blocks if who == repo and inside(at, start, end)]))
        if others:
            mine = [(folder, gate) for at, folder, gate in others if inside(at, start, end)]
            out(f"  Other folders, {'count unknown' if no_gates else len({folder for folder, _ in mine})}:")
            out(gate_line([gate for _, gate in mine]))

    out("")
    out("Releases, each OliverCode release from all kept rows (#1624):")
    if log_error:
        out(f"  {log_error}")
    else:
        layout = release_layout()
        placed_rows = landing_commits(tagged)
        landed_stories, landed_stops = usage_stories(placed_rows), usage_stops(placed_rows)
        placement = placed({str(r.get("commit") or "") for _, r in placed_rows} | {str(c.get("commit") or "") for c in checks}, layout)
        at_of = dict(layout["closings"])
        for key in dict.fromkeys([*(sha for sha, _ in layout["closings"]), NOT_ON_MAIN, None]):
            mine = [(repo, r) for repo, r in placed_rows if placement[str(r.get("commit") or "")] == key]
            mychecks = [c for c in checks if placement[str(c.get("commit") or "")] == key]
            if not mine and not mychecks:
                continue
            began = _day(min(_epoch(r["at"]) for _, r in mine) if mine else min(_epoch(c.get("at")) for c in mychecks))
            if key is None:
                out("  Release unknown:")
                out(f"    {layout['why'] or 'no commit, a commit this checkout lacks, or one before the first archive/main tag.'}")
            elif key == NOT_ON_MAIN:
                out(f"  {NOT_ON_MAIN.capitalize()}, rows from {began}:")
            else:
                open_end = " (origin/main head, still open)" if key == layout["head"] else ""
                out(f"  Release closing at {key[:8]} on {_day(at_of[key])}{open_end}, rows from {began}:")
            for repo in sorted({repo for repo, _ in mine}):
                out(f"    {repo}:")
                for line in repo_figures([r for who, r in mine if who == repo],
                                         [s for s in landed_stories if s["repo"] == repo and placement[str(s["commit"] or "")] == key],
                                         [r for who, r in landed_stops if who == repo and placement[str(r.get("commit") or "")] == key]):
                    out(f"      {line}")
                out("      Commit gate blocks by gate: unknown, because the failure log names no commit.")
            out(f"    {check_line(mychecks)}")
        if not placed_rows and not checks:
            out("  unknown, because no row in the kept log names a commit.")

    builders = {r["session"] for r in rows if intake.runner(r) == "drain" and "round" in r and "stage" not in r and r.get("session")}
    totals, chats, chat_first, failed = usage_sessions.usage_in([(start, end) for _, start, end in periods], projects, builders)
    out("")
    out("All Claude Code sessions on this computer, each message counted once, beside the runner's total:")
    for (name, start, end), total, chat in zip(periods, totals, chats):
        unknown, since = coverage(start, end, chat_first, "transcript history", stamp)
        if failed:
            unknown, code = f"unknown, because {failed} transcript files or folders could not be read.", 1
        note = f" (from {since} only)" if since else ""
        out(f"  {name}, all sessions{note}: " + (unknown or (f"{token_kinds(total)}." if any(total.values()) else "unknown, no usage is recorded.")))
        out(f"  {name}, chat steps{note}: " + (unknown or chat_words(chat)))
        unknown, since = (log_error, "") if log_error else coverage(start, end, first, "run log", stamp)
        _, used, gaps = _session_totals([r for r in rows if intake.runner(r) == "drain" and inside(_epoch(r["at"]), start, end)])
        note = f" (from {since} only)" if since else ""
        missing = f" Unknown for {gaps} sessions." if gaps else ""
        out(f"  {name}, runner{note}: " + (unknown or (f"{token_kinds(used)}.{missing}" if used else "unknown, no session usage is recorded.")))
    out("")
    out("This computer, the latest of each from all kept rows:")
    for line in [log_error] if log_error else latest_lines(lines):
        out(f"  {line}")
    return code


PARTS = {"chats": "Chats with subagents", "builders": "Builders", "readers": "Readers", "overhead": "Drain overhead", "keep-awake": "Keep-awake"}
KINDS = {"build": "builders", "read": "readers", "overhead": "overhead"}  # a run-log row's `kind` -> its part (#1660)
MEASURES = ("time", "tokens", "dollars")


def _blank(parts=tuple(PARTS)) -> dict:
    """PARTS with no record yet. A measure lists its recorded values, with None for each record that is missing."""
    return {part: {measure: [] for measure in MEASURES} for part in parts}


def together(parts: list[dict]) -> dict:
    """The sum of PARTS as one part: a part with no record makes the sum partial."""
    return {measure: [value for part in parts for value in (part[measure] or [None])] for measure in MEASURES}


def _folders(repos: list[dict], rows: list[dict]) -> dict[str, str]:
    """folder name -> slug, for each of REPOS' own folder, its origin's repo name and every folder a run-log row gives its slug."""
    found = {}
    for repo in repos:
        found.update(dict.fromkeys((repo["name"], repo["slug"].rsplit("/", 1)[-1]), repo["slug"]))
    slugs = {repo["slug"] for repo in repos}
    return {**found, **{str(r["repo"]): r["slug"] for r in rows if r.get("repo") and r.get("slug") in slugs}}


def window_split(windows: list[tuple[float, float]], repos: list[dict], rows: list[dict], record: dict | None = None, projects: Path | None = None) -> list[dict]:
    """The usage of each (start, end) window split by who spent it (#1661), for REPOS, each {slug, name}, from the kept run-log ROWS, the transcripts on this
    computer and a heads down run RECORD, with no model or network call. Each window gives {"repos": {slug: parts}, "total": parts, "chats": why chats are
    unknown, or ''}, with parts as _blank makes them. Chats are every session the run log does not name as a drain's. A drain row that names no repo, and
    keep-awake, count in the total only. The record states keep-awake's held seconds, and its `held_tokens` and `held_cost_usd` when it has them."""
    folders = _folders(repos, rows)

    def repo_of(cwd: str) -> str | None:
        for path in (Path(cwd), *Path(cwd).parents):
            name = path.name
            if path.parent.name == "_worktrees":  # a story's worktree is its repo's folder name and the story number, a base worktree `-base-` and 8 characters
                name = re.sub(r"-(\d+|base-[a-z0-9_]{8})$", "", name)
            if name in folders:
                return folders[name]
        return None

    # shortcut: a call is logged when it ends, so one still running counts as a chat; note each session at its start when a window is read during a run.
    calls = [r for r in rows if "round" in r and "stage" not in r and intake.runner(r) == "drain"]
    logged = {r["session"] for r in calls if r.get("session")}
    since = min((_epoch(r.get("at")) for r in calls if r.get("session") and _epoch(r.get("at"))), default=None)
    first = min((_epoch(r.get("at")) for r in rows if _epoch(r.get("at"))), default=None)
    seen, transcripts, chat_first, failed = usage_sessions.split_in(windows, logged, repo_of, projects)
    found = []
    for (start, end), read in zip(windows, seen):
        split = {repo["slug"]: _blank() for repo in repos}
        unnamed = _blank(tuple(KINDS.values()))
        mine = [r for r in calls if start <= _epoch(r.get("at")) < end]
        timed = set()
        for row in mine if first is not None and end > first else []:
            slug = row.get("slug")
            if slug and slug not in split:
                continue
            parts, session = split[slug] if slug else unnamed, row.get("session")
            if row.get("kind") not in KINDS:  # a row from before kinds were logged could be any of the three
                for part in KINDS.values():
                    for measure in MEASURES:
                        parts[part][measure].append(None)
                continue
            part = parts[KINDS[row["kind"]]]
            if session not in timed:  # a resumed call shares its session's transcript, which is timed once
                part["time"].append(read["seconds"].get(session))
            timed |= {session} - {None}
            part["tokens"].append(None if row.get("usage_unknown") else _tokens([row]) or None)
            part["dollars"].append(row.get("cost_usd"))
        if since is None or start < since:
            why = f"the run log records session ids only from {_minute(since)}" if since else "the run log records no session id"
        elif any(not r.get("session") and _tokens([r]) for r in mine):
            why = "a call in this window recorded tokens with no session id, so it cannot be told from a chat"
        else:
            why = ""
        if not why:
            for slug, chats in read["chats"].items():
                split[slug]["chats"] = chats
            for row in rows:  # a chat landing names its session, so a transcript that is gone is known to be missing
                slug = row.get("slug") or folders.get(str(row.get("repo")))
                if (intake.runner(row) != "drain" and row.get("session") and slug in split and start <= _epoch(row.get("at")) < end
                        and row["session"] not in transcripts):
                    for measure in MEASURES:
                        split[slug]["chats"][measure].append(None)
        gaps = [(parts, tuple(KINDS.values())) for parts in split.values()] if first is not None and start < first < end else []
        if not why and (failed or chat_first is None or start < chat_first):
            gaps += [(parts, ("chats",)) for parts in split.values()]
        for parts, names in gaps:  # the logs reach only part of this window, so what they hold is partial
            for part in names:
                for measure in MEASURES:
                    if parts[part][measure]:
                        parts[part][measure].append(None)
        total = {part: together([parts[part] for parts in split.values()] + ([unnamed[part]] if part in unnamed and unnamed[part]["tokens"] else []))
                 for part in PARTS}
        record_in = record if record and record.get("ended") and start <= record["start"] and record["ended"] <= end else None
        total["keep-awake"] = _blank()["keep-awake"]
        if record_in:
            wider = record_in["start"] - start > 60 or end - record_in["ended"] > 60  # another run's record could have been in the rest of the window
            for measure, key in zip(MEASURES, ("held_seconds", "held_tokens", "held_cost_usd")):
                total["keep-awake"][measure] = [record_in.get(key)] + ([None] if wider else [])
        found.append({"repos": split, "total": total, "chats": why})
    return found


def _figure(values: list, words) -> str:
    """The sum of the recorded VALUES in WORDS, marked partial when a record is missing, or 'unknown' when none is recorded."""
    known = [value for value in values if value is not None]
    return "unknown" if not known else words(sum(known)) + (" (partial)" if len(known) < len(values) else "")


def _dollar_words(dollars: float) -> str:
    return "under $0.01" if 0 < dollars < 0.005 else f"${dollars:.2f}"


def split_lines(parts: dict, why: str) -> list[str]:
    """One line for each of PARTS, then their sum, whose time leaves out keep-awake's. WHY says why chats are unknown, or is ''."""
    lines, whole = [], together(list(parts.values()))
    # held time is the run's own clock, which overlaps the sessions' working time, so it is not added to theirs
    whole["time"] = together([part for key, part in parts.items() if key != "keep-awake"])["time"]
    for name, part in [*((PARTS[key], parts[key]) for key in PARTS), ("All parts", whole)]:
        dollars = _figure(part["dollars"], _dollar_words)
        if name == PARTS["chats"] and dollars != "unknown":
            dollars += f" estimated at the rates of {usage_sessions.RATES_DATE}"
        clock = minutes if name != PARTS["keep-awake"] else lambda seconds: minutes(seconds) if seconds else "none held"
        because = f" Chats are unknown because {why}." if why and name == PARTS["chats"] else ""
        lines.append(f"- {name}: time {_figure(part['time'], clock)}, tokens {_figure(part['tokens'], token_words)}, dollars {dollars}.{because}")
    return lines


REPORT_NOTHING = "- Nothing."
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def report_path() -> Path:
    return gh_budget.home() / "headsdown" / "report.md"


@functools.cache
def secret_shapes() -> list[re.Pattern]:
    """The commit gate's secret patterns, read from the file it is built from, in Python's spelling."""
    text = (OC_ROOT / "core" / "hooks" / "secret-patterns.sh").read_text(encoding="utf-8")
    block = text.partition("SECRET_PATTERNS=(\n")[2].partition("\n)\n")[0]
    return [re.compile(found[1].replace("'\\''", "'").replace("[:space:]", r"\s")) for found in re.finditer(r"^  '(.*)'(?:\s+#.*)?$", block, re.M)]


def _safe(value, limit: int | None = 160) -> str:
    """VALUE as _text gives it, for text a person or a tool wrote: an email address is left out, and so is the whole of a value that looks like it holds a
    secret. Both are checked before the cut, so no part of one slips through (#1662)."""
    flat = " ".join(str(value or "").split())
    try:
        shapes = secret_shapes()
    except OSError:  # without the patterns a value cannot be checked, so it is withheld and the report still finishes (#1863)
        return "(left out, since the secret patterns could not be read)"
    if cmd_owner.holds_secret(flat) or any(shape.search(flat) for shape in shapes):
        return "(left out, since it looks like it holds a secret)"
    return _text(EMAIL.sub("(email left out)", flat), limit)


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
        lines = _kept_failure_lines(failure_log.home_path() / "maintenance.log")
    except FileNotFoundError:
        return []
    inside, found = False, []
    for line in lines:
        if head := re.match(r"OliverCode maintain (\S+) \(", line):
            inside = int(start) <= _epoch(head[1]) <= end
        elif inside and (fixed := re.match(r"  \[FIXED\] (.+)", line)):
            found.append(fixed[1])
    return list(dict.fromkeys(found))


def _number(row: dict) -> str:
    return str(row.get("story")).rsplit("-", 1)[-1]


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
    """The rewrites, epic closes and backlog changes the run record holds for REPO, each marked unverified unless the record says it was checked. A step
    that makes one records it in the repo's entry: `rewrites` [{story, what}], `epics_closed` [{story}] and `changes` [{story, field, old, new}], each with
    `checked` true once the run read the result back."""
    def mark(item: dict) -> str:
        return "" if item.get("checked") is True else " (unverified)"

    def value(item: dict, key: str) -> str:
        return "unknown" if item.get(key) is None else _safe(item[key], 60).rstrip(".") or "empty"  # a trailing period reads as the line's end (#1839)

    lines = [f"- Rewrote #{value(i, 'story')}: {_safe(i.get('what')) or 'what changed is unknown'}{mark(i)}." for i in repo.get("rewrites") or []]
    lines += [f"- Closed epic #{value(i, 'story')}{mark(i)}." for i in repo.get("epics_closed") or []]
    return lines + [f"- Changed {value(i, 'field')} on #{value(i, 'story')} from {value(i, 'old')} to {value(i, 'new')}{mark(i)}." for i in repo.get("changes") or []]


def _did_lines(record: dict, facts: dict) -> list[str]:
    lines = []
    for repo in record["repos"]:
        found = facts.get(repo["slug"])
        lines += ["", f"### {repo['slug']}"]
        if found is None:
            lines.append("- Landed stories: unknown, because the run log could not be read.")
        else:
            lines += [f"- Landed #{_number(r)}." if r["stage"] == "landed" else f"- Closed #{_number(r)}: {_text(r.get('reason')) or 'it had already landed'}." for r in found["done"]]
            if not found["done"]:
                lines.append("- The run log names no landed story.")
            if repo.get("landed", 0) > len(found["done"]):
                lines.append(f"- The run record counts {repo['landed']} landed and the run log names {len(found['done'])}, so the count is unverified.")
            lines += [f"- Stopped #{n}: {_sentence(_safe(why))}" for n, why in found["stopped"].items()]
            if found["ended"]:
                lines.append(f"- Its last drain said: {_sentence(_safe(found['ended']))}")
        lines += _record_lines(repo)
        if repo.get("why"):
            lines.append(f"- The run left this repo because {_sentence(_safe(repo['why']))}")
    if all(found is not None for found in facts.values()):
        lines += ["", f"In all: {sum(len(f['done']) for f in facts.values())} landed or closed and {sum(len(f['stopped']) for f in facts.values())} stopped."]
    return lines


def _need_lines(record: dict, facts: dict, boards: dict, queued: list[dict] | None) -> list[str]:
    """What waits on the owner: the queued questions, the owner-gated stories the run skipped and a release allowed at the start. Each says what waits on it
    and a recommendation, or that either is unknown."""
    lines = []
    if queued is None:
        lines.append("- Queued questions: unknown, because the owner queue could not be read.")
    for item in queued or []:
        key = re.search(r":([\w.-]+/[\w.-]+)#\d+$", str(item.get("key") or ""))
        story = f"story #{item['story']}" + (f" in {key[1]}" if key else "") if item.get("story") else ""
        waits = story or _safe(item.get("after"))
        advice = f"{_safe(item['recommend'])} (unverified)" if item.get("recommend") else "unknown"
        tab = f" It is prepared at {_safe(item['tab'])}." if item.get("tab") else ""
        known = f" Waits on it: {_sentence(waits or 'unknown')} Recommendation: {_sentence(advice)}" if waits or item.get("recommend") else ""
        lines.append(f"- Question {item['id']}: {_sentence(_safe(item.get('step'), None))}{tab}{known}")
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
                title = f" {_safe(by_number[n].get('title'), 60)}"
                waits = ", ".join(f"#{i['number']}" for i in issues if int(n) in i["blocked_by"]) or "no open story names it as a blocker"
            lines.append(f"- {slug}#{n}{title}: the run skipped it as owner-gated. Waits on it: {waits}. Recommendation: unknown.")
    if record.get("release"):
        lines.append(f"- A release was allowed at the start: {_sentence(_safe(record['release']))} The run releases nothing, so the release waits on you. "
                     "Whether it is ready is unverified. Recommendation: unknown.")
    if any(facts.get(r["slug"]) is None for r in record["repos"]):
        lines.append("- Skipped owner-gated stories: unknown, because the run log could not be read.")
    return lines or [REPORT_NOTHING]


def _open_lines(record: dict, facts: dict, boards: dict, queued: list[dict] | None) -> list[str]:
    lines, total, unread = [], 0, False
    for repo in record["repos"]:
        slug = repo["slug"]
        issues, why_unread = boards[slug]
        lines += ["", f"### {slug}"]
        if issues is None:
            unread = True
            lines.append(f"- Open stories: unknown, because they were not read from the board: {_sentence(_safe(why_unread))}")
            continue
        total += len(issues)
        found = facts.get(slug) or {"stopped": {}, "skipped": {}}
        waiting = {str(i.get("key") or "").rsplit(":", 1)[-1] for i in queued or []}
        for issue in sorted(issues, key=open_issues.rank):
            n = str(issue["number"])
            if f"{slug}#{n}" in waiting:
                why = "it waits on your answer"
            elif n in found["stopped"]:
                why = f"the run stopped it: {_safe(found['stopped'][n])}"
            elif issue["held"]:
                why = _safe(issue["held"])
            elif n in found["skipped"]:
                why = f"the run skipped it: {_safe(found['skipped'][n])}"
            else:
                why = "unknown, no record says why"
            lines.append(f"- #{n} {_safe(issue.get('title'), 60)}: {_sentence(why)}")
        if not issues:
            lines.append(REPORT_NOTHING)
    return lines + ["", f"In all: {total} open" + (" in the repos that were read, so the total is unknown." if unread else ".")]


def _speed_lines(record: dict, log: list[dict] | None, mine: dict, start: float, end: float) -> list[str]:
    partial = ", partial since a cost is unknown" if record.get("partial") else ""
    spent = "unknown" if record.get("partial") and not record.get("spent") else f"${record.get('spent', 0):.2f}{partial} ({PRICE_NOTE})"
    lines = [f"The run took {minutes(end - start)}."]
    if record.get("cap_reached"):
        lines.append(f"The run reached its spending cap of ${record['cap']:.2f}. Recorded spend: {spent}.")
    else:
        lines.append(f"Recorded spend: {spent}, with a cap of ${record['cap']:.2f}.")
    if log is None:
        return lines + ["The split and the earlier period: unknown, because the run log could not be read."]
    before = start - (end - start)
    unknown, since = coverage(before, start, min((_epoch(r.get("at")) for r in log if _epoch(r.get("at"))), default=None), "run log")
    periods = [("This run", int(start), end + 1, ""), (f"The same length of time before it, from {local_config.local_time(before, '%Y-%m-%d %H:%M %Z')}", before, int(start), unknown)]

    def figures(slugs: list[str], first: float, last: float, why: str) -> list[str]:
        if why:
            return [f"- Figures: {why}"]
        rows = [r for slug in slugs for r in mine[slug] if first <= _epoch(r.get("at")) < last]
        if not rows:
            return ["- Figures: unknown, no row is recorded in this period."]
        tagged = [(slug, r) for slug in slugs for r in mine[slug]]
        stories = [s for s in usage_stories(tagged) if first <= s["at"] < last]
        stops = [r for _, r in usage_stops(tagged) if first <= _epoch(r.get("at")) < last]
        return [f"- {line}" for line in repo_figures(rows, stories, stops, since if first == before else "")]

    splits = window_split([(first, last) for _, first, last, _ in periods], record["repos"], log, record)
    lines += [f"Each split's dollars are {PRICE_NOTE}: chats are estimated from their transcripts, and the other parts are the costs the CLI reported. "
              "Time adds up each session's own working time, so sessions side by side each count."]
    for heading, slugs in [*((r["slug"], [r["slug"]]) for r in record["repos"]), ("Total", list(mine))]:
        lines += ["", f"### {heading}"]
        for (name, first, last, why), split in zip(periods, splits):
            parts = split["total"] if heading == "Total" else split["repos"][heading]
            lines += [f"{name}:", *figures(slugs, first, last, why), *split_lines(parts, split["chats"])]
    return lines


def _goal_line(record: dict) -> str:
    """The run's stated goal with the verdict its reviewer gave when the run ended, or that no goal was stated. A run whose check is missing says unknown (#1658)."""
    if not record.get("goal"):
        return "No goal was stated."
    check = record.get("goal_check") or {}
    verdict = check.get("verdict") or "unknown"
    return f"Goal: {_sentence(_safe(record['goal']))} Verdict: {verdict}. {_sentence(_safe(check.get('evidence') or 'The goal was not checked.', None))}"


def build_report(record: dict, log: list[dict] | None, boards: dict, queued: list[dict] | None, changes: list[str] | None) -> str:
    """The report of an ended run, from its RECORD, the kept run-log rows, each repo's board_open answer by slug, the open owner-queue items and the
    maintenance log's changes. None for any of the last four reads as unknown. It is plain sentences and short lists with no table (#1662)."""
    start, end = record["start"], record["ended"]
    # only the drains' rows: a story built in a chat during the run is not the run's work
    mine = {repo["slug"]: [r for r in log or [] if intake.runner(r) == "drain"
                           and (r["slug"] == repo["slug"] if r.get("slug") else r.get("repo") == repo["name"])] for repo in record["repos"]}
    facts = {slug: None if log is None else _run_facts([r for r in rows if int(start) <= _epoch(r.get("at")) <= end]) for slug, rows in mine.items()}
    stamp = "%Y-%m-%d %H:%M %Z"
    lines = ["# Heads down run report", "",
             f"The run started {local_config.local_time(start, stamp)} and ended {local_config.local_time(end, stamp)}. {record.get('why', '')}".rstrip()]
    lines.append(_goal_line(record))
    lines += ["", "## What we did", *_did_lines(record, facts)]
    lines += ["", "## Where we need you", "", *_need_lines(record, facts, boards, queued)]
    lines += ["", "## What is still open", *_open_lines(record, facts, boards, queued)]
    lines += ["", "## Speed and cost", "", *_speed_lines(record, log, mine, start, end)]
    lines += ["", "## What changed on the computer", ""]
    stated = [f"- {_sentence(_safe(line))}" for line in record.get("computer") or []]
    if changes is None:
        stated.append("- Maintenance changes: unknown, because the maintenance log could not be read.")
    elif changes:
        stated += ["The maintenance log states these, and the run did not check them, so they are unverified:", *(f"- {_sentence(_safe(c))}" for c in changes)]
    lines += stated or ["- No record states a change."]
    lines.append("Only a change that a record states is listed. A change no record states is not here.")
    return "\n".join(lines) + "\n"


def write_report(record: dict, opened=board_open) -> Path:
    """Write the report of an ended run to report_path, mark it for the next new chat to show, and return the path (#1662)."""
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
    return path


def claim_report() -> str:
    """The newest run report that no chat has shown, marked as shown by this call, or ''."""
    try:
        text = report_path().read_text(encoding="utf-8")
        report_path().with_suffix(".unshown").unlink()  # fails when none is marked or another chat took it first
    except OSError:
        return ""
    return text


def command_status(argv: list[str]) -> int:
    if argv[:1] == ["usage"]:
        rest = argv[1:]
        if not rest:
            return usage_report(DAYS)
        if len(rest) == 2 and rest[0] in ("--days", "--hours") and re.fullmatch(r"[0-9]{1,5}", rest[1]):
            count, hourly = int(rest[1]), rest[0] == "--hours"
            if 0 < count <= MAX_DAYS * (24 if hourly else 1):
                return usage_report(DAYS, hours=count) if hourly else usage_report(count)
        print(USAGE)
        return 1
    root = Path.cwd()
    writes = argv[:1] == ["digest"]
    argv = argv[1:] if writes else argv
    if argv[:1] == ["--root"] and len(argv) == 2:
        root = Path(argv[1]).expanduser()
    elif argv:
        print(USAGE)
        return 1
    slug = repo_state.origin(root)
    return digest(slug) if writes else run(slug)
