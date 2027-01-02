"""OliverCode's own agent loop: Claude Code headless does the work, OliverCode owns the rounds around it.
The runner runs the repo's own validation outside any session, and a stopped loop leaves the working tree as it is."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from lib import failure_log, gitfiles, limits, local_config, model, process_table, run_scope, saved_state, smoke_runner, standard, usage_sessions, validated
from lib.usage_sessions import json_objects  # noqa: F401 -- the one JSON line reader, re-exported for cmd_status and report_days
from lib.failure_log import append_run_log, roll, run_log_lines, run_log_rows  # noqa: F401 -- re-exported: the loop's callers read the run log through it
from lib.gitfiles import is_engine_repo, origin_of  # noqa: F401 -- re-exported for the same callers
from lib.limits import ceiling, is_fixed, limit, pin_of
from lib.local_config import OC_ROOT, setting  # noqa: F401 -- setting is read through this module
from lib.policy import validation_command
from lib.validate_gates import PROGRESS

# what the CLI says when the account's allowance is spent. A limit is named by its kind, so a full context never matches.
# shortcut: a wording Claude Code adds later is missed, add it here when a drain runs past it
USAGE_LIMIT = re.compile(r"(?:usage|session|weekly|\d+-hour|opus|sonnet) limit"
                         r"|^[ \t]*(?:You['’]ve (?:hit|reached) your|You['’]re out of (?:usage credits|extra usage)|Your org is out of usage)", re.I | re.M)
USAGE_LIMIT_REASON = "Claude usage limit reached"
RESET_EPOCH = re.compile(r"\|[ \t]*(\d{10})\b")
# 'resets 3pm (Europe/London)' or 'resets Oct 6 at 1:30pm (America/New_York)'. shortcut: a reset with no zone is unreadable, upgrade when the CLI prints one
RESET_AT = re.compile(r"\bresets(?:\s+at)?\s+(?:(?P<month>[a-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:,?\s+(?P<year>\d{4}))?(?:,|\s+at)?\s+)?"
                      r"(?P<hour>\d{1,2})(?::(?P<minute>\d\d))?\s*(?P<half>[ap]m)?\s*\((?P<zone>[^()\n]+)\)", re.I)
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
RESUMABLE = ("max_turns", "timeout")  # stops that leave a healthy session worth resuming
RESUME_LIMIT = 3  # a RESUMABLE stop is resumed this many times before the round gives up
TIMEOUT_LIMIT = 3  # a story's builder calls that time out in one run: the second is announced, the third ends the build as stuck
TIMEOUTS: dict[str, int] = {}  # story -> its builder calls that have timed out in this process, across rounds and restarts
CONTINUE = "Your session stopped before you finished ({why}). Continue from where you left off, commit by explicit path and stop."
TAIL_LINES = 60
TAIL_CHARS = 6000
FAILING_SHOWN, FAILING_LINES, FAILING_CHARS = 5, 8, 800  # failing tests named above the tail, lines and characters of each
DIFF_LIMIT = 40_000
VALIDATE_TIMEOUT = 3600
SANDBOX_CHECK_TIMEOUT = 900  # seconds the repo's sandboxCheck gets before it counts as a failure
SANDBOX_CHECK_RESUMES = 2  # times a round resumes its session with a failing sandboxCheck, before full validation runs as before
IMAGE_DIR = "check-images"
OUTPUT_FILE = "validation-output.txt"  # beside IMAGE_DIR: the whole output of the last passed validation
IMAGE_LIST = 20  # images a brief names
LADDER = ("haiku", "sonnet", "opus")
BACKSTOP = 12.00  # dollars any story may spend, reader reviews included and carried across drains, before no further round starts
SPLIT_RETURNS = 2  # the reader's nth return of findings on the same story that marks it struggling too, so a third fix session never starts
CHECK_REPEATS = 3  # the nth round in which the same named check fails that stops the build, in any wording of its output
RESTART_ROUND = 3  # a story whose last build reached this round starts its next build one level up
# unittest's, pytest's and node --test's lines that name a failing test (node's `✖` line ends in its duration)
FAILED_TEST = re.compile(r"^(?:(?:FAIL|ERROR): (\w+ \([\w.]+\).*)|FAILED (\S+::\S+)|not ok \d+ - (.+)|\s*✖ (.+ \(\d+(?:\.\d+)?ms\)))", re.M)
ERROR_LINE = re.compile(r"\s*(?:error:|E\s|\w*(?:Error|Exception)\b)")
# what differs between two runs of one failure: dates and times, durations, addresses and temporary paths
VARYING = re.compile(r"\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?)?|\b\d\d:\d\d:\d\d(?:\.\d+)?"
                     r"|\b\d+(?:\.\d+)? ?(?:ms|s|seconds?)\b|\b0x[0-9a-fA-F]+|(?:/private)?/(?:var/folders|tmp)/[^\s'\":]+")
READER = "sonnet"  # the least capable model that reads a commit: no story is read by anything weaker
RISKY_FILES = ("cmd_land.py", "land_gate.py", "cmd_drain.py", "drain_io.py", "drain_story.py", "agent_loop.py", "log_action.py", "complete_story.py", "live_check.py", "claims.py", "story_state.py", "land_steps.py")  # landing, claims, gates and the loop itself
RISKY_FILES += ("validate.sh", "run-tests.sh", "smoke_runner.py", "validate_gates.py", "validated.py", "repo_checks.py", "quality_checks.py", "reference_check.py", "docs_check.py", "portability.py", "repo_name_guard.py")  # validation and gates
RISKY_FILES += ("build-hooks.py", "cmd_fleet.py", "cmd_install.py", "backlog_setup.py", "repo_repair.py", "claude_settings.py", "cmd_repo.py", "maintain.py")  # hook install
RISKY_FILES += ("run_lock.py", "failure_log.py", "maintain_state.py", "storage.py", "board_mirror.py", "batch_project.py")  # locks
RISKY_DIRS = ("core/hooks", "scripts/hooks")
RISKY_LIBS = tuple(f"scripts/lib/{n}.py" for n in ("policy", "main_checkout", "placement", "placement_gate", "repo_gates", "repo_state", "gh_budget", "gh_cost"))  # they decide what a guard allows
NAME_FILTER = ("Inside a long test file run only the tests that cover your change, by name with the test tool's name filter where it has one, "
               "and after a failure rerun only the tests it named. A filter that reports 0 tests proves nothing: run the whole covering file.")
SYSTEM = ("When you wait for a result, end your turn and never poll: "
          "every wait re-reads the whole context. "
          "Before you commit, run the test files that name a function you changed, found by grep, "
          "and fix any failure; never the whole suite, which the landing runs. "
          "Run affected unittest files together, in parallel, from the repo root: "
          f"`python3 {shlex.quote(smoke_runner.__file__)} . FILE...`. Other tests keep the repo's own command. " + NAME_FILTER + " "
          "Commit by explicit path and stop: the runner runs the repo's validation and lands the commit, so run neither. A refused call says why: "
          "change your approach and never look for a way around a gate. "
          "A scenario only a file outside the Files area can meet: edit it, name it "
          "and the scenario in your commit message. "
          "A check you cannot run in your session is no reason to stop and is never listed as `Not done:`: commit the work and name the check, since validation runs it. "
          "A fresh reader then reads your commit. End with one short summary of each scenario and the test or live command that proves it.")
VERDICT_FIRST = "Your verdict is the first line of your reply, with no progress note before it."
# The verdict a brief that asks for PASS is answered with: a field of the reply, so no rule over its prose can read findings as a pass.
VERDICT_SCHEMA = {"type": "object", "required": ["verdict"], "properties": {
    "verdict": {"enum": ["pass", "findings"], "description": "`pass` where the brief says to answer PASS, else `findings`."},
    "findings": {"type": "string", "description": "Each finding on its own line."},
    "unread": {"type": "string", "description": "When the diff is in a file: the files of it you did not read in full, comma separated, else `none`."}}}
READER_SYSTEM = ("You are a fresh reader of one story's commit. You check the story, the diff and the test output you are given, answer as the brief asks, "
                 "and change nothing. Read or search the worktree only to settle a point the diff alone cannot. "
                 "A passing run in the validation output proves a scenario whoever ran it. " + VERDICT_FIRST)
READER_TOOLS = "Read,Grep,Glob"  # read-only, so the reader can open the file a diff calls into
BUILD_TURNS = 30  # a builder's turns per round for an XS or S story
SIZE_TURNS = {"M": 45, "L": 60, "XL": 90}  # larger stories get room to finish a round
REWRITE_TURNS, REWRITE_TIMEOUT = 90, 2700  # a rewrite's turns per round and seconds per call, whatever its Size
READER_TURNS = 20  # room for the lookups and the answer on the first attempt, since a read stopped on the cap is paid for twice


NO_VALIDATION_FIX = "add scripts/validate.sh, or an npm validate or check script, and name it in the repo's CLAUDE.md."
NO_VALIDATION = f"The repo has no validation command to run. Fix: {NO_VALIDATION_FIX}"


TIMED_OUT = 124  # the exit validate_gates.py gives when a run passes its time budget, and the code a runner timeout gets here
# smoke_runner's lines for the test processes it holds, and for the tests it ran
PROCESSES = re.compile(r"^\s*Test processes at once: (\d+), set by (.+)$", re.M)
TESTS_RAN = re.compile(r"^\s*Ran (\d+) tests across", re.M)


QUIET: set[str] = set()  # the folders whose running validation gave up its turn, for its row
WENT_QUIET: set[str] = set()  # the folders whose validation went quiet, turn freed or not, until went_quiet reads it
TURN_MARK = "OLIVERCODE_VALIDATION_TURN"  # set in a validation's environment, so a validation started inside it takes no turn
TURN_PAUSE = 1  # seconds between a waiting run's tries
HOLD_NOTICE = 900  # seconds a validation waits for a turn before the owner queue is told
GROW_AFTER = 120  # seconds of room a waiting validation sees before the turn count rises by one
STEP_GAP = 60  # seconds after a drop in which no process drops the limits again: every process that sees one overload costs one step in all


def builders() -> int:
    """How many builders the drain holds at once on this computer."""
    return limit("maxBuilders")


def _tune(calm, say=print):
    """Move each limit one step from what the machine shows and return the state for the next call (None at first, False after a load drop, "hard" after a memory or budget one, else the time room began).
    shortcut: two runs writing the level at once may lose a step, upgrade when the limit drifts."""
    from lib import gh_budget
    from lib.health_machine import LOW, memory_pressure
    points = gh_budget.points_reading()
    spent = bool(points.get("limit")) and points["remaining"] / points["limit"] < 0.5
    loaded = "the load was above the core count"
    cores = os.cpu_count() or 1
    over = os.getloadavg()[0] > cores
    rows = processes() if over else []
    ease(rows, cores)
    hard = ("memory pressure was high" if (memory_pressure()[0] or 0) >= LOW
            else "the GitHub budget was under half" if spent else "")
    why = hard or (loaded if over and not any(own for *_, own in rows[:3]) else "")
    now = time.monotonic()
    grow = drop = False
    if not why and over and outside_load(rows) > cores:  # others' load: no room, no drop
        calm = False if calm is False or calm == "hard" else None  # a drop stays recorded
    elif not why:
        calm = now if calm == "hard" else calm or now
        if now - calm >= GROW_AFTER:
            grow, calm = True, now
    else:  # one step down for each overload; memory or budget still cuts after a load drop
        drop = calm != "hard" and (bool(hard) or calm is not False)
        calm = "hard" if hard or calm == "hard" else False
        if spent and drop:
            say("Not raised: the GitHub budget has under half its points left.", flush=True)
    state = saved_state.read(limits.state_file())
    stamp, last = time.time(), state.get("stepped")
    if drop and isinstance(last, (int, float)) and 0 <= stamp - last < STEP_GAP:
        drop = False  # another process stepped down for this overload
    if drop:
        state["stepped"] = stamp
    for name in limits.LIMITS:
        if is_fixed(name):
            continue
        level, reason = limit(name), (state.get(name) or {}).get("why", "")
        if grow and level < ceiling(name):
            level, reason = level + 1, "the machine having room"
        elif drop and (why != loaded or level > (pin_of(name) or 1)):
            level, reason = level - 1, why
        state[name] = {"start": limits.start_of(name), "level": max(1, level), "why": reason}
    with contextlib.suppress(OSError):
        saved_state.write(limits.state_file(), state)
    return calm


def low_cause() -> str:
    """Why the builder limit sits under its ceiling, as the last step recorded it, or "" when it is at the ceiling."""
    row = saved_state.read(limits.state_file()).get("maxBuilders")
    return str(row.get("why") or "") if isinstance(row, dict) and builders() < ceiling("maxBuilders") else ""


def _listed() -> list[tuple[int, str, float, str, bool]]:
    """(pid, name, CPU percent, story number or "", whether it is OliverCode's own) for each process, busiest first, or [] when ps fails.
    Own means it descends from this run or names a story worktree in its command or environment; the story is the nearest one its parents name."""
    from lib import placement, repo_state
    worktree = repo_state.story_worktree(re.escape((placement.main_checkout(OC_ROOT) or OC_ROOT).name))
    listed = process_table.listing("-Ao", "pid=,ppid=,pcpu=,comm=").splitlines()
    shown = process_table.listing("-E", "-ww", "-Ao", "pid=,command=").splitlines()
    rows = [r for r in (line.split(None, 3) for line in listed) if len(r) == 4]
    marked = {int(line.split(None, 1)[0]): m.group(1) for line in shown if (m := worktree.search(line))}
    parent = {int(r[0]): int(r[1]) for r in rows}
    def ours(pid):
        while pid > 1 and pid != os.getpid():
            pid = parent.get(pid, 0)
        return pid == os.getpid()
    def story(pid):
        while pid > 1 and pid not in marked:
            pid = parent.get(pid, 0)
        return marked.get(pid, "")
    found = [(int(r[0]), Path(r[3]).name, float(r[2]), story(int(r[0])), int(r[0]) in marked or ours(int(r[0]))) for r in rows]
    return sorted(found, key=lambda p: -p[2])


def processes() -> list[tuple[str, float, bool]]:
    """(name, CPU percent, whether it is OliverCode's own) for each process, busiest first, or [] when ps fails."""
    return [(name, cpu, own) for _, name, cpu, _, own in _listed()]


def _own_load(rows: list[tuple[str, float, bool]]) -> float:
    return sum(cpu for _, cpu, own in rows if own) / 100


def outside_load(rows: list[tuple[str, float, bool]]) -> float:
    """The 1-minute load less the CPU of OliverCode's own processes among rows, or all of it while those processes are lowered, so no builder starts."""
    return os.getloadavg()[0] - (0 if EASED else _own_load(rows))


def _describe(top: list[tuple[str, float, bool]]) -> str:
    names = ", ".join(f"{name} {cpu:.0f}%" for name, cpu, _ in top)
    return f"{names}; " + ("OliverCode's own processes are among them" if any(own for *_, own in top) else "OliverCode's own processes are not among them")


def busiest() -> str:
    """The three processes using the most CPU with their percentages, and whether OliverCode's own processes are among them, or "" when ps cannot be read."""
    top = processes()[:3]
    return _describe(top) if top else ""


EASE_LOAD = 1.5  # times the cores that the load must pass before the build's own processes are lowered
EASED: dict[int, str] = {}  # each process lowered, with its story, until the load is back within the cores


def _priority(pid: int, low: bool) -> None:
    """Move a process to the lowest priority, or back. Unlike a nice value, either way is open to the user who owns the process."""
    if sys.platform == "darwin":
        os.setpriority(os.PRIO_DARWIN_PROCESS, pid, os.PRIO_DARWIN_BG if low else 0)
    else:
        os.sched_setscheduler(pid, os.SCHED_IDLE if low else os.SCHED_OTHER, os.sched_param(0))


def ease(rows: list[tuple[str, float, bool]], cores: int) -> None:
    """While the load is above EASE_LOAD times the cores and OliverCode's own processes are the cause, lower the priority of each of them and log the
    stories and the busiest processes once. Once the load is within the cores, put every one back. `capacity` starts no builder while any is lowered."""
    load = os.getloadavg()[0]
    stories = lambda: sorted({story for story in EASED.values() if story}, key=int)
    if load <= cores and EASED:
        for pid in EASED:
            with contextlib.suppress(OSError):
                _priority(pid, False)
        append_run_log({"check": "load", "restored": len(EASED), "stories": stories(), "load": round(load, 2), "cores": cores, "at": failure_log.stamp()})
        EASED.clear()
    elif load > EASE_LOAD * cores and load - _own_load(rows) <= cores and any(own for *_, own in rows[:3]):
        first = not EASED
        for pid, _, _, story, own in _listed():
            if own and pid not in EASED and pid != os.getpid():
                with contextlib.suppress(OSError):
                    _priority(pid, True)
                    EASED[pid] = story
        if first and EASED:
            append_run_log({"check": "load", "eased": len(EASED), "stories": stories(), "busiest": _describe(rows[:3]), "load": round(load, 2), "cores": cores,
                            "at": failure_log.stamp()})


@contextlib.contextmanager
def turn(say=print):
    """Hold one of this computer's validation turns, a lock file in the OliverCode home, while the block runs; yields (seconds waited, the validation's environment, a release). The release gives the turn up early, as a quiet validation does, and does nothing when one turn is all there is.
    A run inside another validation, or with no home to write, takes none, and the system frees a turn when its holder dies."""
    held = began = calm = None
    told = False
    if TURN_MARK not in os.environ:
        try:
            folder = failure_log.home() / "validate-turns"
            folder.mkdir(parents=True, exist_ok=True)
            while not (held := next(filter(None, (smoke_runner.lock_slot(folder / f"turn-{n}") for n in range(limit("validationTurns")))), None)):
                if began is None:
                    began = time.monotonic()
                    load = f" The load is above the core count. Busiest: {busiest()}." if os.getloadavg()[0] > (os.cpu_count() or 1) else ""
                    say(f"Validation is waiting: every validation turn on this computer is held.{load}", flush=True)
                if not told and time.monotonic() - began >= HOLD_NOTICE:
                    told = True
                    rows, load, cores = processes(), os.getloadavg()[0], os.cpu_count() or 1
                    if outside_load(rows) <= cores:  # its own validations are most of it
                        why = "OliverCode's own validations make most of it, so nothing needs closing."
                    else:
                        top = ", ".join([f"{n} {c:.0f}%" for n, c, own in rows if not own][:3])
                        why = f"Close what you can of the busiest outside processes: {top}."
                    failure_log.record("owner-queue", f"drain Validation has waited 15 minutes for a turn. The load is {load:.1f} on {cores} cores. {why}")
                calm = _tune(calm, say)
                time.sleep(TURN_PAUSE)
        except OSError:
            pass

    def release() -> bool:
        if held and pin_of("validationTurns") != 1:
            held.close()
            return True
        return False

    try:
        yield 0.0 if began is None else time.monotonic() - began, {**os.environ, TURN_MARK: "1"}, release
    finally:
        if held:
            held.close()


HOLDER: contextvars.ContextVar[tuple[str, bool]] = contextvars.ContextVar("holder", default=("", False))


@contextlib.contextmanager
def holding(kind: str, fresh: bool = False):
    """Name the kind of holder (builder, drain or landing) of the validations started inside the block, and with `fresh` let none reuse a recorded pass."""
    token = HOLDER.set((kind, fresh))
    try:
        yield
    finally:
        HOLDER.reset(token)


def validate_code(cwd: str | Path, started=None, tests=()) -> tuple[int, str]:
    """(exit code, the end of its output, both streams merged as land logs them). A pass is recorded for the worktree's tree, so land never runs the same validation again.
    Given `tests`, only those files run, no pass is recorded and no turn is taken, so the run starts at once; a clean tree with a recorded pass takes no turn unless `holding` asked for a fresh one.
    The command runs sealed from the owner's sign-ins (model.sealed, #3684)."""
    holder, fresh = HOLDER.get()
    holder = holder or "session"
    command = validation_command(cwd)
    if command is None:
        return 1, NO_VALIDATION
    if tests:
        command = [sys.executable, smoke_runner.__file__, ".", *tests]
    elif not fresh and (tree := gitfiles.out(cwd, "rev-parse", "HEAD^{tree}").strip()) and validated.working_tree(Path(cwd)) == tree and (passed := validated.recorded_pass(tree)):
        shutil.rmtree(image_folder(cwd) or "", ignore_errors=True)  # no earlier run's images stay beside a pass that drew none
        print(f"Validation: tree {tree[:12]} already passed, so it takes no turn.", flush=True)  # a clean tree only, since a dirty one is not the committed tree
        return 0, passed.get("output") or f"This tree passed the full validation at {passed['time']}."
    with (contextlib.nullcontext((0.0, {**os.environ, TURN_MARK: "1"}, None)) if tests else turn()) as (waited, env, release):
        if waited and (story := _story_of(cwd)) in STAGE_START:
            STAGE_START[story] += waited  # the story's stage seconds, which a landing row reports, leave the wait out too
        began, before = time.monotonic(), _changed(cwd)
        if started:
            started()
        sealed_command, env = model.sealed(command, cwd, env)
        try:
            ran = run_scope.run(sealed_command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", timeout=VALIDATE_TIMEOUT, keep=str(image_folder(cwd) or "") or None,
                                 on_quiet=release and quiet_release(cwd, release))
        except subprocess.TimeoutExpired as exc:
            printed = exc.output if isinstance(exc.output, str) else ""
            stopped = stopped_tail(printed)
            if kept := output_file(cwd):
                kept.unlink(missing_ok=True)
            log_validation(cwd, waited, time.monotonic() - began, TIMED_OUT, stopped, printed, holder, len(kept_images(cwd)))
            return TIMED_OUT, stopped
        restore_rewritten(cwd, before)
        seconds, tail = time.monotonic() - began, gate_tail(ran.stdout)
        if not tests and (kept := output_file(cwd)):
            if ran.returncode == 0:
                kept.write_text(ran.stdout)
            else:
                kept.unlink(missing_ok=True)
        if ran.returncode == 0 and not tests:
            validated.record(Path(cwd), output=tail)
        log_validation(cwd, waited, seconds, ran.returncode, tail, ran.stdout, holder, len(kept_images(cwd)))
        return ran.returncode, tail


def image_folder(cwd: str | Path) -> Path | None:
    """Where the last validation's images are kept: the worktree's own git folder, so nothing is committed and the worktree stays clean; None outside a git folder."""
    git_dir = gitfiles.out(cwd, "rev-parse", "--absolute-git-dir").strip()
    return Path(git_dir) / IMAGE_DIR if git_dir else None


def output_file(cwd: str | Path) -> Path | None:
    folder = image_folder(cwd)
    return folder.with_name(OUTPUT_FILE) if folder else None


def kept_images(cwd: str | Path) -> list[Path]:
    folder = image_folder(cwd)
    return sorted(p for p in folder.rglob("*") if p.is_file()) if folder and folder.is_dir() else []


def images_note(cwd: str | Path) -> str:
    """The note that names the file of the passed validation's whole output and the kept images, or nothing when it left neither."""
    found, whole = kept_images(cwd), output_file(cwd)
    note = f"\n\nThe whole output of the passed validation is the file {whole}. Search it for the run that proves each scenario, since the lines above are only its end." if whole and whole.is_file() else ""
    if found:
        names = "\n".join(str(p) for p in found[:IMAGE_LIST])
        note += f"\n\nThe last validation drew {len(found)} image(s), kept in {image_folder(cwd)}. Read the ones you need with your file reader:\n{names}"
    return note


def _story_of(cwd: str | Path) -> str:
    """'story-N' for a worktree on branch story/N, else ''."""
    branch = re.fullmatch(r"story/(\d+)", gitfiles.out(cwd, "branch", "--show-current", timeout=10).strip())
    return f"story-{branch[1]}" if branch else ""


def _changed(cwd: str | Path) -> dict[str, str]:
    """Each tracked path `git status` lists, with its two status letters; an untracked path is left out."""
    found, fields = {}, iter(gitfiles.run(cwd, "status", "--porcelain", "-z").stdout.split("\0"))
    for field in fields:
        if field[:2] != "??" and len(field) > 3:
            found[field[3:]] = field[:2]
            if set(field[:2]) & {"R", "C"}:
                next(fields, None)  # a rename's old path is a field of its own
    return found


def restore_rewritten(cwd: str | Path, before: dict[str, str]) -> list[str]:
    """Restore each tracked file that a validation left modified or deleted and `_changed` did not list `before` it, nothing staged. The
    change is first saved as `git diff --binary` under the OliverCode home; when that copy fails nothing is restored. Returns what it restored."""
    rewrote = sorted(p for p, code in _changed(cwd).items() if p not in before and code in (" M", " D"))
    if not rewrote:
        return []
    try:
        patch = gitfiles.run(cwd, "diff", "--binary", "--", *rewrote).stdout
        folder = failure_log.home() / "validate-rewrites"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{datetime.now():%Y%m%d-%H%M%S-%f}.patch").write_text(patch)
    except OSError:
        return []
    gitfiles.run(cwd, "checkout", "--", *rewrote)
    return rewrote


def quiet_release(cwd: str | Path, release):
    """The `on_quiet` call of a validation: it names the run and gives up its turn, and the run keeps going."""
    def quiet() -> None:
        WENT_QUIET.add(str(cwd))
        if release():
            print(f"Validation of {origin_of(cwd) or cwd} story {_story_of(cwd) or '-'} gives up its turn: its processes used under {run_scope.QUIET_CPU} seconds of CPU in {run_scope.QUIET_AFTER} seconds.", flush=True)
            QUIET.add(str(cwd))
    return quiet


def log_validation(cwd: str | Path, waited: float, seconds: float, code: int, tail: str, output: str, holder="", images: int = 0) -> None:
    """Append the run-log row of one validation, with the kind of `holder` of its turn. A figure that cannot be read is left out, never written as zero. Its `check` key and its lack of
    `stage`, `round`, `review` and `repo` keep it out of what reads stories, runs and spend."""
    from lib import drain_io  # imported here because drain_io imports this module
    row = {"check": "validation", "at": failure_log.stamp(), "waited": int(waited), "seconds": int(seconds), "exit": code, "holder": holder or HOLDER.get()[0] or "session"}
    if story := _story_of(cwd):
        row["story"] = story
    if slug := STORY_SLUG.get(row.get("story", "")) or origin_of(cwd):
        row["slug"] = slug
    with contextlib.suppress(OSError):
        row["load"] = round(os.getloadavg()[0], 2)
    if (ran := TESTS_RAN.findall(output)) and int(ran[-1]):  # the runner's summary comes after any a failed module's output quotes
        row["tests"] = int(ran[-1])
    if first := PROCESSES.search(output):
        own = re.split(r"^--- .+ ---$", output[first.start():], maxsplit=1, flags=re.M)[0]  # a failed module's replayed output may quote the line
        row.update(processes=int(first[1]), processes_most=max(int(n) for n, _ in PROCESSES.findall(own)), processes_set_by=first[2])
    if images:
        row["images"] = images
    if str(cwd) in QUIET:
        QUIET.discard(str(cwd))
        row["quiet"] = True
    if code:
        row["failing_line"] = drain_io.failing_line(tail)[:300]
    append_run_log(row)


def validate(cwd: str | Path, started=None) -> tuple[bool, str]:
    """(passed, the end of its output). `started` is as in validate_code. Its holder is the builder unless a landing or the drain named it."""
    with holding(HOLDER.get()[0] or "builder", HOLDER.get()[1]):
        code, tail = validate_code(cwd, started)
    return code == 0, tail


class Tail(str):
    """The end of a failed gate's output, with the whole output as `whole` and its failure_key as `key`, since the cut can drop what tells two failures apart."""

    key: frozenset[str]
    whole: str


def gate_tail(output: str) -> Tail:
    """The last TAIL_LINES lines of a gate's output, behind the name and first error lines of each failing test above them: all a fix session sees of the failure."""
    lines = output.strip().splitlines()
    above, blocks = lines[:-TAIL_LINES], []
    for i, line in enumerate(above):
        if FAILED_TEST.match(line) and len(blocks) < FAILING_SHOWN:
            body = [] if line.startswith("FAILED ") else [x for x in lines[i + 1:i + 1 + FAILING_LINES] if x.strip("=- ")]
            blocks.append("\n".join([line, *body[:FAILING_LINES - 1]])[:FAILING_CHARS])
    last = "\n".join(lines[-TAIL_LINES:])[-TAIL_CHARS:]
    tail = Tail("\n".join(blocks) + "\n...\n" + last if blocks else last)
    tail.key, tail.whole = failure_key(output), output
    return tail


def stopped_tail(output: str) -> str:
    """The failure of a validation stopped at its time limit: the sentence, then the last lines it printed. The sentence alone is the key, so two stopped runs count as one failure."""
    sentence = f"Validation ran past {VALIDATE_TIMEOUT} seconds and was stopped."
    last = gate_tail(output) if output.strip() else ""
    tail = Tail(f"{sentence}\nIt had printed, last:\n{last}" if last else sentence)
    tail.key, tail.whole = failure_key(sentence), sentence
    return tail


def failed_blocks(output: str) -> list[list[str]]:
    blocks, cur = [], None
    for line in output.splitlines():
        if FAILED_TEST.match(line):
            blocks.append(cur := [line])
        elif cur is not None and not re.match(r"={10,}|Ran \d+ tests?", line):
            cur.append(line)
        else:
            cur = None
    return blocks


def comparable(lines) -> frozenset[str]:
    """Lines as two rounds' failures are compared: in no order, with timestamps and the rest of VARYING left out."""
    return frozenset(filter(None, (VARYING.sub("", line).strip() for line in lines)))


def failure_key(output: str) -> frozenset[str]:
    """What a failed validation is compared by: each failing test's name and error lines, else the last TAIL_LINES lines, progress and timing aside."""
    keys = []
    for first, *rest in failed_blocks(output):
        keys += [first := "".join(FAILED_TEST.match(first).groups(""))[:200]] + [f"{first}\n{x.strip()}" for x in rest if ERROR_LINE.match(x)]
    lines = [line for line in output.strip().splitlines() if not line.startswith((PROGRESS, "validate: gates took"))]
    return comparable(keys or lines[-TAIL_LINES:])


def tree_state(cwd: str | Path) -> tuple[str, str] | None:
    """(HEAD, the tree of the working files) of a worktree, which a round that commits or edits changes, or None when git cannot say."""
    if not (head := gitfiles.out(cwd, "rev-parse", "HEAD")):
        return None
    try:
        return head, validated.working_tree(Path(cwd))
    except (OSError, subprocess.CalledProcessError):
        return None


def branch_diff(cwd: str | Path, cut: bool = True, since: str = "") -> str:
    """The story's whole diff against origin's default branch, or only what came after the commit `since`, cut at DIFF_LIMIT characters with a
    marker that names the files it cut unless `cut` is False, or '' when git cannot give it."""
    span = f"{since}..HEAD" if since else f"origin/{gitfiles.default_branch(cwd)}...HEAD"
    ran = gitfiles.run(cwd, "diff", span)
    if ran.returncode != 0:
        return ""
    return cut_diff(ran.stdout) if cut else ran.stdout


def diff_parts(diff: str) -> list[tuple[str, int, int]]:
    """(b-side path, start, end) of each file's part of `diff`."""
    starts = [(m.start(), m.group(1)) for m in re.finditer(r"^diff --git a/\S+ b/(\S+)", diff, re.M)]
    ends = [start for start, _ in starts[1:]] + [len(diff)]
    return [(name, start, end) for (start, name), end in zip(starts, ends)]


def cut_diff(full: str) -> str:
    """The diff, or its first DIFF_LIMIT characters followed by the files the cut left unseen in full, so no reader passes a diff it did not see."""
    if len(full) <= DIFF_LIMIT:
        return full
    unseen = [name for name, start, end in diff_parts(full) if end > DIFF_LIMIT]  # the file the cut lands in is partly seen, so it is named too
    which = ", ".join(unseen) if unseen else "the rest of the diff"
    return f"{full[:DIFF_LIMIT]}\n[The diff was cut at {DIFF_LIMIT} characters. The reader did not see these files in full: {which}.]\n"


ADDED_TEST = re.compile(r"^\+\s*def (test_\w+)\(", re.M)
TEST_FILE = re.compile(r"(?:^|/)test_\w+\.py$")
TESTS_LINE = re.compile(r"^\W*Tests:.*$", re.M | re.I)


def added_tests(diff: str) -> list[str]:
    """The FILE::name of each `def test_` line `diff` adds under tests/ or a skill's test_*.py, in the order the diff holds them."""
    found = []
    for path, start, end in diff_parts(diff):
        if path.startswith("tests/") or TEST_FILE.search(path):
            found += [f"{path}::{name}" for name in ADDED_TEST.findall(diff[start:end])]
    return found


def new_tests_note(task: str, added: list[str]) -> str:
    """The reader's brief addition naming each new test function `added` holds, beside the story's own `Tests:` line, so the reader checks it against
    the test rule. '' when `added` is empty."""
    if not added:
        return ""
    tests_line = next(iter(TESTS_LINE.findall(task)), "Tests: (the story names none)").strip()
    return ("\n\nThe diff's new test functions:\n" + "\n".join(added) + f"\n{tests_line}\n"
            "Hold each one the test rule says belongs as an assertion or a table row in an existing test instead.")


PLACE_ASK = ("Your commit adds these test functions:\n{names}\n\nThe test rule: {rule}.\nFold each into an existing test as an assertion or a table row and commit by "
             "explicit path, or keep it and reply with one line naming the harm its failure would do. You are asked once.")


def place_tests(run, cwd: str, session: str, model_name: str, claude_session: str, why: str, tell, so_far: dict, turns: int, system: str, warn) -> dict:
    """The builder's one question about the diff's new test functions, asked in its own session before validation. Returns the loop's result, with 'done',
    when the call fails, else {'claude_session', 'tokens', 'summary', 'kept'}, where 'kept' is its reason when it kept a function, else ''."""
    names = "\n".join(added_tests(branch_diff(cwd, cut=False)))
    asked = build_attempt(run, PLACE_ASK.format(names=names, rule=standard.TESTS), cwd, session, model_name, claude_session, why, tell, so_far, turns, system, warn)
    if "done" in asked:
        return asked
    kept = added_tests(branch_diff(cwd, cut=False))
    return {**asked, "kept": f"\n\nThe builder was asked to place its new test functions and kept {', '.join(kept)}. Its reason: {asked['summary'].strip()[:500]}" if kept else ""}


def default_branch_config(cwd: str, key: str):
    """The value of `key` in docs/backlog-config.json as the default branch holds it, so a builder's own branch cannot change it, else None.
    A repo that keeps the file out of git has it only in the main checkout, which is read then, and never the worktree's copy."""
    shown = gitfiles.run(cwd, "show", f"origin/{gitfiles.default_branch(cwd)}:docs/backlog-config.json")
    text = shown.stdout if shown.returncode == 0 else None
    if text is None and gitfiles.run(cwd, "check-ignore", "-q", "docs/backlog-config.json").returncode == 0:
        main = local_config.main_checkout_config(cwd)
        try:
            text = main.read_text() if main else None
        except OSError:
            text = None
    try:
        return json.loads(text).get(key) if text else None
    except (ValueError, AttributeError):
        return None


def sandbox_check_command(cwd: str, story: str = "") -> list[str]:
    """The argv of the `sandboxCheck` key of docs/backlog-config.json as the default branch holds it, so a builder cannot change what it gets run, else [].
    A "{screens}" argument becomes the drawings the story's Screens line names, and [] when it names none."""
    command = default_branch_config(cwd, "sandboxCheck")
    try:
        argv = shlex.split(command) if isinstance(command, str) else []
    except ValueError:
        return []
    if "{screens}" not in argv:
        return argv
    from lib import intake  # local import: intake imports this module
    named = intake.screens(story)[1]["Screens"] or ""
    drawings = [] if intake.NO_SCREEN.match(named) else named.replace(",", " ").split()
    return [x for a in argv for x in (drawings if a == "{screens}" else [a])] if drawings else []


def sandbox_check(cwd: str, story: str = "") -> str:
    """'' when the named check passes, no key is named or it cannot start, else the end of its output, run sealed outside the builder's sandbox."""
    if not (argv := sandbox_check_command(cwd, story)):
        return ""
    sealed, env = model.sealed(argv, cwd)
    try:
        ran = subprocess.run(sealed, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", timeout=SANDBOX_CHECK_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"`{shlex.join(argv)}` ran past {SANDBOX_CHECK_TIMEOUT} seconds and was stopped."
    except OSError:
        return ""
    return "" if ran.returncode == 0 else f"`{shlex.join(argv)}` exited {ran.returncode}:\n{gate_tail(ran.stdout)}"


def story_and_diff(task: str, cwd: str | Path) -> str:
    """The story and diff sections of both fix briefs."""
    return f"The story:\n{task}\n\nThe diff so far:\n{branch_diff(cwd)}{images_note(cwd)}"


def fix_brief(task: str, cwd: str | Path, tail: str) -> str:
    """The brief of the one short fix session: the story, its diff and the end of the failing gate, and nothing from the builder's session."""
    return (f"The runner validated your story's commit and a gate failed. Fix what it reports and commit by explicit path, then stop: the runner validates and lands again.\n\n"
            f"{story_and_diff(task, cwd)}\n\nThe failing tests named above the end, then the last {TAIL_LINES} lines of the failing gate:\n{tail}")


def risky_paths(files) -> list[str]:
    """The paths that touch landing, claims, gates, hooks or what a guard allows: a file named in RISKY_FILES or RISKY_LIBS, or anything under RISKY_DIRS."""
    hits = []
    for path in files:
        name = path.rstrip("/")
        if name in RISKY_LIBS or name.rsplit("/", 1)[-1] in RISKY_FILES or any(name == d or name.startswith(d + "/") for d in RISKY_DIRS):
            hits.append(path)
    return hits


def changes_risky(cwd: str | Path) -> bool:
    """True when the branch's commits change a risky path, or git cannot say. A folder with no git has nothing to land."""
    if not (Path(cwd) / ".git").exists():
        return False
    ran = gitfiles.run(cwd, "diff", "--no-renames", "--name-only", "-z", f"origin/{gitfiles.default_branch(cwd)}...HEAD")
    return ran.returncode != 0 or bool(risky_paths(ran.stdout.split("\0")))


def review_mode(size: str, labels=(), files=(), priority: str = "", rewrite: bool = False) -> str:
    """The review lane: none for a story route starts on the smallest model, which validation and the commit gates cover, else full."""
    return "none" if route(size, labels, files, priority, rewrite)[0] == LADDER[0] else "full"


def route(size: str, labels=(), files=(), priority: str = "", rewrite: bool = False) -> tuple[str, str]:
    """(model, reason) a story starts on: a rewrite or a story labeled security, M or L takes the middle, design the largest, and XS or S the smallest unless its Files area touches a risky path.
    Priority never changes the route, and the reason names the rule."""
    names = {(l.get("name") if isinstance(l, dict) else l or "").lower() for l in labels or []}
    if rewrite:
        return LADDER[1], "a rewrite"
    if "design" in names:
        return LADDER[-1], "labeled design"
    if "security" in names:
        return LADDER[1], "labeled security"
    if size not in ("XS", "S"):
        return LADDER[1], f"size {size}"
    if risky := risky_paths(files):
        return LADDER[1], f"its Files area touches {', '.join(risky)}"
    return LADDER[0], f"size {size} with no risky path"


def escalate(model_name: str, failures: int) -> str:
    """One level up the ladder after a second failed validation, and the same model before that or when the name is not on the ladder."""
    if failures < 2 or model_name not in LADDER:
        return model_name
    return LADDER[min(LADDER.index(model_name) + 1, len(LADDER) - 1)]


def restart_model(session: str, base: str) -> str:
    """The model a story's next build starts on: one level above `base` when its last build reached RESTART_ROUND in the run log, else `base`.
    A build the reader failed on is left out, and an unreadable log gives `base`."""
    reached = before = 0
    slug = STORY_SLUG.get(session)  # rows of another repo's same-numbered story are left out
    for row in run_log_rows():
        if row.get("story") != session or (slug and row.get("slug", slug) != slug):
            continue
        if row.get("review") == "none":
            reached = before
        elif isinstance(row.get("round"), int):
            if row["round"] == 1 and not row.get("resumed"):  # a new build
                before, reached = reached, 1
            else:
                reached = max(reached, row["round"])
    return escalate(base, 2) if reached >= RESTART_ROUND else base


def reader_for(builder: str) -> str:
    """The model that reads a story's commit: the builder's own model when it is Sonnet or larger, else Sonnet, so a Haiku build is never read by a weaker reader."""
    return LADDER[max(LADDER.index(READER), LADDER.index(builder) if builder in LADDER else 0)]


REVIEW_BRIEF = ("You are a fresh reader. You get the story, the diff and the test output below, and you may read and search the worktree. Answer PASS on the first "
                "line when the diff meets the standard below. Otherwise list each finding on its own line with the file and what is wrong. " + VERDICT_FIRST + "\n\n"
                + standard.text("read") + "\n\nThe story:\n{task}\n\nThe diff:\n{diff}\n\nThe test output:\n{tail}")


REREAD_BRIEF = ("You are a fresh reader. A reader held this story with the findings below and a fix session committed since. You get those findings, the diff of "
                "the fix and the test output, and you may read and search the worktree. Answer PASS on the first line when each finding is fixed and the fix "
                "breaks nothing. Otherwise list each finding on its own line with the file and what is wrong. " + VERDICT_FIRST
                + "\n\nThe earlier findings:\n{earlier}\n\nThe fix's diff:\n{diff}\n\nThe test output:\n{tail}")


def review_brief(task: str, cwd: str | Path, finding: str) -> str:
    """The brief of the one fix session a reader's finding earns: the story, its diff and the finding, and nothing from the builder's session."""
    return ("You are a new session, not the story's builder. A fresh reader checked the story's commit and reports the findings below. Fix every finding "
            "in one commit by explicit path and stop: the runner validates and the reader reads the commit again.\n\n"
            f"{story_and_diff(task, cwd)}\n\nThe reader's finding:\n{finding}")


PLAN_ASK = ("This story is large, so plan it before any code is written. Read what you need, change nothing, and reply with a short plan: the commits in "
            "order, each on its own line starting `Commit 1:`, `Commit 2:` and so on, each of which passes the tests on its own, and the tests the story needs.\n\nThe story:\n{task}")
PLAN_BRIEF = ("You are a fresh reader. You get the story and the builder's plan below, before any code is written, and you may read and search the worktree. "
              "Answer PASS on the first line when the plan delivers every scenario, each commit it names passes the tests on its own and it names the tests "
              "the story needs. Otherwise list each finding on its own line. " + VERDICT_FIRST + "\n\nThe story:\n{task}\n\nThe plan:\n{tail}")


def verdict_line(text: str, answers: str) -> tuple[str, str]:
    """(the verdict line, the text after it) of a reader's reply, or ('', '') when it gives none. The verdict opens the first line, or is the whole
    second line after one line of progress note. `answers` is a regex of the verdicts, matched in lower case with each run of markdown and punctuation read as one space."""
    lines = text.strip().splitlines()
    for k, i in enumerate([i for i, line in enumerate(lines) if line.strip()][:2]):
        word = re.sub(r"[^a-z0-9#]+", " ", lines[i].lower()).strip()
        if (re.fullmatch if k else re.match)(rf"(?:{answers})\b", word):
            return word, "\n".join(lines[i + 1:]).strip()
    return "", ""


def story_say(say, session: str):
    """`say` with each line of a story's message starting `HH:MM:SS #N`, so builds side by side stay apart in one log. A session that is no story's is said as it is."""
    if not (story := re.fullmatch(r"story-(\d+)", session)):
        return say
    return lambda text: say("\n".join(f"{time.strftime('%H:%M:%S')} #{story[1]} {line}" for line in text.splitlines()))


def reset_time(said: str, now: float | None = None) -> int | None:
    """The epoch seconds a usage-limit message names as its reset, or None when it names none that can be read: an epoch after `|` that is
    after `now`, else the next moment after `now` that matches the time, or the date and time, after `resets`, in the zone in brackets."""
    now = time.time() if now is None else now
    if (epoch := RESET_EPOCH.search(said)) and int(epoch[1]) > now:  # a past epoch beside a clock time is stale
        return int(epoch[1])
    if not (found := RESET_AT.search(said)):
        return None
    hour, minute = int(found["hour"]), int(found["minute"] or 0)
    if found["half"]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if found["half"].lower() == "pm" else 0)
    elif found["minute"] is None:  # a bare number is no time
        return None
    try:
        today = datetime.fromtimestamp(now, ZoneInfo(found["zone"].strip()))
        at = today.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if not found["month"]:
            return int((at if at > today else at + timedelta(days=1)).timestamp())
        month = MONTHS.index(found["month"].lower()) + 1
        for year in [int(found["year"])] if found["year"] else [today.year, today.year + 1]:
            at = at.replace(year=year, month=month, day=int(found["day"]))
            if found["year"] or at > today:
                break
        return int(at.timestamp())
    except (KeyError, ValueError, OSError):  # an unknown zone raises KeyError, and a date no calendar holds ValueError
        return None


def usage_limit(reply: dict) -> dict:
    """{'usage_limit': True} for a failed reply that names a usage limit, with 'reset' in epoch seconds when it names one that can be read, else {}."""
    said = f"{reply.get('text') or ''}\n{reply.get('stderr') or ''}"
    if not reply.get("code") or not USAGE_LIMIT.search(said):
        return {}
    reset = reset_time(said)
    return {"usage_limit": True, **({} if reset is None else {"reset": reset})}


CHECK_LINE = re.compile(r"^\s*(?:Then|And)\b[^\n]*", re.M)  # a scenario's own Then and And lines, where its named checks live
NAMED_CHECK = re.compile(r"`((?:git grep|grep|wc -l|test)\b[^`]*)`")  # left out: a command outside this set stays with the reader
CHECK_TIMEOUT = 60  # seconds a story's named check gets before it counts as a failure
CHECK_FAIL = re.compile(r"^`([^`]+)` fails:")  # story_checks' own finding, read back in run_loop to count a repeating check by its command


ABSENCE = re.compile(r"\b(?:finds|prints) (?:no|nothing|none)\b", re.I)  # a Then line that expects a grep to find nothing; "never" or "without" elsewhere in the line does not count
PRINTED = re.compile(r"(?<!code )(?<!status )\b(?:prints|is) (\d+)\b")  # a stated printed value, such as "prints 29"; "prints 0" is also a stated zero count


def named_checks(task: str) -> list[tuple[str, int | None, str | None]]:
    """(command, wanted exit code, wanted printed value) for the backticked `git grep`, `grep`, `wc -l` or `test` commands a story's Then or And lines name, each once, in order.
    The code is 0 for `test` or a grep expecting a match, 1 for a grep expecting none, else None; the value is the number a line states with "prints N" or "is N", else None."""
    found: dict[str, tuple[int | None, str | None]] = {}
    for line in CHECK_LINE.findall(task):
        for command in NAMED_CHECK.findall(line):
            if command in found:
                continue
            rest = NAMED_CHECK.sub("", line)
            stated = PRINTED.search(rest)
            value = stated.group(1) if stated and (" -c " in command or command.startswith("wc -l")) else None
            code = (0 if command.startswith("test ") else
                   (1 if ABSENCE.search(rest) or value == "0" else 0) if command.startswith(("grep", "git grep")) else None)
            found[command] = (code, value)
    return [(command, code, value) for command, (code, value) in found.items()]


GREP_SHORT = frozenset("aceEFfGHhIiLlmnPpqrvwWzABC0123456789")  # no O: it opens a pager
GREP_LONG = frozenset(f"--{n}" for n in ("count", "files-with-matches", "files-without-match", "line-number", "ignore-case", "invert-match", "word-regexp", "fixed-strings",
                                         "extended-regexp", "basic-regexp", "perl-regexp", "no-index", "cached", "untracked", "quiet", "null", "full-name", "max-depth",
                                         "recursive", "no-recursive", "text", "no-color", "heading", "show-function", "function-context", "and", "or", "not", "all-match", "e"))


def _grep_option_ok(word: str) -> bool:
    """Whether `word`, a git grep option, is one of the known options that run no program."""
    if word.startswith("--"):
        return word.split("=", 1)[0] in GREP_LONG
    return word == "-" or set(word[1:]) <= GREP_SHORT


def plain_argv(command: str) -> list[str] | None:
    """The words of `command`, or None when it holds a shell operator or a substitution, which nothing here runs."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return None
    if "$(" in command or any(set(w) <= set(lexer.punctuation_chars) for w in words):
        return None
    if words[:1] == ["git"] and not (words[1:2] == ["grep"] and all(_grep_option_ok(w) for w in words[2:][:words[2:].index("--") if "--" in words[2:] else None] if w.startswith("-"))):
        return None  # a git grep option outside the known set (-O opens a pager, which runs a program) is not run; words after -- are paths
    return words


def run_named_checks(cwd: str | Path, checks: list[tuple[str, int | None, str | None]]) -> list[tuple[str, int | None, int | None, str]]:
    """(command, wanted code, exit code, output) for each of `checks` run without a shell, sealed from the owner's sign-ins, in `cwd`; a command with a shell operator or substitution is not run and is left to the reader.
    A command past CHECK_TIMEOUT has no code and the timeout's own message."""
    results = []
    for command, want, _ in checks:
        argv = plain_argv(command)
        if argv is None:
            results.append((command, None, None, "not run: it holds a shell operator, a substitution or a git option that runs a program"))
            continue
        try:
            sealed, env = model.sealed(argv, cwd)
            ran = subprocess.run(sealed, cwd=str(cwd), env=env, capture_output=True, text=True, timeout=CHECK_TIMEOUT)
            results.append((command, want, ran.returncode, (ran.stdout + ran.stderr).strip()))
        except (subprocess.SubprocessError, OSError) as exc:
            results.append((command, want, None, str(exc)))
    return results


def story_checks(task: str, cwd: str | Path) -> tuple[str, str]:
    """(finding, listing) from running the story's named checks in `cwd`: the finding names the first check whose exit code or last output line is not the one wanted, else ''.
    The listing shows each check's result for a reader, and is '' when the story names none."""
    checks = named_checks(task)
    wanted_output = {command: value for command, _, value in checks}
    ran = run_named_checks(cwd, checks)
    for command, want, code, output in ran:
        if want is not None and code != want:
            return f"`{command}` fails:\n{(output or f'exited {code}')[:2000]}", ""
        stated = wanted_output.get(command)
        last = (output or "").strip().splitlines()[-1] if output else ""
        if command.startswith("wc ") and last:
            last = last.split()[0]  # wc prints the count first, then the file name
        elif " -c " in command:
            last = last.rsplit(":", 1)[-1]  # git grep -c prints file:count
        if stated is not None and last != stated:
            return f"`{command}` fails:\nprints {last or 'nothing'}, the story says {stated}", ""
    return "", "\n\nThe story's named checks:\n" + "\n".join(
        f"`{c}` exits {code}, which is what the story wants; the runner already ran it." if want is not None
        else f"`{c}` is evidence only, exit {code}:\n{output[:500]}" for c, want, code, output in ran) if ran else ""


DATA_FILE = re.compile(r"\.(?:json|jsonl|csv|tsv)$", re.I)  # left unread, these hold nothing; left out: HTML, which can be authored code


def diff_files(diff: str) -> set[str]:
    """The b-side path of every file `diff` touches."""
    return {name for name, _, _ in diff_parts(diff)}


def excused_unread(left: str, full: str) -> bool:
    """Whether every file the reader names in `left` (comma separated) is a .json, .jsonl, .csv or .tsv file that is in the diff `full`, outside a dot folder
    or a hooks folder and not package.json: such a file holds nothing unread, so a reader naming only these still passes."""
    names = [n.strip() for n in left.split(",") if n.strip()]
    if not names:
        return False
    present = diff_files(full)
    return all(name in present and DATA_FILE.search(name) and not name.endswith("package.json")
               and not any(part.startswith(".") or part == "hooks" for part in Path(name).parts) for name in names)


def _run_cli(prompt: str, cwd: str, session: str = "", **kw) -> dict:  # the default `run` seam: `session` names the call for an injected fake, and model.run_cli takes no label
    return model.run_cli(prompt, cwd, **kw)


def review(task: str, cwd: str | Path, session: str, tail: str, run=None, say=print, model_name: str = READER,
           attempts: int = 2, brief: str = REVIEW_BRIEF, since: str = "", earlier: str = "", undone: str = "", listing: str | None = None) -> dict:
    """One fresh headless reader on the diff, the story and the test output; a brief that asks it to "Answer PASS" is answered in VERDICT_SCHEMA and only its `pass` passes.
    Returns {'verdict': 'pass' | 'findings' | 'none', 'text': str} and logs a row per attempt; a failing named check holds the story as a finding with no reader, and a second failed read gives 'none' so nothing is pushed."""
    run, tell = run or _run_cli, story_say(say, session)
    kind = "read" if brief in (REVIEW_BRIEF, REREAD_BRIEF) else "overhead"  # any other question is the drain's own, not a read of the story's commit
    if kind == "read":
        if listing is None:
            text, listing = story_checks(task, cwd)
            if text:
                log_review(session, "findings", text)
                tell(f"Review: a named check failed before the reader started. {text[:300]}")
                return {"verdict": "findings", "text": text}
        tail += listing
    full = branch_diff(cwd, cut=False, since=since) if "{diff}" in brief else ""
    if undone:
        tail += f"\n\nThe builder's report says this is not done:\n{undone}"
    if brief == REVIEW_BRIEF:
        tail += new_tests_note(task, added_tests(full))
    if brief in (REVIEW_BRIEF, REREAD_BRIEF):
        tail += images_note(cwd)
    # the uncut diff is hashed, so a change past the cut is read again, with the repo, since two repos reuse a story number
    key = hashlib.sha256(f"{STORY_SLUG.get(session, '')}\n{full}".encode()).hexdigest() if full else ""
    if key and not undone and passed_before(session, key):
        log_review(session, "pass", "", diff=key, reused=True)
        tell("Review: pass, reused from an earlier read of the same diff.")
        return {"verdict": "pass", "text": "PASS"}
    schema = VERDICT_SCHEMA if "Answer PASS" in brief else None
    big = bool(schema) and len(full) > DIFF_LIMIT  # too large to read whole: the reader gets it as a file to read in parts, and a file it leaves unread holds the story (#3655)
    failure, turns = "", READER_TURNS * 2 if len(full) > DIFF_LIMIT else READER_TURNS  # a long diff takes longer to check
    limit: dict = {}
    with tempfile.TemporaryDirectory() as folder:
        shown = full
        if big:
            path = Path(folder) / "story.diff"
            path.write_text(full)
            shown = (f"[The diff is {len(full)} characters, too large to read at once. It is the file {path}. Read it in parts with Read's offset and limit until every file of it is read, "
                     "and name in `unread` each file you did not read in full, or `none`. A .json, .jsonl, .csv or .tsv data file needs no full read.]")
        prompt = brief.format(task=task, diff=shown, tail=tail, earlier=earlier)
        for attempt in range(1, attempts + 1):
            began = time.time()
            try:
                reply = run(prompt, str(cwd), allowed_tools=READER_TOOLS, max_turns=turns, session=f"{session}-review", system=READER_SYSTEM, model=model_name, schema=schema)
            except model.ModelStopped:  # no verdict and no failure: the caller ends the loop as stopped
                raise
            except (model.ModelError, OSError, subprocess.SubprocessError) as exc:
                failure = str(exc)
                reply = timed_out(exc, began) if isinstance(exc, model.ModelTimeout) else {"stderr": failure}
            else:
                text, answer = (reply.get("text") or "").strip(), reply.get("structured") or {}
                if reply.get("code", 0) == 0 and (text or answer):
                    verdict = "pass" if answer.get("verdict") == "pass" else "findings"
                    # never empty: the loop knows a second findings verdict by the first one's text
                    text = str(answer.get("findings") or "").strip() or text or f"The reader answered {verdict} and listed nothing."
                    left = str(answer.get("unread") or "").strip()
                    if big and left.lower() not in ("none", "n/a") and not excused_unread(left, full):  # a missing answer counts as unread
                        verdict, text = "findings", f"The diff was too large to read at once and the reader left unread: {left or 'it did not say what it read'}.\n{text if answer.get('verdict') != 'pass' else ''}".strip()
                    log_round(f"{session}-review", attempt, model_name, reply, kind=kind)
                    log_review(session, verdict, text, **({"diff": key} if key else {}))
                    tell(f"Review: {verdict}." + ("" if verdict == "pass" else f" {text[:300]}"))
                    return {"verdict": verdict, "text": text}
                failure = exit_reason(reply, attempt, unit="attempt") if reply.get("code", 0) != 0 else "The reader replied with nothing."
            if reply.get("stop") == "max_turns":
                turns *= 2
            log_round(f"{session}-review", attempt, model_name, reply, reader_failed=True, kind=kind)
            tell(f"Review: no verdict on attempt {attempt}. {failure}")
            if limit := usage_limit(reply):  # a second attempt would hit the same limit
                break
    log_review(session, "none", failure)
    return {"verdict": "none", "text": failure, **limit}


_LOGGED: dict = {"key": None, "totals": {}}  # the run log's files' size and time -> (story, slug or None) -> dollars, so one read serves every story asked while the log is unchanged


def _log_totals() -> dict:
    key = []
    for name in ("run-log.jsonl.1", "run-log.jsonl"):
        try:
            st = (failure_log.home() / name).stat()
            key.append((st.st_mtime_ns, st.st_size))
        except OSError:
            key.append(None)
    key = (str(failure_log.home()), *key)
    if _LOGGED["key"] != key:
        totals: dict = {}
        for row in run_log_rows():
            if not (row.get("reader_failed") or row.get("audit")):  # as in SPEND
                k = (row.get("story"), row.get("slug"))
                totals[k] = totals.get(k, 0.0) + float(row.get("cost_usd") or 0)
        _LOGGED.update(key=key, totals=totals)
    return _LOGGED["totals"]


def logged_spend(story: str, slug: str) -> float:
    """Dollars the run log's cost rows hold for a story of repo `slug`, reader reviews included, so its spend toward BACKSTOP survives a new drain.
    shortcut: a row that names no repo counts for every repo, and a row older than the log's one backup is not read; upgrade when a story is capped by either."""
    totals = _log_totals()
    return sum(totals.get((name, s), 0.0) for name in (story, f"{story}-review") for s in (slug, None))


def capped(n: int, slug: str) -> bool:
    """True when story `n` of repo `slug` has logged spend at or above BACKSTOP, so neither a drain nor a run starts it again."""
    return logged_spend(f"story-{n}", slug) >= BACKSTOP


def log_review(story: str, verdict: str, text: str, **extra) -> None:
    """Append the reader's pass or findings for a story to the run log, with `extra` such as the hash of the diff it read. A log that cannot be written never stops a loop."""
    append_run_log({"story": story, "review": verdict, "findings": "" if verdict == "pass" else text[:2000],
                    "at": failure_log.stamp(), **extra})


def passed_before(story: str, key: str) -> bool:
    """True when the run log's last verdict for a story on the diff hashed as `key` is a PASS, so a findings verdict is never reused."""
    last = ""
    for row in run_log_rows():
        if row.get("story") == story and row.get("diff") == key:
            last = row.get("review")
    return last == "pass"


def timed_out(exc: model.ModelTimeout, began: float) -> dict:
    """The reply of a run stopped at its time limit. The CLI printed no usage, so it is summed from the session's transcript, from BEGAN to now, which leaves
    a resumed session's other runs out. 'usage_unknown' marks a run whose transcript gives no assistant message to sum."""
    path = usage_sessions.transcript(exc.session_id)
    used = usage_sessions.usage_between(path, began, time.time()) if path else {}
    return {"session_id": exc.session_id, "stop": "timeout", "stderr": str(exc), "usage": used, "usage_unknown": not used.get("model"), **test_time(path, began)}


TEST_SHARE = 1 / 3  # a round whose test commands took this share of its active time, or more, is announced


def test_time(path, began: float) -> dict:
    """The `test_seconds` and `active_seconds` of a round's transcript from BEGAN to now, or {} when it cannot be read."""
    found = usage_sessions.test_seconds(path, began, time.time()) if path else None
    return dict(zip(("test_seconds", "active_seconds"), found)) if found else {}


def tell_slow_tests(reply: dict, session: str, n: int, tell) -> None:
    """Tell, through TELL, when a round's test commands took TEST_SHARE of its active time or more."""
    test, active = reply.get("test_seconds", 0), reply.get("active_seconds", 0)
    if active and test / active >= TEST_SHARE:
        tell(f"Round {n} of {session}: test commands took {test} of {active} active seconds ({test * 100 // active} percent). Run one group alone.")


def log_round(story: str, n: int, model_name: str, reply: dict, why: str = "", reader_failed: bool = False,
              kind: str = "overhead", audit: bool = False) -> None:
    """Append one JSON line for a model call to the run log in the OliverCode home folder: the CLI's own usage, cost, stop reason and write time.
    An `audit` row is an audit reader's: the run's limit counts its cost, and no story's own limit does. A log that cannot be written never stops a loop."""
    usage = reply.get("usage") or {}
    row = {"story": story, "round": n, "kind": kind, "model": model_name, "input": usage.get("input", 0), "output": usage.get("output", 0),
           "cache_read": usage.get("cache_read", 0), "cache_write": usage.get("cache_write", 0), "cost_usd": reply.get("cost_usd"),
           "stop": reply.get("stop", ""), "stderr_tail": reply.get("stderr", ""), "resumed": bool(reply.get("resumed")),
           "at": failure_log.stamp()}  # when the row was written, so a stall shows as no newer row
    if reply.get("session_id"):
        row["session"] = reply["session_id"]
    if STORY_SIZE.get(story):
        row["size"] = STORY_SIZE[story]
    owner = story.removesuffix("-review")
    if STORY_SLUG.get(owner):
        row["slug"] = STORY_SLUG[owner]  # which repo's story this cost is, since two repos reuse a number
    if reader_failed:
        row["reader_failed"] = True  # its cost is logged and never counts toward BACKSTOP
    elif audit:
        row["audit"] = True  # as reader_failed, for the story's own limit
    else:
        SPEND[owner] = SPEND.get(owner, 0.0) + float(reply.get("cost_usd") or 0)
    if reply.get("usage_unknown"):
        row["usage_unknown"] = True  # its 0 tokens are a gap, not a count
    for key in ("test_seconds", "active_seconds"):
        if key in reply:
            row[key] = reply[key]
    if why:
        row["route"] = why  # the rule that chose the model the build started on
    append_run_log(row)


STORY_SIZE: dict[str, str] = {}  # story -> its board Size, set when the drain claims it, so every later row carries it
STORY_SLUG: dict[str, str] = {}  # story -> its repo's 'owner/name', set when the drain claims it, so every cost row names it
SPEND: dict[str, float] = {}  # story -> dollars its rounds and reader reviews have cost: read from the run log at each claim, then added to by every round
STAGE_START: dict[str, float] = {}  # story -> when its current stage began, so each row says how long the stage before it took


def log_stage(story: str, repo: str, stage: str, started_at: float | None = None, reason: str = "", **extra) -> None:
    """Append one stage row to the run log: claimed, building, validating, queued, landing, landed, stopped or run-end (a drain's last row, with `extra` counts).
    `at` is when the stage began and `seconds` how long the stage before it took, counted from `started_at`."""
    now = time.time()
    began = now if stage == "claimed" else (started_at if started_at is not None else STAGE_START.get(story, now))
    STAGE_START[story] = now
    row = {"story": story, "repo": repo, "stage": stage, "at": failure_log.stamp(now),
           "seconds": int(max(0, now - began))}
    if reason:
        row["reason"] = reason[:300]
    if STORY_SIZE.get(story):
        row["size"] = STORY_SIZE[story]
    if STORY_SLUG.get(story):
        row["slug"] = STORY_SLUG[story]  # which repo's story moved, since two repos reuse a number
    row.update(extra)
    append_run_log(row)


def exit_reason(reply: dict, n: int, resumes: int = 0, unit: str = "round") -> str:
    """Why a round or a reader attempt ended in a non-zero exit, with the CLI's own stop reason and the tail of its stderr, so the run log and the story comment can be diagnosed."""
    why = f"claude exited {reply['code']} in {unit} {n}"
    if reply.get("stop"):
        why += f", stop reason {reply['stop']}"
    if resumes:
        why += f" after {resumes} resume{'' if resumes == 1 else 's'}"
    why += "."
    tail = (reply.get("stderr") or "").strip()
    return why + (f" stderr: {tail[-300:]}" if tail else "")


def build_attempt(run, prompt: str, cwd: str, session: str, model_name: str, claude_session: str,
                  why: str, tell, so_far: dict, turns: int = BUILD_TURNS,
                  system: str = SYSTEM, warn=None) -> dict:
    """One round's builder call, resumed in the same session up to RESUME_LIMIT times when it stops on a turn cap or a timeout.
    The story's second timeout calls `warn()`, its third returns 'stuck' with 'timed_out' and no resume, and a failed call returns the loop's result with 'done'."""
    n, tokens, summary = so_far["rounds"], so_far["tokens"], so_far["summary"]
    resumes, earlier = 0, 0.0  # `earlier` is the session's cost total at its last stopped row

    def failed(reason: str, rounds: int = n, **extra) -> dict:
        return {"done": False, **extra, "reason": reason,
                "rounds": rounds, "tokens": tokens, "summary": summary}

    while True:
        began = time.time()
        try:
            reply = run(prompt, cwd, max_turns=turns, session=session, system=system,
                        model=model_name, resume=claude_session)
        except model.ModelTimeout as exc:  # the session survives a timeout, so it is resumed
            stopped = {**timed_out(exc, began), "resumed": resumes > 0}
            log_round(session, n, model_name, stopped, why=why, kind="build")
            tell_slow_tests(stopped, session, n, tell)
            TIMEOUTS[session] = timeouts = TIMEOUTS.get(session, 0) + 1
            if timeouts >= TIMEOUT_LIMIT:
                return failed(f"{exc} It has run past the limit {timeouts} times in this run, so the story stops.", stuck=True, timed_out=True)
            if timeouts == TIMEOUT_LIMIT - 1 and warn:
                warn()
            if resumes == RESUME_LIMIT or not exc.session_id:
                again = f" It was resumed {resumes} times and ran past the limit again."
                return failed(f"{exc}{again if resumes else ''}")
            tell(f"Round {n}: {exc} Resuming the same session.")
            claude_session, resumes = exc.session_id, resumes + 1
            prompt = CONTINUE.format(why="it ran past the time limit")
            continue
        except model.ModelStopped as exc:
            return failed(str(exc), stopped=True)
        except (model.ModelError, OSError, subprocess.SubprocessError) as exc:
            return failed(str(exc), rounds=max(n - 1, 0))
        reply = {**reply, "resumed": resumes > 0, **test_time(usage_sessions.transcript(reply.get("session_id") or claude_session), began)}
        total = reply.get("cost_usd") or 0.0
        if total > 0 and total >= earlier:  # a resumed session reports its total, earlier rows too
            reply["cost_usd"] = total - earlier
        tokens += reply["tokens"]
        claude_session = reply["session_id"] or claude_session
        log_round(session, n, model_name, reply, why=why, kind="build")
        tell_slow_tests(reply, session, n, tell)
        summary = reply["text"]
        tell(f"Round {n}: {summary.strip()[:300]}")
        if limit := usage_limit(reply):  # a restart would hit the same limit
            return failed(f"{USAGE_LIMIT_REASON}: {exit_reason(reply, n, resumes)}", **limit)
        if reply["code"] == 0:
            return {"claude_session": claude_session, "tokens": tokens, "summary": summary}
        if reply.get("stop") not in RESUMABLE or resumes == RESUME_LIMIT or not claude_session:
            return failed(exit_reason(reply, n, resumes), max_turns=reply.get("stop") == "max_turns")
        tell(f"Round {n}: claude stopped on {reply['stop']}. Resuming the same session.")
        prompt = CONTINUE.format(why=f"the CLI stopped on {reply['stop']}")
        earlier, resumes = total, resumes + 1


def after_pass(task: str, cwd: str, session: str, tail: str, run, say, model_name: str,
               review_mode: str, ahead: str, gate, first_finding: str, so_far: dict, held_at: str = "",
               returns: int = 0) -> dict:
    """What follows a passed validation: no reader for a routine story unless a risky path calls for one, else a fresh reader of the commits.
    Returns the loop's result with 'done', or {'finding'} when a fix session is due."""
    finding, listing = story_checks(task, cwd)  # the story's own checks hold any story, with no model call and before a reader; the reader is handed the listing
    if finding:
        log_review(session, "findings", finding)
        say(f"Review: a named check failed before the reader started. {finding[:300]}")
        return {"finding": finding, "check": True}
    if review_mode == "none" and not changes_risky(cwd):
        return {"done": True, "reason": "The repo's validation passes; routine story review is "
                                        "covered by validation and commit gates.", **so_far}
    # the commit count, not an empty branch_diff: commits that cancel out would still land,
    # so they are read, as is a count git cannot give
    if ahead == "0":  # done: the drain's landing step decides
        return {"done": True, "reason": "The repo's validation passes, and there is no commit on "
                                        "the branch to read.", **so_far}
    if gate and (refused := gate(cwd)):  # the free check runs before the paid one
        return {"done": False, "refused": refused, "reason": refused, **so_far}
    # the reader has no git, and a quoted sweep row lives in a commit message
    messages = gitfiles.out(cwd, "log", "--format=%B",
                            f"origin/{gitfiles.default_branch(cwd)}..HEAD").strip()
    # a held commit a rebase replaced is no longer in HEAD's history, so the read is a whole one
    held = held_at and gitfiles.run(cwd, "merge-base", "--is-ancestor", held_at, "HEAD").returncode == 0
    again = {"brief": REREAD_BRIEF, "since": held_at, "earlier": first_finding} if first_finding and held else {}
    verdict = review(task, cwd, session, f"{tail}\n\nThe commit messages:\n{messages}",
                     run=run, say=say, model_name=reader_for(model_name), listing=listing, **again)
    if verdict.get("usage_limit"):  # ahead of the reader's failure, so the story counts none
        return {"done": False, **{k: verdict[k] for k in ("usage_limit", "reset") if k in verdict},
                "reason": f"{USAGE_LIMIT_REASON}, so nothing is pushed and the branch is kept in "
                          f"{cwd}: {verdict['text']}", **so_far}
    if verdict["verdict"] == "none":  # the reader failed twice: nothing lands, and it is no finding
        return {"done": False, "reader_failed": verdict["text"],
                "reason": f"The reader failed, so nothing is pushed: {verdict['text']}", **so_far}
    if verdict["verdict"] != "findings":
        return {"done": True, "reason": "The repo's validation passes.", **so_far}
    if returns + 1 >= SPLIT_RETURNS:  # readers reword every time, so the SPLIT_RETURNS'th findings verdict holds regardless of its wording
        return {"done": False, "stuck": True, "split": True, "held": verdict["text"], "earlier": first_finding,
                "reason": "Split: the fresh reader returned findings a second time, so nothing is "
                          f"pushed: {verdict['text'][:300]}", **so_far}
    return {"finding": verdict["text"]}


def planned_before(session: str) -> bool:
    """True when the run log holds a checked plan for this repo's story, so a later build starts no second plan."""
    slug = STORY_SLUG.get(session)
    return any(row.get("planned") and row.get("story") == session and (not slug or row.get("slug", slug) == slug) for row in run_log_rows())


def plan_first(task: str, cwd: str, session: str, run, say, tell, model_name: str, why: str, turns: int, system: str, post, warn=None) -> dict:
    """The plan step of an L or XL story, logged as round 0: the builder's model plans with read-only tools, `post` publishes the plan and a fresh reader checks it.
    Returns the loop's result with 'done' when either call fails, else {'prompt', 'tokens'} for the first build round."""
    so_far = {"rounds": 0, "tokens": 0, "summary": ""}
    planned = build_attempt(functools.partial(run, allowed_tools=READER_TOOLS), PLAN_ASK.format(task=task), cwd, session, model_name, "", why,
                            tell, so_far, turns, system, warn)
    if "done" in planned:
        return planned
    plan = planned["summary"]
    if post:
        post(f"Plan before building:\n\n{plan}")
    verdict = review(task, cwd, session, plan, run=run, say=say, model_name=reader_for(model_name), brief=PLAN_BRIEF)
    if verdict["verdict"] == "none":  # an unchecked plan builds nothing
        failed = ({k: verdict[k] for k in ("usage_limit", "reset") if k in verdict} if verdict.get("usage_limit")
                  else {"reader_failed": verdict["text"]})
        why_not = USAGE_LIMIT_REASON if verdict.get("usage_limit") else "The reader failed"
        return {"done": False, **failed, **so_far, "tokens": planned["tokens"],
                "reason": f"{why_not}, so the plan is unchecked and no code is written: {verdict['text']}"}
    prompt = f"{task}\n\nYour plan:\n{plan}"
    if verdict["verdict"] == "findings":
        findings = f"A fresh reader checked the plan against the story. Correct the plan for these findings before you write code:\n{verdict['text']}"
        prompt += f"\n\n{findings}"
        if post:
            post(findings)
    append_run_log({"story": session, "planned": True, "at": failure_log.stamp(),
                    **({"slug": STORY_SLUG[session]} if STORY_SLUG.get(session) else {})})
    return {"prompt": prompt, "tokens": planned["tokens"], "commits": max(map(int, re.findall(r"(?m)^\W*Commit (\d+)\b", plan)), default=0)}


def halted(n: int, tokens: int, summary: str) -> dict:
    return {"done": False, "stopped": True, "reason": "The story was closed or moved, so no further round starts.", "rounds": n, "tokens": tokens, "summary": summary}


def run_loop(task: str, cwd: str | Path, session: str, model_name: str = "",  # shortcut: "" stays for tests that stub the CLI, make it required when they pass a model
             run=None, check=None, say=print, why: str = "", review_mode: str = "full", repo: str = "", gate=None, rewrite: bool = False, post=None, warn=None, stop=None) -> dict:
    """{'done': bool, 'reason': str, 'rounds': int, 'tokens': int, 'summary': str}, plus 'stuck', 'capped', 'split', 'reader_failed', 'check_repeats', 'refused', 'usage_limit' or 'stopped' for the way a loop ends without a pass; nothing is pushed then.
    `review_mode` `full` sends every commit to a fresh reader and `none` only those that change a risky path, `gate(cwd)` runs before the reader, and `stop` ends the call in flight."""
    run, check, tell = run or _run_cli, check or (validate), story_say(say, session)
    if stop:
        run = functools.partial(run, stop=stop)
    size = re.search(r"\bSize: (XS|S|M|L|XL)\b", task)  # a larger story gets more turns a round
    turns = SIZE_TURNS.get(size.group(1) if size else "", BUILD_TURNS)
    if rewrite:
        turns, run = REWRITE_TURNS, functools.partial(run, timeout=REWRITE_TIMEOUT)
    system = f"{SYSTEM}\n\n{standard.text('build', cwd)}"
    cwd, prompt, claude_session, tokens, summary = str(cwd), task, "", 0, ""
    checked = validation_command(cwd) is not None
    start, failures, last, n = model_name, 0, None, 0  # `last` is the failure_key of the previous round's failed validation
    first_finding = held_at = ""  # the reader's findings that earned this build's one reader fix session, and the commit it held
    finding_returns = 0  # how many times the reader has already returned findings on this build, read against SPLIT_RETURNS
    check_rounds: dict[str, list[str]] = {}  # a failed named check's command -> the finding of each round it failed, read against CHECK_REPEATS
    commits, made = 0, 0  # commits the plan numbers, and the branch's commits when the last round ended
    asked, kept = False, ""  # whether the builder was asked about its new tests, and the reason it kept any, which the reader's prompt holds
    stronger = False  # whether the one round a model up after a repeated validation failure was started
    idle = 0  # rounds in a row that left HEAD and the uncommitted work as they found them
    unplanned = (bool(size) and size.group(1) in ("L", "XL") and not planned_before(session) and not gitfiles.changed_paths(cwd)
                 and gitfiles.out(cwd, "rev-list", "--count", f"origin/{gitfiles.default_branch(cwd)}..HEAD").strip() in ("", "0"))
    while True:  # a failure that changed earns another fix session on the same worktree
        if stop and stop.is_set():
            return halted(n, tokens, summary)
        spent = SPEND.get(session, 0.0)
        if spent >= BACKSTOP:  # a story whose failures keep changing still ends
            from lib import figures  # lazy: figures imports intake, which imports this module
            return {"done": False, "capped": True, "reason": f"Spend {figures.cost_words(spent)} reached the backstop of ${BACKSTOP:.2f}, so no further round starts.",
                    "rounds": n, "tokens": tokens, "summary": summary}
        if unplanned:
            try:
                planned = plan_first(task, cwd, session, run, say, tell, start, why, turns, system, post, warn)
            except model.ModelStopped:
                return halted(n, tokens, summary)
            if "done" in planned:
                return planned
            prompt, tokens, unplanned, commits = planned["prompt"], planned["tokens"], False, planned["commits"]
            continue  # the backstop is checked again before the first round
        n += 1
        if repo and n > 1:
            log_stage(session, repo, "building")  # a fix round is building time again
        model_name = escalate(start, failures)
        before = tree_state(cwd)
        so_far = {"rounds": n, "tokens": tokens, "summary": summary}
        built = build_attempt(run, prompt, cwd, session, model_name, claude_session, why, tell,
                              so_far, turns, system, warn)
        if "done" in built:
            return built
        claude_session, tokens, summary = [built[k] for k in
                                           ("claude_session", "tokens", "summary")]
        idle = idle + 1 if before and tree_state(cwd) == before else 0  # a state git cannot read counts as progress
        if idle == 2:  # ahead of the validation and the reader, so no model call follows
            return {"done": False, "stuck": True, "idle": True, "reason": f"Stuck: rounds {n - 1} and {n} changed nothing in the worktree, so no further round starts.",
                    "rounds": n, "tokens": tokens, "summary": summary}
        if not checked:
            return {"done": False, "reason": f"The model finished, but nothing checked the result. {NO_VALIDATION}", "fatal": True,
                    "rounds": n, "tokens": tokens, "summary": summary}
        if not Path(cwd).exists():  # the builder landed the story and its worktree is gone, so there is nothing left to validate
            return {"done": True, "reason": "The story landed during the round, so its worktree is gone and validation is skipped.",
                    "rounds": n, "tokens": tokens, "summary": summary}
        if gitfiles.run(cwd, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:  # the files are not the branch's commit, and a gate that refused the merge refuses it again
            return {"done": False, "stuck": True, "reason": f"The builder ended its round with a merge that is not committed, so nothing is validated. Its report: {summary.strip()[:2000] or 'none'}",
                    "rounds": n, "tokens": tokens, "summary": summary}
        ahead = gitfiles.out(cwd, "rev-list", "--count", f"origin/{gitfiles.default_branch(cwd)}..HEAD").strip()  # validation makes no commit, so one count serves the round
        # `idle` here means HEAD and the files are as the round found them, so a builder that moved HEAD, such as by landing, is still checked
        if idle and not gitfiles.changed_paths(cwd) and ahead == "0":
            return {"done": False, "stuck": True, "no_commit": True, "reason": f"The builder finished with no commit on the branch and changed no file, so nothing is validated. Its reason: {summary.strip()[:2000] or 'none'}",
                    "rounds": n, "tokens": tokens, "summary": summary}
        if repo:
            log_stage(session, repo, "validating")
        if (not asked and claude_session and (review_mode == "full" or changes_risky(cwd)) and ahead != "0"
                and added_tests(branch_diff(cwd, cut=False))):
            asked = True
            placed = place_tests(run, cwd, session, model_name, claude_session, why, tell, {"rounds": n, "tokens": tokens, "summary": summary}, turns, system, warn)
            if "done" in placed:
                return placed
            claude_session, tokens, summary, kept = [placed[k] for k in ("claude_session", "tokens", "summary", "kept")]
        for _ in range(SANDBOX_CHECK_RESUMES if claude_session and ahead != "0" else 0):  # the check the builder's sandbox cannot run, seen before validation
            before = set(gitfiles.changed_paths(cwd))
            found = sandbox_check(cwd, task)
            wrote = sorted(set(gitfiles.changed_paths(cwd)) - before)
            if not (found or wrote):
                break
            tell(f"Round {n}: the sandbox check {'failed' if found else 'wrote files'}. The same session handles it before validation runs.")
            said = f"and it failed. Fix what it reports and commit by explicit path, then stop.\n\n{found}" if found else ""
            made_files = f"\n\nIt wrote these files: {', '.join(wrote)}. Commit by explicit path those that belong to your Files area, and restore or remove the rest." if wrote else ""
            fixed = build_attempt(run, f"The runner ran your repo's sandboxCheck, which your sandbox cannot run{(', ' + said) if found else '.'}{made_files}",
                                  cwd, session, model_name, claude_session, why, tell, {"rounds": n, "tokens": tokens, "summary": summary}, turns, system, warn)
            if "done" in fixed:
                return fixed
            claude_session, tokens, summary = [fixed[k] for k in ("claude_session", "tokens", "summary")]
        passed, tail = check(cwd)
        if passed and ahead.isdigit() and int(ahead) < commits and int(ahead) > made:  # a planned commit is left: the next one starts fresh and no reader runs yet
            made = int(ahead)
            tell(f"Round {n}: commit {made} of {commits} planned passed. The next starts a fresh session.")
            log = gitfiles.out(cwd, "log", "--oneline", f"origin/{gitfiles.default_branch(cwd)}..HEAD").strip()
            prompt, claude_session = f"{prompt}\n\nThe commits so far:\n{log}\n\nBuild the next planned commit only.", ""
            continue
        if passed:
            so_far = {"rounds": n, "tokens": tokens, "summary": summary}
            try:
                outcome = after_pass(task, cwd, session, f"{tail}{kept}", run, say, model_name, review_mode, ahead,
                                     gate, first_finding, so_far, held_at, finding_returns)
            except model.ModelStopped:
                return halted(n, tokens, summary)
            if stop and stop.is_set():  # set during validation or the reader: the board no longer wants this story landed
                return halted(n, tokens, summary)
            if "done" in outcome:
                return outcome
            if outcome.get("check"):
                match = CHECK_FAIL.match(outcome["finding"])
                command = match.group(1) if match else outcome["finding"]
                rounds = check_rounds.setdefault(command, [])
                rounds.append(outcome["finding"])
                if len(rounds) >= CHECK_REPEATS:
                    return {"done": False, "stuck": True, "check_repeats": command,
                            "reason": f"Stuck: `{command}` failed its named check in {len(rounds)} rounds, so no further round starts. "
                                      "Each round's output:\n" + "\n".join(rounds),
                            "rounds": n, "tokens": tokens, "summary": summary}
            tell(f"Round {n}: " + ("a named check failed. A fix session, then validation runs again." if outcome.get("check")
                                   else "the reader found a problem. A fix session, then the reader reads again."))
            first_finding, last = outcome["finding"], None  # validation passed in between
            finding_returns += not outcome.get("check")
            if not outcome.get("check"):
                held_at = gitfiles.out(cwd, "rev-parse", "HEAD").strip()
            review_mode = review_mode if outcome.get("check") else "full"  # a fix round that undoes the risky change is still read again
            prompt, claude_session = review_brief(task, cwd, first_finding), ""
            continue
        failures += 1
        tell(f"Round {n}: validation failed.")
        failure = tail.key if isinstance(tail, Tail) else failure_key(tail)  # a plain string, such as a timeout's, is its own whole output
        if failure == last and not stronger:  # the same failure twice earns one round a level up, with each failing test's whole block
            stronger = True
            tell(f"Round {n}: validation failed the same way twice. One more fix round runs a model up.")
            whole = "\n\n".join("\n".join(b).strip() for b in failed_blocks(getattr(tail, "whole", tail)))[:TAIL_CHARS]
            prompt, claude_session = fix_brief(task, cwd, tail) + (f"\n\nEach failing test's whole output block:\n{whole}" if whole else ""), ""
            continue
        if failure == last:
            repeated = sorted(line for line in failure if "FAIL" in line or "BLOCKED" in line) or sorted(failure)
            if set(repeated) <= {"FAIL", "FAILED"}:  # a bare FAIL names no cause
                from lib import drain_io  # imported here because drain_io imports this module
                if (cause := drain_io.failing_line(tail)) not in repeated:
                    repeated.append(f"cause: {cause}")
            return {"done": False, "stuck": True, "repeated_validation": True, "reason": f"Stuck: rounds {n - 1} and {n} failed validation the same way, the second on the model one level up, so no further round starts. "
                    f"The tree is as the last round left it. Repeated: {'; '.join(repeated)[:600] or 'no output'}", "rounds": n, "tokens": tokens, "summary": summary}
        last = failure
        prompt, claude_session = fix_brief(task, cwd, tail), ""  # a fresh session: the builder's context and its expired cache are not carried over
