"""A heads down run: it works several repos' backlogs for a set time or until they are empty, started by `start` in its own process and followed through each drain's process, run lock and run log.
It ends when every repo is done, its time or spending cap is reached, a usage limit cannot be waited out or `stop` is called; the record is `headsdown/run.json` and the report `headsdown/report.md` in the OliverCode home."""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from lib import cli

if __name__ == "__main__":
    cli.use_newer_python(["-m", "lib.cmd_headsdown", *sys.argv[1:]], required=True)  # before the imports below, which fail on an old Python

from lib import (agent_loop, cmd_dispatch, cmd_drain, cmd_status, drain_io,
                 failure_log, figures, gh_budget, intake, local_config, maintain, owner_queue, run_lock, saved_state,
                 settle_groom, settle_stopped, spend_record)  # noqa: E402
from lib import cmd_repo  # noqa: E402
from lib.drain_story import STOP_LIMIT, STOPS_REACHED  # noqa: E402
from lib.local_config import OC_ROOT  # noqa: E402
from lib.open_issues import held_in_backlog  # noqa: E402
from lib.spend_record import CAP_REACHED, read, read_spend, record_path  # noqa: E402

# a settle question names its owner category in brackets
OWNER_ONLY = re.compile(r"\((%s)\)" % "|".join(
    map(re.escape, re.split(r", | or ", settle_stopped.OWNER_CATEGORIES))))
CHECK_SECONDS = 15  # between two looks at the drains and the spend, which is read at least every minute
HOLDS = 3  # times a repo with buildable stories left is held and drained again before it is called done (#2027)
EMPTY_PASSES = 2  # drains in a row that land nothing before a repo is done (#1952)
UNREAD_WAIT = 300  # seconds a repo whose board cannot be read, or whose card moves are unsent, waits before its next drain
REPEAT_STOPS = ("reader-held", "idle")  # the newest stops a rebuild repeats: the reader held the story or its rounds changed nothing, so a "leave" verdict keeps it left (#3544)
FAULT_STOPS = ("crashed", "environment")  # the newest stops of a machine fault, which a newer OliverCode commit may have fixed (#3716)
REOPEN_SECONDS = 600  # seconds between two looks at the finished repos while another repo's drain works on, so a story filed Ready there starts within ten minutes (#3747)
LIMIT, HOLD = "usage limit", "GitHub hold"  # the causes of a wait in the record
NO_END = "9999-01-01T00:00:00+00:00"  # the end-time file of a run with no number of hours, so the cap and `stop` have a file to write now to
ALL_DONE = "Every repo is done."
TIME_REACHED = "The time was reached."
STOPPED = "The run was told to stop."
HELD = "another run holds it"
NO_PROGRESS = "its last two drains in a row landed nothing"
ENDING = "the run is ending, so no drain starts"
LIMIT_LATE = "The usage limit resets after the run's end."
NO_TIME = "The usage limit named no usable reset, and the next try would not start within the run's time."
PLAN_GAP = 600  # seconds between two notifications of a changed plan
RELEASE_TRIES = 4  # a claim release: the first try and three retries when GitHub refuses it (#2158)
DIED = "The run ended: its process died."
STILL_HELD = "the drain started after a GitHub reset landed nothing, and GitHub was held or under its reserve again"
RESTART_FAILED = "The run could not restart on the code on disk"
LIB_DIR = os.path.dirname(os.path.abspath(__file__))  # the engine's modules, which a drain's landing may change (#3110)


def loaded_code() -> dict:
    """Each engine module this process has loaded, with its file's modification time and size now (None when the file is gone), so a change on disk
    shows as a difference."""
    files = {}
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if path and os.path.abspath(path).startswith(LIB_DIR + os.sep):
            try:
                st = os.stat(path)
                files[path] = (st.st_mtime_ns, st.st_size)
            except OSError:
                files[path] = None
    return files


def code_changed(seen: dict) -> bool:
    """True when an engine file the run loaded changed on disk since the last look. `seen` holds each file's stat at that look and takes the stat now,
    so a module the run imports later is first seen as it is then, and no restart is owed for its loading."""
    now = loaded_code()
    changed = any(seen.get(path, value) != value for path, value in now.items())
    seen.update(now)
    return changed


def end_path() -> Path:
    """The one end-time file every drain of the run reads."""
    return saved_state.path("headsdown/end")


def stop_path() -> Path:
    return saved_state.path("headsdown/stop")


def write(record: dict) -> None:
    saved_state.write(record_path(), record)


def take_written(record: dict) -> None:
    """Take in what others wrote to the record: the cap and its changes as `cap_change` last wrote them, and each repo a later `start` added, since the run rewrites its record at each look.
    shortcut: a change written between this read and the run's next write is lost, upgrade to a file only the run writes, as `stop` is."""
    written = read()
    record.update({key: written[key] for key in ("cap", "caps") if key in written})
    held = {repo["slug"] for repo in record["repos"]}
    record["repos"].extend(repo for repo in written.get("repos", []) if repo["slug"] not in held)
    for repo in record["repos"]:  # a `start` naming a done repo asks for another drain of it
        if repo["slug"] in written.get("reopen", []):
            reopen_repo(repo)
    record["stopped"] = sorted(written.get("stopped", []))  # the file is the stops' record, so a stop lifted by a `start` or a resume stays lifted


def reopen_repo(repo: dict) -> None:
    """Take a done repo back to waiting for a drain, with its count of empty drains and holds started again."""
    if repo["state"] == "done":
        repo.update(state="waiting", why="", empty=0, holds=0)
        print(f"{repo['slug']} is open again.")


def adopt_cap(record: dict) -> None:
    """`take_written` under the record lock, so a `start` or `cap_change` is whole or not yet written."""
    with failure_log.locked(record_path()):
        take_written(record)


def reap(now: float, io=None) -> dict:
    """The newest run's record. A run whose process is gone, with no drain of its repos live, has died: it is ended here as DIED, each claim its drains
    left is released (each retried when GitHub refuses it), and the report says what is left to the timeout."""
    io = io or Io()
    record = read()
    if not record or record.get("ended") or run_lock.pid_alive(record.get("pid", 0)) or any(run_lock.active(r["slug"], now) for r in record["repos"]):
        return record
    kept = []
    for repo in record["repos"]:
        for n in cmd_drain.local_claims(repo["slug"]):
            if not any(io.release_claim(repo, n) for _ in range(RELEASE_TRIES)):
                kept.append(f"#{n}")
    why = DIED + (f" {', '.join(kept)} keeps its claim until the timeout: GitHub refused the release {RELEASE_TRIES} times." if kept else "")
    record.update(ended=now, why=why, held_seconds=None)
    write(record)
    try:
        cmd_status.write_report(record, opened=io.open_stories)
    except Exception as exc:  # noqa: BLE001 -- the run is ended, so a report fault is said on stderr and never stops the read
        print(f"The report was not written: {type(exc).__name__}: {exc}", file=sys.stderr)
    return record


def active(now: float) -> dict:
    """The record of the run in progress, or {}. A run whose process is gone or silent, as after a computer restart, is not in progress. A run that died is ended first."""
    reap(now)
    return spend_record.active(now)


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def _to_ready(repo: dict, numbers: list[int]) -> None:
    """Set each story of the repo's board to Ready and send the writes, so the drain that reads the board next sees them."""
    board = cmd_drain.Io(Path(repo["path"]), repo["slug"], "headsdown")
    for n in numbers:
        board.set_card(n, {"status": "Ready"})
    board.send_cards()


class Io:
    """Every outside effect of a run. Tests replace the methods."""

    spawn = staticmethod(subprocess.Popen)
    sleep = staticmethod(time.sleep)
    now = staticmethod(time.time)
    runner_alive = staticmethod(cmd_status.runner_alive)
    alive = staticmethod(run_lock.pid_alive)
    open_stories = staticmethod(cmd_status.board_open)
    points = staticmethod(partial(gh_budget.points_reading, fresh=True))
    tune = staticmethod(agent_loop._tune)
    builders = staticmethod(agent_loop.builders)
    low_cause = staticmethod(agent_loop.low_cause)
    busiest = staticmethod(agent_loop.busiest)
    notify = staticmethod(drain_io.notify)

    def scope(self, repos: list[str]) -> dict | None:
        """The repos of a run by slug, or None after a refusal is printed."""
        scope: dict[str, dict] = {}
        for name in repos:
            repo = drain_io.resolve_repo(name)
            if repo is None or cmd_dispatch.is_engine(repo):
                print(f"Refused: {name} is not a repo with docs/backlog-config.json."
                      if repo is None else cmd_dispatch.ENGINE_REFUSAL)
                return None
            slug = cmd_drain.slug_of(repo)
            scope.setdefault(slug, {"name": repo.name, "path": str(repo), "slug": slug,
                                    "state": "waiting", "why": "", "waited": [], "starts": 0,
                                    "landed": 0, "stopped": 0})
        return scope

    def settle(self, record: dict, repo: dict, may_review) -> list[int]:
        """Judge the stories this run's drains stopped in the repo, and return the ones now back on Ready. A fault in it never ends the run."""
        try:
            return settle_stopped.settle(record, repo, cmd_drain.Io(Path(repo["path"]), repo["slug"], "headsdown"), may_review)
        except Exception as exc:  # noqa: BLE001 -- the other repos' work goes on, and the log says why
            print(f"The stopped stories of {repo['slug']} were not judged: {type(exc).__name__}: {exc}", file=sys.stderr)
            return []

    def groom(self, repo: dict) -> None:
        """File the repo's stages before the run's first drain. A fault in it never ends the run."""
        try:
            settle_groom.groom(repo, cmd_drain.Io(Path(repo["path"]), repo["slug"], "headsdown"))
        except Exception as exc:  # noqa: BLE001 -- the drains go on, and the log says why
            print(f"The backlog of {repo['slug']} was not groomed: {type(exc).__name__}: {exc}", file=sys.stderr)

    def hold(self, repo: dict, n: int, why: str) -> bool:
        """Comment on story n that the run holds it, with why. True once it is posted or queued."""
        text = (f"A heads down run holds this story: its question has no recommendation. {why}. "
                "The run leaves the story as it is.")
        return cmd_drain.Io(Path(repo["path"]), repo["slug"], "headsdown").comment(n, text)

    def relaunch(self, repo: dict, numbers: list[int]) -> None:
        """Put each story back on Ready, so the repo's next drain builds it, and send the cards before that drain reads the board."""
        _to_ready(repo, numbers)
        for n in numbers:
            print(f"{repo['slug']} puts #{n} back on Ready once, and its drain goes again.")

    def send_cards(self, repo: dict) -> bool:
        """Send the board writes queued so far, so the read a drain or the run makes next shows them. False while any of the repo's project stay queued."""
        board = cmd_drain.Io(Path(repo["path"]), repo["slug"], "headsdown")
        board.send_cards()
        project = drain_io.backlog_config(board.repo).get("projectId")
        return not drain_io.batch_project.with_queue(lambda q: (any(item["cfg"].get("projectId") == project for item in q), q))

    def promote(self, repo: dict) -> list[int]:
        """Move the repo's Backlog stories a drain can build to Ready, and name them. A story the run judged, or whose owner question is still open, stays in Backlog."""
        try:
            stories, why = self.open_stories(repo)
        except Exception as exc:  # noqa: BLE001 -- a board that raises never ends the run
            stories, why = None, f"{type(exc).__name__}: {exc}"
        if stories is None:
            print(f"{repo['slug']} keeps its Backlog: its stories were not read, since {why}.")
            return []
        numbers = [s["number"] for s in stories
                   if s.get("status") == "Backlog" and not intake.is_epic(s)
                   and not cmd_drain.owner_gated(s) and not held_in_backlog(s) and not s.get("blocked_by")]
        asked = [str(i.get("key")) for i in owner_queue.open_items()]  # an open owner line keyed to a story holds it until the owner answers it (#3527, #3671)
        reason = {n: "the run judged it" if str(n) in repo.get("judgements", {}) else "its owner question is open"  # a story the run judged stays where its reader left it
                  for n in numbers if str(n) in repo.get("judgements", {}) or owner_asked(repo, n, asked)}
        if fresh := [n for n in reason if n not in repo.setdefault("named", [])]:
            repo["named"].extend(fresh)
            for why in dict.fromkeys(reason[n] for n in fresh):
                print(f"{repo['slug']} keeps {', '.join(f'#{n}' for n in fresh if reason[n] == why)} in Backlog: {why}.")
        numbers = [n for n in numbers if n not in reason]
        if not numbers:
            return []
        _to_ready(repo, numbers)
        print(f"{repo['slug']} moves {', '.join(f'#{n}' for n in numbers)} from Backlog to Ready.")
        return numbers

    def clean(self) -> None:
        """Back up and clear the worktrees the run left. A fault in it never fails the run."""
        try:
            cmd_repo.command_clean(apply=True)
        except Exception as exc:  # noqa: BLE001 -- the run has ended; the log says why
            print(f"The worktrees were not cleared: {type(exc).__name__}: {exc}", file=sys.stderr)

    def goal(self, record: dict) -> dict:
        """Judge the run's stated goal as it ends. A fault in the check never fails the run, and the report says the goal is unknown."""
        try:
            return settle_stopped.goal_check(record, self.open_stories)
        except Exception as exc:  # noqa: BLE001 -- the run has ended, so the check's fault is said in its log
            print(f"The goal was not checked: {type(exc).__name__}: {exc}", file=sys.stderr)
            return {"verdict": "unknown", "evidence": f"The check failed: {type(exc).__name__}."}

    def restart(self) -> str:
        """Replace this process with a fresh run process, which runs the code on disk and resumes the record. The pid stays, so the hold and the run
        lock still name the run. Returns the fault when the exec fails; it returns nothing else."""
        sys.stdout.flush()
        try:
            os.execv(sys.executable, [sys.executable, "-u", "-m", "lib.cmd_headsdown"])
        except OSError as exc:
            return f"{type(exc).__name__}: {exc}"
        return ""

    def release_claim(self, repo: dict, n: int) -> bool:
        """Release a claim a dead drain left on the repo, through the drain's own release: the comment is posted and the local claim dropped."""
        return cmd_drain.Io(Path(repo["path"]), repo["slug"]).release(n)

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


def start(repos: list[str], hours: float | None = None, cap: float | None = None,
          goal: str = "", io=None, autonomous: bool = True, no_cap: bool = False) -> int:
    """Write the run record and start the run in its own session. A start while a run is in
    progress adds its repos to that run if new."""
    io = io or Io()
    if why := run_lock.stop_refusal():
        print(why)
        return 1
    if not repos or (hours is not None and not hours > 0) or (cap is not None and not cap > 0):
        print("Refused: a run needs at least one repo, and its hours and spending cap must be above zero.")
        return 1
    if cap is not None and no_cap:
        print("Refused: --cap and --no-cap cannot both be given.")
        return 1
    if (scope := io.scope(repos)) is None:
        return 1
    if why := run_lock.stop_refusal(*scope):
        print(why)
        return 1
    with failure_log.locked(record_path()):  # the check and the new record are one step, and the new process reads only after its number is written
        now = io.now()
        if running := active(now):
            if cap is not None:
                run_cap = f"a cap of {figures.cost_words(running['cap'])}" if running.get("cap") else "no spending cap"
                print(f"Refused: a heads down run is in progress with {run_cap}, and ${running.get('spent', 0.0):.2f} spent. "
                      f"To set a new cap, use `cap {cap:.2f}`.")
                return 1
            if running.get("answers_closed"):
                print("Refused: the run is closing and takes no more repos.")
                return 1
            running_slugs = {r["slug"] for r in running["repos"]}
            new_slugs = {slug for slug in scope if slug not in running_slugs}
            reopen = sorted(r["slug"] for r in running["repos"] if r["slug"] in scope and r["state"] == "done")
            lifted = set(running.get("stopped", [])) & set(scope)  # a repo the owner resumed and names again is built again
            if not new_slugs and not reopen and not lifted:
                held = ", ".join(r["slug"] for r in running["repos"])
                print(f"Refused: the run already holds {held}.")
                return 1
            running["repos"].extend(list(scope[slug] for slug in sorted(new_slugs)))
            running["reopen"] = sorted({*running.get("reopen", []), *reopen})  # the run reopens them, since it rewrites its record
            running["stopped"] = sorted(set(running.get("stopped", [])) - set(scope))
            write(running)
            repos_str = ", ".join(r["slug"] for r in running["repos"])
            ignored = [flag for flag, value in (("--hours", hours), ("--cap", cap), ("--goal", goal), ("--ask", not autonomous), ("--no-cap", no_cap)) if value]
            print(f"The run now holds {repos_str}."
                  + (f" The run keeps its own settings, so {', '.join(ignored)} {'is' if len(ignored) == 1 else 'are'} ignored." if ignored else ""))
            return 0
        if cap is None and not no_cap:  # every run holds the default cap unless the owner asks for none
            cap = cmd_drain.SPEND_CAP
        until = now + hours * 3600 if hours else None
        stop_path().unlink(missing_ok=True)
        failure_log.write_private(end_path(), _stamp(until) if until else NO_END)
        record = {"beat": now, "start": now, "until": until, "ended": None, "why": "", "goal": goal,
                  "autonomous": autonomous,
                  "cap": cap, "spent": 0.0, "partial": False, "cap_reached": False, "limit": None, "waits": [], "repos": list(scope.values())}
        log = saved_state.path("logs/headsdown.log")
        log.parent.mkdir(mode=0o700, exist_ok=True)
        agent_loop.roll(log)
        with open(log, "a", encoding="utf-8") as out:
            process = io.spawn([sys.executable, "-u", "-m", "lib.cmd_headsdown"], cwd=str(OC_ROOT / "scripts"), stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                               start_new_session=True)
        awake = io.keep_awake(process.pid)
        write({**record, "pid": process.pid, "awake": awake, "held_seconds": None})
    maintain.close_resolved()
    sleep = "Sleep is prevented while it runs." if awake else "Sleep is not prevented: this is not a Mac, caffeinate is missing or it cannot start."
    held = f"a spending cap of {figures.cost_words(cap)}" if cap is not None else "no spending cap"
    own = (" It answers open items with their recommendations, and holds the story"
           " of an item with none." if autonomous else " It leaves open items for the owner.")
    print(f"Heads down run started on {', '.join(scope)} in its own process, with {held}. "
          f"Log: {out.name}. {sleep}{own}")
    return 0


def stop(io=None, now: bool = False, slug: str = "") -> int:
    """Tell every drain to stop, a heads down run's or a plain one: no new story starts and each drain ends after the work in progress; `now` ends each live drain at once, which releases its stories.
    With a SLUG only that repo's drain is told, and the run starts it no more."""
    io = io or Io()
    drains = [d for d in run_lock.live_locks(io.now()) if not slug or d[0] == slug]
    finishing = [f for f in run_lock.finishers(io.now()) if not slug or f[0] == slug]  # a run only finishing still ends after its work
    record = active(io.now())
    named = bool(slug) and any(r["slug"] == slug for r in record.get("repos", []))
    if not (record if not slug else named) and not drains and not finishing:
        print("Nothing is running.")
        return 1
    if named:
        with failure_log.locked(record_path()):
            written = read()
            write({**written, "stopped": sorted({*written.get("stopped", []), slug})})
    elif record and not slug:
        failure_log.write_private(stop_path(), "")  # before the end time, so the run never reads this stop as its time being reached
        failure_log.write_private(end_path(), _stamp(io.now()))
    for held, rec in drains:
        run_lock.mark_stopping(held, rec["pid"])
        if now:
            os.kill(rec["pid"], signal.SIGTERM)  # the drain releases its claims on the way out
    run_lock.stop_repos(([slug] if slug else [r["slug"] for r in record.get("repos", [])] + [held for held, _ in drains + finishing]), io.now())
    print("The run was told to stop. No new story starts, and "
          + ("its builders are ended now." if now else "it ends after the work in progress."))
    return 0


def cap_change(amount: float, io=None) -> int:
    """Raise the run's spending cap to `amount` dollars; the run takes it in at its next look.
    Refused when no run is going, when it reached its cap, or when amount is not above the spend."""
    io = io or Io()
    with failure_log.locked(record_path()):  # the check and the write are one step, as in `start`
        if not (record := active(io.now())):
            print("No heads down run is in progress.")
            return 1
        if record["cap_reached"]:
            print(f"Refused: the run reached its cap of ${record['cap']:.2f} and is ending.")
            return 1
        if amount <= record["spent"]:
            print(f"Refused: the run has spent ${record['spent']:.2f}, so the cap must be higher.")
            return 1
        # the cap the run started with is the first entry, once a cap is raised
        record.setdefault("caps", [{"cap": record["cap"], "at": record["start"]}])
        record["cap"] = amount
        record["caps"].append({"cap": amount, "at": io.now()})
        write(record)
    print(f"The run's spending cap is now {figures.cost_words(amount)}.")
    return 0


def check_end(io, record: dict, counted: set) -> None:
    """Read the spend, then note why the run is ending once the cap, a stop or the time is met; the first reason stays, and at the cap each drain's end time is set to now.
    Each look also answers the owner items an autonomous run can answer, before `follow` wakes the chat."""
    adopt_cap(record)
    answer_own(io, record)
    read_spend(record, counted)
    if not record["cap_reached"] and record["cap"] and record["spent"] >= record["cap"]:
        record["cap_reached"] = True
        failure_log.write_private(end_path(), _stamp(io.now()))
        print(f"{CAP_REACHED} ${record['spent']:.2f} of ${record['cap']:.2f} ({figures.PRICE_NOTE}).")
    if not record["why"]:
        out = sum(repo["stopped"] for repo in record["repos"]) >= STOP_LIMIT and not any(repo["landed"] for repo in record["repos"])
        record["why"] = (CAP_REACHED if record["cap_reached"] else STOPPED if stop_path().exists()
                         else TIME_REACHED if record["until"] and io.now() >= record["until"] else STOPS_REACHED if out else "")
        if record["why"] == STOPS_REACHED:  # each drain ends at once, as at the cap
            failure_log.write_private(end_path(), _stamp(io.now()))
            print(STOPS_REACHED)


def may_review(io, record: dict, counted: set, pause: str, answered: bool = False) -> bool:
    """True when one more reviewer may start: no usage limit or GitHub hold paused the run's last look, and the run is not ending, or for a story the owner
    answered about, its cap is not reached. It reads the spend again and writes the record, so a run that is judging still reports itself alive."""
    record["beat"] = io.now()
    check_end(io, record, counted)
    write(record)
    return not pause and not record["cap_reached" if answered else "why"]


def unjudged(io, record: dict, repo: dict, offered: set[int]) -> set[int]:
    """The repo's answered questions the run may still pass to `settle` now."""
    if record["cap_reached"] or record["limit"] or io.now() < repo.get("resume", 0) or gh_budget.refusal():
        return set()
    return {item["id"] for item in settle_stopped.answers(repo, record["start"]).values()} - offered


def close_answers(io, record: dict, offered: set[int]) -> bool:
    """With every repo done, record that the run takes no more answers, so `owner done` judges a later one itself, and return True. False while one waits
    for the run. `judge_answer` reads the record under the same lock, so no answer falls between this look and that note."""
    with failure_log.locked(record_path()):
        if any(unjudged(io, record, repo, offered) for repo in record["repos"]):
            return False
        take_written(record)  # the lock is held here
        if any(repo["state"] != "done" for repo in record["repos"]):  # a repo a start added or reopened
            return False
        record["answers_closed"] = True
        write(record)
    return True


def end_rows(repo: dict) -> list[dict]:
    return [row for row in spend_record.rows()
            if row.get("stage") == "run-end" and row.get("slug") == repo["slug"]]


def drain_running(io, repo: dict, process, before: list[dict]) -> bool:
    """True while the drain the run started works the repo: its process lives, or it restarted itself on new code and the new drain has not ended."""
    if process.poll() is None:
        return True
    rows = [row for row in spend_record.rows() if row.get("repo") == repo["name"] and row.get("stage")
            and row.get("slug", repo["slug"]) == repo["slug"]]
    last = next((i for i in range(len(rows) - 1, -1, -1) if rows[i]["stage"] == "run-end" and rows[i] not in before), None)
    if last is None or not cmd_status._restarting(rows[:last + 1]):
        return False
    return bool(run_lock.active(repo["slug"], io.now())) or io.runner_alive(repo["name"])


def start_drain(io, repo: dict, flags: tuple = ()):
    """Start the repo's drain as `olivercode drain` does, with the run's end-time file, and return its process."""
    started = []
    cmd_drain.detach([repo["path"], *flags], Path(repo["path"]), lambda *args, **kwargs: started.append(io.spawn(*args, **kwargs)),
                     env={**os.environ, cmd_drain.END_ENV: str(end_path())})
    return started[0]


def board_stories(io, repo: dict) -> list[dict] | None:
    """The repo's open stories as the board reads them, or None when the board cannot be read: an unread board is not an empty one."""
    try:
        stories, _ = io.open_stories(repo)
    except Exception:  # noqa: BLE001 -- an unreadable board is said, never read as no stories
        return None
    return stories


def buildable(stories: list[dict] | None, repo: dict) -> list[int] | None:
    """The numbers of the repo's open stories a drain may start now, or None when the board was not read."""
    if stories is None:
        return None
    return [s["number"] for s in stories
            if not s.get("held") and not s.get("blocked_by") and not agent_loop.capped(s["number"], repo["slug"])]


def refused_waiting(io, record: dict) -> list[str]:
    """Each story of this run left open by a refusal: the landing gate's, with what it needs, or a
    landed story's refused close (its row's code), with the refusal's first line."""
    found = []
    for repo in record["repos"]:
        try:
            open_ = {s["number"] for s in io.open_stories(repo)[0] or []}
        except Exception:  # noqa: BLE001 -- an unreadable board names nothing
            continue
        for n, rows in settle_stopped.stopped_stories(repo, record["start"]).items():
            reason, name = str(rows[-1].get("reason")), f"#{n} ({repo['slug']})"
            if n in open_ and rows[-1].get("code") == "close-refused":
                found.append(f"{name} landed and stays open: {reason.splitlines()[0]}")
            elif n in open_ and "weakened-test" in reason:
                found.append(f"{name} needs the skip or `|| true` its refusal comment names undone")
    return found


def repo_outcome(repo: dict, why: str, state: str = "done", final: bool = False) -> None:
    """Leave the repo in `state` with no drain, and announce why. A repo not `final` is still
    held back, so what it waits for is added to the record; a final repo is done."""
    repo["state"], repo["why"] = state, why
    if final:
        print(f"{repo['slug']} is done: {why}.")
    else:
        repo["waited"].append(why)
        print(f"{repo['slug']} waits: {why.rstrip('.')}.")


def landed_rows(repo: dict) -> list[dict]:
    return [row for row in spend_record.rows() if row.get("stage") == "landed" and intake.runner(row) == "drain"
            and row.get("repo") == repo["name"] and row.get("slug", repo["slug"]) == repo["slug"]]


def when(at: float) -> str:
    return local_config.local_time(at, "%b %-d at %-I:%M %p %Z")


def note_wait(io, record: dict, repo: dict, cause: str, reset: float | None) -> None:
    """Keep in the record what the repo's drain met and the reset it named, whether or not the run waits for it."""
    record["waits"].append({"slug": repo["slug"], "cause": cause, "reset": reset, "at": io.now()})


def next_try(io, record: dict) -> None:
    """Set the next try one growing wait from now (a minute, doubling to an hour), and end the run's starts when that is not within its time."""
    record["limit"]["next"] = io.now() + cmd_drain.wait_seconds(record["limit"].get("tries", 0), io.now())
    if record["until"] and record["limit"]["next"] >= record["until"]:
        record["why"] = record["why"] or NO_TIME


def check_limit(io, record: dict, repo: dict, ends: list[dict], drain: dict) -> bool:
    """Open, move or lift the run's usage-limit wait for how a drain ended, and return True when it ended for the limit; the latest reset after the drain's own start holds every repo's drain.
    With none, `limit` counts the tries and holds the time of the next, and a try that landed a story or ended for another reason lifts the wait."""
    limit, now = record["limit"], io.now()
    tried = bool(limit) and limit.get("try") == repo["slug"]
    if tried:
        limit["try"] = ""
        if drain["lost"]:  # it tried nothing
            limit["tries"] -= 1
            return False
    met = [row for row in ends if row.get("usage_limit")]
    landed = any(row.get("landed") for row in ends)
    if tried and (landed or not met):
        record["limit"] = None
    if not met:
        return False
    reset = max((row.get("reset", 0) for row in met), default=0)
    reset = reset if reset > drain["started"] else None
    note_wait(io, record, repo, LIMIT, reset)
    if reset and record["until"] and reset >= record["until"]:
        record["limit"], record["why"] = {"reset": reset}, record["why"] or LIMIT_LATE
    elif reset and reset > now:
        record["limit"] = {"reset": max(reset, (record["limit"] or {}).get("reset") or 0)}
    elif reset:
        if tried:  # it passed while the try ran
            record["limit"] = None
    elif tried and not landed:
        next_try(io, record)
    elif not tried and not limit:
        record["limit"] = {"reset": None, "tries": 0, "try": ""}
        next_try(io, record)
    return True


def _rebuilt(repo: dict, n: int, rows: list[dict]) -> bool:
    """Whether a story the drain stopped goes back to Ready: a reader's "waits" always does, and a "leave" does unless its newest stop is one a rebuild repeats (#3544)."""
    verdict = repo.get("judgements", {}).get(str(n), {}).get("outcome")
    return verdict == "waits" or (verdict == "leave" and rows[-1].get("code") not in REPEAT_STOPS)


def _saved_idle(repo: dict, drain: dict) -> list[int]:
    """The stories the drain stopped whose newest stop is idle with saved files, and that the run judged neither owner's nor split: each gets one more build, once (#3649)."""
    judged = repo.get("judgements", {})
    return [n for n, rows in settle_stopped.stopped_stories(repo, drain["started"]).items()
            if rows[-1].get("code") == "idle" and rows[-1].get("files") and judged.get(str(n), {}).get("outcome") not in ("owner", "split")
            and n not in repo.get("relaunched", [])]


def drain_ended(io, record: dict, counted: set, repo: dict, drain: dict) -> None:
    """Take in how the repo's drain ended: count its stories, judge the stopped ones, and leave the repo done, waiting for GitHub or its board, or ready for a start."""
    ends = [row for row in end_rows(repo) if row not in drain["before"]]
    landed = sum(row.get("landed", 0) for row in ends)
    repo["landed"] += landed
    repo["stopped"] += sum(row.get("stopped", 0) - row.get("carried", 0) for row in ends)  # a restart's carried stories count once (#1783)
    drain["lost"] = not ends and bool(run_lock.active(repo["slug"], io.now()))  # it found another drain holding the repo
    check_end(io, record, counted)  # a cap, a stop or the time met by now stays the run's reason ahead of the limit's
    limited = check_limit(io, record, repo, ends, drain)
    # the epoch time GitHub is held until: the later of gh_budget's recorded hold and the reset of a fresh points reading under the reserve, or 0
    floor = gh_budget._floor()
    points = io.points() if floor > 0 else {}
    low = points.get("remaining", floor) < floor and points.get("reset", 0) > io.now()
    if reset := max(gh_budget.blocked_until(), points["reset"] if low else 0):
        note_wait(io, record, repo, HOLD, reset)
    pause = bool(limited or reset or record["limit"])
    io.settle(record, repo, partial(may_review, io, record, counted, pause))
    if landed:
        repo["empty"] = 0  # a landing starts the count of empty drains again
    if not landed: io.promote(repo)  # nothing built, so buildable Backlog stories go to Ready
    repo["state"], repo["why"] = "waiting", ""
    if reset and drain["after_hold"] and not landed and not drain["lost"]:
        repo_outcome(repo, STILL_HELD, final=True)
    elif reset and record["until"] and reset >= record["until"]:
        repo_outcome(repo, f"GitHub is held until {when(reset)}, after the run's end", final=True)
    elif reset:
        repo["resume"] = reset
        repo_outcome(repo, f"GitHub is held until {when(reset)}", "paused")
    elif not limited and not landed and not run_lock.active(repo["slug"], io.now()) and not run_lock.finisher(repo["slug"]):  # an empty drain (#1952); one an earlier drain still finishing shares the repo, so it counts for nothing (#3524)
        repo["empty"] = repo.get("empty", 0) + 1
        if repo["empty"] >= EMPTY_PASSES and (saved := _saved_idle(repo, drain)):  # a stop whose rounds changed nothing but left commits gets one more build before the repo is given up (#3649)
            io.relaunch(repo, saved)
            repo.setdefault("relaunched", []).extend(saved)
            repo["empty"] = 0
        elif repo["empty"] >= EMPTY_PASSES:
            sent = io.send_cards(repo)  # stories just set to Ready may still read as Backlog, so the one reread comes after the writes land (#2096)
            left = buildable(board_stories(io, repo), repo)
            if left is None or sent is False:  # nothing is known of the board, so the repo waits and is looked at again
                repo["resume"] = io.now() + UNREAD_WAIT
                repo_outcome(repo, "its board could not be read" if left is None else "its card moves are unsent", "paused")
            elif left and repo.get("holds", 0) < HOLDS:  # stories a drain may build remain, so the repo is held and tried again, never called done (#2027)
                repo["holds"] = repo.get("holds", 0) + 1
                repo["empty"] = 0
                repo["waited"].append(f"{NO_PROGRESS} with {len(left)} buildable stories left ({', '.join('#' + str(n) for n in left[:5])})")
                print(f"{repo['slug']} is held, not done: {len(left)} buildable stories remain, so its drain goes again.")
            else:
                repo["left"] = sorted({*repo.get("left", []), *left})  # the buildable stories left when done, which a later look must not take for new (#3586)
                repo_outcome(repo, NO_PROGRESS, final=True)
        # the stories this drain stopped that the run judged to be left, or to wait on a Blocked by story (#2568), not yet put back on Ready once
        elif again := [n for n, rows in settle_stopped.stopped_stories(repo, drain["started"]).items()
                       if _rebuilt(repo, n, rows) and n not in repo.get("relaunched", [])]:
            io.relaunch(repo, again)
            repo.setdefault("relaunched", []).extend(again)


def owner_asked(repo: dict, n: int, asked: list[str]) -> bool:
    """True when an open owner line keyed to story n of the repo holds it until the owner answers it (#3527, #3671)."""
    return any(k.endswith(f":{repo['slug']}#{n}") for k in asked)


def ready_startable(story: dict, repo: dict, asked: list[str]) -> bool:
    """True when a drain would start the story once its card is on Ready: the drain's own check with the status set, and the holds `promote` and `buildable`
    keep on a Backlog story (#3748)."""
    n = story["number"]
    return (not drain_io.skip_reason({**story, "status": "Ready"}, Path(repo["path"]))[0] and not held_in_backlog(story)
            and not story.get("blocked_by") and not agent_loop.capped(n, repo["slug"]) and not owner_asked(repo, n, asked))


def fault_retries(repo: dict, commit: str, stories: list[dict], asked: list[str]) -> list[int]:
    """The open stories whose newest stop is a machine fault written on an older OliverCode commit than `commit`, not yet put back on Ready for it (#3716),
    and that a drain would start once back on Ready (#3748).
    shortcut: any other commit counts as newer, with no ancestry check, upgrade when a checkout can move back to an older commit."""
    if not commit:
        return []
    retried, by_number = repo.get("retried", {}), {s["number"]: s for s in stories}
    return [n for n, rows in settle_stopped.stopped_stories(repo, 0).items()
            if n in by_number and rows[-1].get("code") in FAULT_STOPS and (old := rows[-1].get("commit")) and old != commit
            and retried.get(str(n)) != commit and ready_startable(by_number[n], repo, asked)]


def reopen_new(io, record: dict) -> bool:
    """Reopen each repo done for no progress that now holds a buildable story the run has not seen or tried, or a story a machine fault stopped that a newer
    OliverCode commit may have fixed: that story goes back on Ready once for that commit, and its judgement is dropped (#3716). True when one reopens."""
    if record["why"]:
        return False
    commit = failure_log.engine_commit()
    for repo in record["repos"]:
        if repo["state"] == "done" and repo["why"] == NO_PROGRESS:
            tried = settle_stopped.stopped_stories(repo, record["start"])
            stories = board_stories(io, repo) or []
            open_ = buildable(stories, repo) or []
            asked = [str(i.get("key")) for i in owner_queue.open_items()]  # an open owner line keyed to a story holds it (#3527, #3671)
            if faults := fault_retries(repo, commit, stories, asked):
                io.relaunch(repo, faults)
                for n in faults:
                    repo.get("judgements", {}).pop(str(n), None)
                repo.setdefault("retried", {}).update({str(n): commit for n in faults})
                reopen_repo(repo)
            elif [n for n in open_ if n not in repo.get("left", []) and n not in tried]:
                reopen_repo(repo)
    return any(repo["state"] != "done" for repo in record["repos"])


def owner_verdict(record: dict, item: dict) -> str:
    """How an autonomous run treats this open owner item: "answer" with its recommendation, "hold" its story (it names one of this run's repos and has no recommendation), or "" to leave it for the owner.
    Neither verdict is given for an owner-only item, and "answer" withholds a recommendation that holds a secret."""
    if not record.get("autonomous") or OWNER_ONLY.search(str(item.get("step", ""))):
        return ""
    if item.get("recommend"):
        return "" if owner_queue.holds_secret(item["recommend"]) else "answer"
    return "hold" if settle_stopped.key_slug(item) in {r["slug"] for r in record["repos"]} else ""


def answer_own(io, record: dict) -> None:
    """Close each open item `owner_verdict` says to answer with its recommendation, through the owner queue; one it says to hold has its story commented on and closes.
    An item whose comment is not posted stays open."""
    for item in owner_queue.open_items():
        verdict = owner_verdict(record, item)
        if verdict == "answer":
            owner_queue.close(item["id"], "answered by its recommendation: an autonomous run",
                            answer=item["recommend"])
            record.setdefault("answered", []).append(
                {"id": item["id"], "step": item["step"], "answer": item["recommend"]})
            print(f"Answered question #{item['id']} with its recommendation: {item['recommend']}")
        elif verdict == "hold":
            key = settle_stopped.QUESTION_KEY.fullmatch(str(item["key"]))
            repo, n = next(r for r in record["repos"] if r["slug"] == key[1]), int(key[2])
            if io.hold(repo, n, item["step"]):
                owner_queue.close(item["id"], "held by an autonomous run: no recommendation")
                print(f"Held #{n} with no recommendation, and said why on it: {item['step']}")


def chain(stories: list[dict]) -> int:
    """The longest run of open stories each blocked by the next, in a repo's open stories."""
    blockers = {s["number"]: s.get("blocked_by") or [] for s in stories}
    def depth(n: int, seen: frozenset) -> int:
        return 0 if n in seen or not blockers.get(n) else 1 + max(depth(b, seen | {n}) for b in blockers[n])
    return max((depth(n, frozenset()) for n in blockers), default=0)


def plan_order(io, repos: list[dict]) -> list[dict]:
    """The repos with a P0 story first, then the longest chain of blocked stories, then the order the owner gave. A board that cannot be read ranks last."""
    def rank(repo: dict) -> tuple[bool, int]:
        try:
            stories, _ = io.open_stories(repo)
        except Exception:  # noqa: BLE001 -- a board that raises never ends the run
            stories = None
        stories = stories or []
        return not any(intake.priority_of(s) == "P0" for s in stories), -chain(stories)
    return sorted(repos, key=rank)  # sorted is stable, so equal repos keep the owner's order


def tell_plan(io, record: dict, drains: dict, limit: int) -> None:
    """Keep the run's plan in the record (what is building, what is queued, why the limit is low) for the status, and notify the owner when it
    first stands and when it changes, at most every PLAN_GAP seconds."""
    queued = [r["slug"] for r in record["repos"] if r["state"] == "waiting" and r["slug"] not in drains and not run_lock.active(r["slug"], io.now())]
    plan = {"building": sorted(drains), "queued": queued, "limit": limit, "cause": io.low_cause()}
    told = record.get("told") or {}
    record["plan"] = plan
    if plan != told.get("plan") and io.now() - told.get("at", -PLAN_GAP) >= PLAN_GAP:
        record["told"] = {"plan": plan, "at": io.now()}
        io.notify(cmd_status.plan_line(plan))


def tell_drought(io, record: dict, drains: dict) -> None:
    """Notify the owner once for each 30 minutes in which no story landed while a repo still waits or builds, with the cause and the busiest process."""
    landed, now = sum(repo["landed"] for repo in record["repos"]), io.now()
    seen = record.get("landing") or {}
    if landed != seen.get("count"):
        seen = record["landing"] = {"count": landed, "at": now}
    waiting = any(repo["state"] in ("running", "waiting") for repo in record["repos"])
    if waiting and now - max(seen["at"], seen.get("told", 0)) >= cmd_status.DROUGHT:
        seen["told"] = now
        cause = io.low_cause() or ("every builder is busy" if drains else "no cause found")
        io.notify(f"No story has landed for {cmd_status.DROUGHT // 60} minutes while Ready stories wait. Cause: {cause}. Busiest: {io.busiest() or 'unknown'}.")


def run(io=None) -> int:
    """The run's own process: look at each repo until every one is done, then record the end."""
    io = io or Io()
    with failure_log.locked(record_path()):  # `start` holds this lock until the record names this process
        record = read()
    drains: dict[str, dict] = {}  # slug -> the drain's process and what there was when it started
    counted = {key for key, _ in spend_record.run_rows(record)}  # the spend of the rows since the start is in the record already, so a restarted run counts nothing twice
    offered: set[int] = set(record.pop("offered", []))  # the answered questions a look between drains has passed to `settle`, kept over a restart
    seen = loaded_code()  # the engine's code this process runs on, to see a change on disk (#3110)
    calm = None  # the builder limit's state, which `tune` moves at each look
    if "plan" not in record:
        record["repos"] = plan_order(io, record["repos"])  # once: a restart keeps the order it began with
    reopened = io.now()  # the last look at the finished repos, which a long drain of another repo must not hold back (#3747)
    while True:
        record["beat"] = io.now()
        calm = io.tune(calm)
        room = io.builders()
        ended = False
        for repo in record["repos"]:  # every ended drain is taken in before any starts, so none starts against a limit another repo's drain just met
            if not (drain := drains.get(repo["slug"])):
                continue
            if not drain_running(io, repo, drain["process"], drain["before"]):
                ended = True
                del drains[repo["slug"]]
                repo.pop("pid", None)  # the number may name another process by now
                drain_ended(io, record, counted, repo, drain)
            elif (record["limit"] or {}).get("try") == repo["slug"] and any(row not in drain["landings"] for row in landed_rows(repo)):
                record["limit"] = None
                print(f"{repo['slug']} landed a story, so the usage limit no longer holds the other repos.")
        if not drains and code_changed(seen):  # a drain's landing changed the engine's code: a fresh process on it resumes this record (#3110)
            check_end(io, record, counted)
            record.update(restarts=record.get("restarts", 0) + 1, offered=sorted(offered))
            write(record)
            if fault := io.restart():  # returns only when the exec failed, and the run then ends with that reason
                why = f"{RESTART_FAILED}: {fault}."
                record["why"] = record["why"] or why
                agent_loop.log_stage("run-heads-down", "heads-down", "restart-failed", reason=why)
                print(why)
                write(record)
        if ended or io.now() - reopened >= REOPEN_SECONDS:
            reopen_new(io, record)
            reopened = io.now()
        # shortcut: an answer given while the cap, a usage limit or a hold lasts to the run's end is judged by no one, upgrade when one is lost
        for repo in record["repos"]:  # an answered story is judged once more while no drain works its repo, also as the run ends (#1659)
            if repo["slug"] not in drains and (new := unjudged(io, record, repo, offered)):
                offered |= new
                if io.settle(record, repo, partial(may_review, io, record, counted, "")):
                    repo["state"], repo["why"] = "waiting", ""
        check_end(io, record, counted)  # no start rests on a spend or a time read before a drain ended
        if (record["limit"] or {}).get("reset") and io.now() >= record["limit"]["reset"]:
            record["limit"] = None
        queue = sorted(record["repos"], key=lambda r: r["starts"]) if room < len(record["repos"]) else record["repos"]  # with too few builders, a repo not yet drained goes before one that ends and starts again
        for repo in queue:
            slug, limit = repo["slug"], record["limit"]
            if repo["state"] == "done" or slug in drains:
                continue
            held = run_lock.active(slug, io.now()) or run_lock.finisher(slug)  # a drain still finishing its story holds the repo too (#3524)
            if record["why"]:
                repo_outcome(repo, HELD if held else ENDING, final=True)
            elif slug in record.get("stopped", []):
                repo_outcome(repo, "the owner stopped this repo", final=True)
            elif io.now() < repo.get("resume", 0):
                continue
            elif limit and (limit["reset"] or limit["try"] or io.now() < limit["next"]):
                why = (f"the usage limit resets {when(limit['reset'])}" if limit["reset"]
                       else "the usage limit named no usable reset, so one drain tries each hour")
                if repo["why"] != why:
                    repo_outcome(repo, why, "paused")
            elif held:
                if repo["state"] != "held":
                    repo_outcome(repo, HELD, "held")
            elif len(drains) >= room:
                continue  # queued: it starts when an open drain ends or the limit rises
            else:
                if repo["starts"] == 0:
                    io.groom(repo)
                    io.promote(repo)
                io.send_cards(repo)  # the drain's first read sees every story set to Ready before it (#2096)
                drain = {"before": end_rows(repo), "landings": landed_rows(repo), "started": io.now(), "after_hold": repo.pop("resume", None) is not None}
                drains[slug] = {**drain, "process": start_drain(io, repo, ("--parallel", "1") if limit else ())}
                repo["pid"] = drains[slug]["process"].pid  # what `stop --now` signals
                if limit:  # the one try of this hour
                    limit["try"], limit["tries"] = slug, limit["tries"] + 1
                repo["state"], repo["why"], repo["starts"] = "running", "", repo["starts"] + 1
        tell_plan(io, record, drains, room)
        tell_drought(io, record, drains)
        write(record)
        if not all(repo["state"] == "done" for repo in record["repos"]):
            io.sleep(CHECK_SECONDS)
        elif reopen_new(io, record):  # a story arrived since the last look, so the repo is drained again at once
            continue
        elif close_answers(io, record, offered):  # else an answer came in during this look, so the run looks again at once
            break
    check_end(io, record, counted)  # the rows the last drain wrote as it ended
    record["goal_check"] = io.goal(record)  # one reviewer, unless no goal, the cap or a hold stands (#1658)
    check_end(io, record, counted)  # and the reviewer's own spend
    if not record["why"] and (waiting := refused_waiting(io, record)):
        record["why"] = f"Stopped, not done: {len(waiting)} refused stories wait in Backlog: {'; '.join(waiting)}."
    record["why"] = record["why"] or ALL_DONE
    record["ended"] = io.now()
    if stop_path().exists():
        agent_loop.log_stage("run-heads-down", "heads-down", "stop-exit",
                             started_at=stop_path().stat().st_mtime)
    record["held_seconds"] = round(record["ended"] - record["start"]) if record.get("awake") else 0
    write(record)
    print(f"Heads down run ended. {record['why']}")
    try:
        print(f"Report written to {cmd_status.write_report(record, opened=io.open_stories)}")
    except Exception as exc:  # noqa: BLE001 -- the run has ended, so a report bug is said in its log
        print(f"The report was not written: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


def follow(after: int = 0, io=None) -> int:
    """Print nothing until the run queues a question for the owner numbered above `after`, or ends. Then print it and return, so a chat that runs this in
    the background wakes only then. It changes nothing."""
    io = io or Io()
    if not (start := read().get("start")):
        print("No heads down run is recorded.")
        return 1
    while True:
        record = reap(io.now(), io)
        over = run_lock.dead_reason(record, io.now(), io.alive)  # read before the queue, and the process writes its report before it exits
        new = [i for i in owner_queue.open_items() if i["session"] == "headsdown" and i["id"] > after
               and figures.epoch(i["created"]) >= int(start)
               and owner_verdict(record, i) != "answer"]  # the run answers these itself
        if new or over:
            break
        io.sleep(CHECK_SECONDS)
    for item in new:
        key = settle_stopped.QUESTION_KEY.fullmatch(str(item.get("key")))
        waits = item.get("waits") or (f"#{key[2]}" if key else "nothing named")
        print(f"Question {item['id']}: {item['step']}\nRecommendation: {item.get('recommend') or 'none given'}\n"
              f"Waits on it: {waits}{f' in {key[1]}' if key else ''}")
    if not over:
        print(f"The run carries on. Follow it again with `follow --after {new[-1]['id']}`.")
    elif record.get("ended"):
        print(f"The heads down run ended. {record['why']}")
    else:
        print(f"The heads down run stopped without ending: {over}. Log: {saved_state.path('logs/headsdown.log')}")
    return 0


def main(argv: list[str], io=None) -> int:
    """The module's entry point: no argument is the run's own process, as `start` spawns it. `start` is the one entry that begins a run, with or
    without `--hours`, and `olivercode drain REPO --hours` hands its repos to it; a chat calls `start` and `follow`."""
    if not argv:
        io = io or Io()
        code = run(io)
        io.clean()  # after the report, so the record and the report never wait on the cleanup
        return code
    # a plain amount only: a sign or an exponent is no cap
    if argv[:1] == ["cap"] and len(argv) == 2 and argv[1].replace(".", "", 1).isdigit():
        if 0 < (amount := float(argv[1])) <= cmd_drain.MOST:
            return cap_change(amount, io=io)
    # a switch takes no value, so it is set aside before the values are read
    switches = {a for a in ("--autonomous", "--ask", "--no-cap") if argv[0] == "start" and a in argv}
    argv = [a for a in argv if a not in switches]
    autonomous, no_cap = "--ask" not in switches, "--no-cap" in switches  # --autonomous is still accepted and is the default
    takes = {"start": {"--hours", "--cap", "--goal"}, "follow": {"--after"}}
    if parsed := argv[0] in takes and cli.flags(argv[1:], takes[argv[0]]):
        values, repos = parsed
        try:
            numbers = {name[2:]: float(value) for name, value in values.items() if name != "--goal"}
        except ValueError:
            numbers = {"": 0.0}
        if all((0 <= number <= cmd_drain.MOST) if name == "after" else (0 < number <= cmd_drain.MOST) for name, number in numbers.items()):  # also refuses nan; an id may be 0
            if argv[0] == "start":
                return start(repos, numbers.get("hours"), numbers.get("cap"),
                             values.get("--goal", ""), io=io, autonomous=autonomous, no_cap=no_cap)
            if not repos:
                return follow(int(numbers.get("after", 0)), io)
    print('Usage: python3 -m lib.cmd_headsdown start REPO... [--hours H] [--cap DOLLARS | --no-cap]'
          ' [--goal "TEXT"] [--ask] | follow [--after ID] | cap DOLLARS')
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
