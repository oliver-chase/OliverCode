"""A heads down run: it works several repos' backlogs for a set time or until they are empty, so no chat has to start a drain again (#1651).

`start` writes the run record and starts the run in its own process. The run starts each repo's drain, detached, with an end-time file (#1650), in the order
the repos are named, which is their priority order. It follows each drain through its process, the run lock and the run log, and starts it again after a
landing or after the run returned a story to Ready. A repo whose drain made neither is done. A drain that ended for the usage limit or a GitHub hold is
started again after a wait, a few times at most and within the run's time (#1666). A repo another run holds gets its drain once that run ends. The record
names what each repo waited for. Between drains a second reviewer, one model call a story, judges the stories the run's drains
stopped (#1655, settle_stopped.py). The run ends when every repo is done, or after the work in progress once its time or its spending cap is reached or
`stop` is called. It promotes and releases nothing. The record sits in `headsdown/run.json` in the OliverCode home. When the run ends it writes one report of every repo
to `headsdown/report.md` and prints its path (#1662).
`start` holds the computer awake with `caffeinate -i -s -w <run pid>`, which lets go when the run's process exits, ends or dies (#1653). The record notes
whether that hold was taken and the held seconds of an ended run; a run that died has no end, so its held time is unknown (`held_seconds` is None).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from lib import agent_loop, cmd_dispatch, cmd_drain, cmd_status, failure_log, gh_budget, intake, local_config, run_lock, settle_stopped
from lib.local_config import OC_ROOT

CAP = 100.0  # US dollars at API prices, unless the start names another figure
CHECK_SECONDS = 15  # between two looks at the drains and the spend, which is read at least every minute
WAIT_SECONDS = 1800  # before a drain that ended for the usage limit or a GitHub hold starts again (#1666)
MOST_WAITS = 4  # such waits for one repo in a run
LIMITED = re.compile(r"^The run stopped(?: for the usage limit|: .*GitHub.*(?:hold|limit))")  # a drain's run-end reason, as `drain` words it
UNREAD = re.compile(r"^The run stopped: .*not (?:be )?read")  # a hold too long for the drain to wait out can show only as a failed read
NO_END = "9999-01-01T00:00:00+00:00"  # the end-time file of a run with no number of hours, so the cap and `stop` have a file to write now to
ALL_DONE = "Every repo is done."
TIME_REACHED = "The time was reached."
CAP_REACHED = "The spending cap was reached."
STOPPED = "The run was told to stop."
HELD = "another run holds it"
NO_PROGRESS = "its drain landed nothing and nothing was returned to Ready"
ENDING = "the run is ending, so no drain starts"
WAITS_SPENT = f"its drain ended for the usage limit or a GitHub hold again after {MOST_WAITS} waits"
NO_TIME = "a wait for the usage limit or a GitHub hold would not end within the run's time"


def folder() -> Path:
    return gh_budget.home() / "headsdown"


def record_path() -> Path:
    return folder() / "run.json"


def end_path() -> Path:
    """The one end-time file every drain of the run reads."""
    return folder() / "end"


def stop_path() -> Path:
    return folder() / "stop"


def read() -> dict:
    """The newest run's record, or {} when none can be read."""
    try:
        return json.loads(record_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write(record: dict) -> None:
    failure_log.write_private(record_path(), json.dumps(record))


def active(now: float, alive=None) -> dict:
    """The record of the run in progress, or {}. A run whose process is gone or silent, as after a computer restart, is not in progress."""
    record = read()
    return {} if not record or record.get("ended") or run_lock.dead_reason(record, now, alive) else record


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


class Io:
    """Every outside effect of a run. Tests replace the methods."""

    spawn = staticmethod(subprocess.Popen)
    sleep = staticmethod(time.sleep)
    now = staticmethod(time.time)
    runner_alive = staticmethod(cmd_status.runner_alive)
    open_stories = staticmethod(cmd_status.board_open)

    def settle(self, record: dict, repo: dict, may_review) -> list[int]:
        """Judge the stories this run's drains stopped in the repo, and return the ones now back on Ready (#1655). A fault in it never ends the run."""
        try:
            return settle_stopped.settle(record, repo, cmd_drain.Io(Path(repo["path"]), repo["slug"], "headsdown"), may_review)
        except Exception as exc:  # noqa: BLE001 -- the other repos' work goes on, and the log says why
            print(f"The stopped stories of {repo['slug']} were not judged: {type(exc).__name__}: {exc}", file=sys.stderr)
            return []

    def keep_awake(self, pid: int) -> bool:
        """Hold the computer awake until process `pid` exits, so the hold lasts as long as the run and no model session is started for it. False when
        this is not a Mac, caffeinate is missing or it cannot start."""
        command = shutil.which("caffeinate") if sys.platform == "darwin" else None
        if not command:
            return False
        try:
            subprocess.Popen([command, "-i", "-s", "-w", str(pid)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError:
            return False
        return True


def start(repos: list[str], hours: float | None = None, cap: float = CAP, goal: str = "", release: str = "", io=None) -> int:
    """Write the run record and start the run in its own session, as a drain is, so it outlives the chat or terminal that started it. `release` is a release
    the owner allowed, which the record only notes. A start while a run is in progress is refused and names it."""
    io = io or Io()
    if not repos or (hours is not None and not hours > 0) or not cap > 0:
        print("Refused: a run needs at least one repo, and its hours and spending cap must be above zero.")
        return 1
    scope: dict[str, dict] = {}
    for name in repos:
        repo = cmd_drain.resolve_repo(name)
        if repo is None:
            print(f"Refused: {name} is not a repo with docs/backlog-config.json.")
            return 1
        if cmd_dispatch.is_engine(repo):
            print(cmd_dispatch.ENGINE_REFUSAL)
            return 1
        slug = cmd_drain.slug_of(repo)
        scope.setdefault(slug, {"name": repo.name, "path": str(repo), "slug": slug, "state": "waiting", "why": "", "waited": [], "starts": 0, "landed": 0, "stopped": 0})
    with failure_log.locked(record_path()):  # the check and the new record are one step, and the new process reads only after its number is written
        now = io.now()
        if running := active(now):
            print(f"Refused: a heads down run is already in progress: process {running.get('pid')}, started {local_config.local_time(running['start'], '%Y-%m-%d %H:%M %Z')}, "
                  f"on {', '.join(r['slug'] for r in running['repos'])}.")
            return 1
        until = now + hours * 3600 if hours else None
        stop_path().unlink(missing_ok=True)
        failure_log.write_private(end_path(), _stamp(until) if until else NO_END)
        record = {"beat": now, "start": now, "until": until, "ended": None, "why": "", "goal": goal, "release": release,
                  "cap": cap, "spent": 0.0, "partial": False, "cap_reached": False, "repos": list(scope.values())}
        log = failure_log.home() / "logs"
        log.mkdir(mode=0o700, exist_ok=True)
        agent_loop.roll(log / "headsdown.log")
        with open(log / "headsdown.log", "a", encoding="utf-8") as out:
            process = io.spawn([sys.executable, "-u", "-m", "lib.cmd_headsdown"], cwd=str(OC_ROOT / "scripts"), stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                               start_new_session=True)
        awake = io.keep_awake(process.pid)
        write({**record, "pid": process.pid, "awake": awake, "held_seconds": None})
    sleep = "Sleep is prevented while it runs." if awake else "Sleep is not prevented: caffeinate is missing or this is not a Mac."
    print(f"Heads down run started on {', '.join(scope)} in its own process, with a spending cap of ${cap:.2f} ({cmd_status.PRICE_NOTE}). Log: {out.name}. {sleep}")
    return 0


def stop(io=None) -> int:
    """Tell the run in progress to stop: no new story starts, and the run ends after the work in progress."""
    io = io or Io()
    if not active(io.now()):
        print("No heads down run is in progress.")
        return 1
    failure_log.write_private(stop_path(), "")  # before the end time, so the run never reads this stop as its time being reached
    failure_log.write_private(end_path(), _stamp(io.now()))
    print("The run was told to stop. No new story starts, and it ends after the work in progress.")
    return 0


def read_spend(record: dict, counted: set) -> None:
    """Add to the record's total each builder and reader row written since the start, for a repo in scope or naming none, that `counted` does not hold yet.
    The total is kept, so a row the run log later rolls away stays counted. A row with no cost marks the total partial."""
    scope = {"", *(repo["slug"] for repo in record["repos"])}
    for row in intake.run_rows():
        if "round" not in row or row.get("slug", "") not in scope or cmd_status._epoch(row.get("at")) < int(record["start"]):
            continue
        if (key := json.dumps(row, sort_keys=True)) in counted:
            continue
        counted.add(key)
        if row.get("cost_usd") is None:
            record["partial"] = True
        else:
            record["spent"] += float(row["cost_usd"])


def check_end(io, record: dict, counted: set) -> None:
    """Read the spend, then note why the run is ending once the cap, a stop or the time is met. The first of them stays the reason, and `cap_reached` records
    the cap whenever it is reached. At the cap each drain's end time is set to now."""
    read_spend(record, counted)
    if not record["cap_reached"] and record["spent"] >= record["cap"]:
        record["cap_reached"] = True
        failure_log.write_private(end_path(), _stamp(io.now()))
        print(f"{CAP_REACHED} ${record['spent']:.2f} of ${record['cap']:.2f} ({cmd_status.PRICE_NOTE}).")
    if not record["why"]:
        record["why"] = (CAP_REACHED if record["cap_reached"] else STOPPED if stop_path().exists()
                         else TIME_REACHED if record["until"] and io.now() >= record["until"] else "")


def may_review(io, record: dict, counted: set, pause: str) -> bool:
    """True when one more reviewer may start: the drain did not end for the usage limit or a GitHub hold, and the run is not ending. It reads the spend
    again and writes the record, so a run that is judging still reports itself alive."""
    record["beat"] = io.now()
    check_end(io, record, counted)
    write(record)
    return not pause and not record["why"]


def end_rows(repo: dict) -> list[dict]:
    return [row for row in intake.run_rows() if row.get("stage") == "run-end" and row.get("slug") == repo["slug"]]


def drain_running(io, repo: dict, process, before: list[dict]) -> bool:
    """True while the drain the run started works the repo: its process lives, or it restarted itself on new code (#1480) and the new drain has not ended."""
    if process.poll() is None:
        return True
    rows = [row for row in intake.run_rows() if row.get("repo") == repo["name"] and row.get("stage") and row.get("slug", repo["slug"]) == repo["slug"]]
    last = next((i for i in range(len(rows) - 1, -1, -1) if rows[i]["stage"] == "run-end" and rows[i] not in before), None)
    if last is None or not cmd_status._restarting(rows[:last + 1]):
        return False
    # shortcut: any drain process counts as the new one before it takes the lock, as in `watch`; match this repo's process if another drain ever holds a run open.
    return bool(run_lock.active(repo["slug"], io.now())) or io.runner_alive()


def start_drain(io, repo: dict):
    """Start the repo's drain as `olivercode drain` does, with the run's end-time file, and return its process."""
    started = []
    cmd_drain.detach([repo["path"]], Path(repo["path"]), lambda *args, **kwargs: started.append(io.spawn(*args, **kwargs)),
                     env={**os.environ, cmd_drain.END_ENV: str(end_path())})
    return started[0]


def done(repo: dict, why: str) -> None:
    repo["state"], repo["why"] = "done", why
    print(f"{repo['slug']} is done: {why}.")


def paused(ends: list[dict]) -> str:
    """Why the last of a drain's run-end rows says it stopped, when that was the usage limit or a GitHub hold, else ""."""
    why = (ends[-1].get("reason") or "") if ends else ""
    return why if LIMITED.search(why) or (UNREAD.search(why) and gh_budget.blocked_until()) else ""


def wait(repo: dict, state: str, why: str) -> None:
    """Leave the repo in `state` with no drain, and add what it waits for to the record."""
    repo["state"], repo["why"] = state, why
    repo["waited"].append(why)
    print(f"{repo['slug']} waits: {why.rstrip('.')}.")


def wait_out(io, record: dict, repo: dict, why: str) -> None:
    """Start the repo's drain again WAIT_SECONDS from now, at most MOST_WAITS times and only when the wait ends within the run's time."""
    resume = io.now() + WAIT_SECONDS
    if sum(waited != HELD for waited in repo["waited"]) >= MOST_WAITS:
        done(repo, WAITS_SPENT)
    elif record["until"] and resume >= record["until"]:
        done(repo, NO_TIME)
    else:
        repo["resume"] = resume
        wait(repo, "paused", why)


def run(io=None) -> int:
    """The run's own process: look at each repo until every one is done, then record the end."""
    io = io or Io()
    with failure_log.locked(record_path()):  # `start` holds this lock until the record names this process
        record = read()
    record["pid"] = os.getpid()
    drains: dict[str, tuple] = {}  # slug -> (the drain's process, the run-end rows there were before it started)
    counted: set[str] = set()
    while True:
        record["beat"] = io.now()
        check_end(io, record, counted)
        for repo in record["repos"]:
            slug = repo["slug"]
            if repo["state"] == "done":
                continue
            if slug in drains:
                process, before = drains[slug]
                if drain_running(io, repo, process, before):
                    continue
                del drains[slug]
                ends = [row for row in end_rows(repo) if row not in before]
                landed = sum(row.get("landed", 0) for row in ends)
                repo["landed"] += landed
                repo["stopped"] += sum(row.get("stopped", 0) for row in ends)
                pause = paused(ends)
                returned = io.settle(record, repo, lambda: may_review(io, record, counted, pause))
                if not pause and not landed and not returned and not run_lock.active(slug, io.now()):
                    done(repo, NO_PROGRESS)
                    continue
                check_end(io, record, counted)  # no restart starts on a spend or a time read before the drain ended
                if pause and not record["why"]:
                    wait_out(io, record, repo, pause)
                    continue
            held = run_lock.active(slug, io.now())
            if record["why"]:
                done(repo, HELD if held else ENDING)
            elif repo["state"] == "paused" and io.now() < repo["resume"]:
                continue
            elif held:
                if repo["state"] != "held":
                    wait(repo, "held", HELD)
            else:
                before = end_rows(repo)
                drains[slug] = start_drain(io, repo), before
                repo["state"], repo["why"], repo["starts"] = "running", "", repo["starts"] + 1
        write(record)
        if all(repo["state"] == "done" for repo in record["repos"]):
            break
        io.sleep(CHECK_SECONDS)
    check_end(io, record, counted)  # the rows the last drain wrote as it ended
    record["why"] = record["why"] or ALL_DONE
    record["ended"] = io.now()
    record["held_seconds"] = round(record["ended"] - record["start"]) if record.get("awake") else 0
    write(record)
    print(f"Heads down run ended. {record['why']}")
    try:
        print(f"Report written to {cmd_status.write_report(record, opened=io.open_stories)}")
    except Exception as exc:  # noqa: BLE001 -- the run has ended, so a report bug is said in its log
        print(f"The report was not written: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run())
