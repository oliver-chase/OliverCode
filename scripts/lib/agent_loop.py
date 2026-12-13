"""OliverCode's own agent loop: Claude Code headless does the work, OliverCode owns the rounds around it.

The builder session runs `claude -p` on the task and exits at its commit. The runner then runs the repo's own validation directly, outside any session. A pass goes to the commit gate, which runs before the reader. A failure starts one short fix session whose brief is the story, the diff and the last 60 lines of the gate. Each later failure that differs from the last round's earns another. The loop
stops when validation passes, when a builder ends with no commit and no changed file, when two rounds in a row change nothing in the worktree or fail validation the same way, when the fresh reader returns findings a second time, when the story's spend reaches BACKSTOP, when `claude` exits with an error or when
the caller's gate refuses the commit ahead of the reader, and a stopped loop leaves the working tree as it is. The model's tools run under the installed pretool guards, and the repo's commit gates run on every commit it makes.
"""

from __future__ import annotations

import collections
import contextlib
import contextvars
import functools
import hashlib
import json
import os
import re
import shlex
import statistics
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from lib import cmd_owner, failure_log, gitfiles, model, policy, process_table, repo_state, run_scope, smoke_runner, standard, usage_sessions, validated
from lib import health_checks
from lib import local_config
from lib.local_config import OC_ROOT, setting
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
CONTINUE = "Your session stopped before you finished ({why}). Continue from where you left off, commit by explicit path and stop."
TAIL_LINES = 60
TAIL_CHARS = 6000
DIFF_LIMIT = 40_000
VALIDATE_TIMEOUT = 3600
LADDER = ("haiku", "sonnet", "opus")
BACKSTOP = 12.00  # dollars any story may spend, reader reviews included and carried across drains, before no further round starts
SPLIT_RETURNS = 2  # the reader's nth return of findings on the same story that marks it struggling too, so a third fix session never starts
RESTART_ROUND = 3  # a story whose last build reached this round starts its next build one level up
# unittest's and pytest's lines that name a failing test
FAILED_TEST = re.compile(r"^(?:(?:FAIL|ERROR): (\w+ \([\w.]+\).*)|FAILED (\S+::\S+))", re.M)
# what differs between two runs of one failure: dates and times, durations, addresses and temporary paths
VARYING = re.compile(r"\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?)?|\b\d\d:\d\d:\d\d(?:\.\d+)?"
                     r"|\b\d+(?:\.\d+)? ?(?:ms|s|seconds?)\b|\b0x[0-9a-fA-F]+|(?:/private)?/(?:var/folders|tmp)/[^\s'\":]+")
READER = "sonnet"  # the least capable model that reads a commit: no story is read by anything weaker
RISKY_FILES = ("cmd_land.py", "land_gate.py", "cmd_drain.py", "drain_io.py", "drain_story.py", "agent_loop.py", "log_action.py", "complete_story.py", "live_check.py")  # landing, claims, gates and the loop itself
RISKY_FILES += ("validate.sh", "run-tests.sh", "smoke_runner.py", "validate_gates.py", "validated.py", "repo_checks.py", "quality_checks.py", "reference_check.py", "docs_check.py", "portability.py", "repo_name_guard.py")  # validation and gates
RISKY_FILES += ("build-hooks.py", "cmd_fleet.py", "cmd_install.py", "backlog_setup.py", "repo_repair.py", "claude_settings.py", "cmd_repo.py", "maintain.py")  # hook install
RISKY_FILES += ("run_lock.py", "failure_log.py", "maintain_state.py", "storage.py", "board_mirror.py", "batch_project.py")  # locks
RISKY_DIRS = ("core/hooks", "scripts/hooks")
RISKY_LIBS = tuple(f"scripts/lib/{n}.py" for n in ("policy", "main_checkout", "placement", "placement_gate", "repo_gates", "repo_state", "gh_budget", "gh_cost"))  # they decide what a guard allows
SYSTEM = ("When you wait for a result, end your turn and never poll: "
          "every wait re-reads the whole context. "
          "Before you commit, run the test files that name a function you changed, found by grep, "
          "and fix any failure; never the whole suite, which the landing runs. "
          "Run affected unittest files together, in parallel, from the repo root: "
          f"`python3 {shlex.quote(smoke_runner.__file__)} . FILE...`. Other tests keep the repo's own command. "
          "Commit by explicit path and stop: the runner runs the repo's validation and lands the commit, so run neither. A refused call says why: "
          "change your approach and never look for a way around a gate. When the sweep refuses a near-copy outside the Files area, quote its row in the commit message that removes it. "
          "A scenario only a file outside the Files area can meet: edit it, name it "
          "and the scenario in your commit message. "
          "A fresh reader then reads your commit. End with one short summary of each scenario and the test or live command that proves it.")
VERDICT_FIRST = "Your verdict is the first line of your reply, with no progress note before it."
# The verdict a brief that asks for PASS is answered with: a field of the reply, so no rule over its prose can read findings as a pass.
VERDICT_SCHEMA = {"type": "object", "required": ["verdict"], "properties": {
    "verdict": {"enum": ["pass", "findings"], "description": "`pass` where the brief says to answer PASS, else `findings`."},
    "findings": {"type": "string", "description": "Each finding on its own line."}}}
READER_SYSTEM = ("You are a fresh reader of one story's commit. You check the story, the diff and the test output you are given, answer as the brief asks, "
                 "and change nothing. Read or search the worktree only to settle a point the diff alone cannot. " + VERDICT_FIRST)
READER_TOOLS = "Read,Grep,Glob"  # read-only, so the reader can open the file a diff calls into
BUILD_TURNS = 30  # a builder's turns per round for an XS or S story
SIZE_TURNS = {"M": 45, "L": 60, "XL": 90}  # larger stories get room to finish a round
REWRITE_TURNS, REWRITE_TIMEOUT = 90, 2700  # a rewrite's turns per round and seconds per call, whatever its Size
READER_TURNS = 20  # room for the lookups and the answer on the first attempt, since a read stopped on the cap is paid for twice


NO_VALIDATION_FIX = "add scripts/validate.sh, or an npm validate or check script, and name it in the repo's CLAUDE.md."
NO_VALIDATION = f"The repo has no validation command to run. Fix: {NO_VALIDATION_FIX}"


def _kind_validation_default(root: Path) -> list[str] | None:
    """The validation command a repo's declared kind runs when the repo names none of its own: for "skills" with a
    skills folder, the structure check (dangling references, the description word cap, the portability scan) over
    it, the closest match since no exact skill-name-length check exists anywhere in the codebase to run; for
    "files" with an installed hook, the repo's own secrets, PII and owner-identifier gates, through
    `.githooks/pre-commit` run over the whole tree. None for "code" (unchanged) or when that prerequisite is missing."""
    kind = policy.repo_kind(policy.load(root))
    if kind == "skills" and (root / "skills").is_dir():
        return [sys.executable, str(OC_ROOT / "skills" / "audit" / "scripts" / "check_skill_structure.py"), "--baseline", str(root)]
    if kind == "files" and (root / ".githooks" / "pre-commit").is_file():
        return ["bash", "-c", "OLIVERCODE_SCAN_TREE=1 bash .githooks/pre-commit"]
    return None


def validation_command(cwd: str | Path) -> list[str] | None:
    """The repo's own validation command, or None when it has none this loop can run: scripts/validate.sh, then an
    `npm run NAME` that CLAUDE.md names and package.json defines, then an npm validate or check script, then the
    repo's declared kind's default (_kind_validation_default), which a repo's own command always overrides."""
    root = Path(cwd)
    if (root / "scripts" / "validate.sh").is_file():
        return ["bash", "scripts/validate.sh"]
    try:
        scripts = json.loads((root / "package.json").read_text(encoding="utf-8")).get("scripts", {})
    except (OSError, ValueError, AttributeError):
        scripts = None
    if scripts is not None:
        try:
            text = (root / "CLAUDE.md").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            text = ""
        for name in [*re.findall(r"npm run ([\w:.-]+)", text), "validate", "check"]:
            if name in scripts:
                return ["npm", "run", name]
    return _kind_validation_default(root)


def origin_of(path: str | Path) -> str:
    """'owner/name' of a checkout's origin remote, lower-cased, or '' when it has none."""
    return (repo_state.origin(path, timeout=30, any_host=True) or "").lower()  # 30s: a timeout here fails open on is_engine_repo's engineBranch check


def is_engine_repo(path: str | Path) -> bool:
    """True when `path` is any checkout of the repository OliverCode runs from."""
    found = origin_of(path)
    return bool(found) and found == origin_of(OC_ROOT)


def default_branch(cwd: str | Path) -> str:
    """The branch a story starts from and lands on: the owner's engineBranch for an OliverCode checkout, else origin/HEAD, else the first of
    main, master and develop that origin holds, else main."""
    if (engine := setting("engineBranch")) and is_engine_repo(cwd):
        return engine
    try:
        ran = subprocess.run(["git", "-C", str(cwd), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], capture_output=True, text=True, timeout=30)
        if ran.returncode == 0 and ran.stdout.strip():
            return ran.stdout.strip().removeprefix("origin/")
        for name in ("main", "master", "develop"):
            if subprocess.run(["git", "-C", str(cwd), "rev-parse", "--verify", "-q", f"refs/remotes/origin/{name}"], capture_output=True, timeout=30).returncode == 0:
                return name
    except (OSError, subprocess.SubprocessError):
        pass
    return "main"


TIMED_OUT = 124  # the exit validate_gates.py gives when a run passes its time budget, and the code a runner timeout gets here
# smoke_runner's lines for the test processes it holds, and for the tests it ran
PROCESSES = re.compile(r"^\s*Test processes at once: (\d+), set by (.+)$", re.M)
TESTS_RAN = re.compile(r"^\s*Ran (\d+) tests across", re.M)


TURN_MARK = "OLIVERCODE_VALIDATION_TURN"  # set in a validation's environment, so a validation started inside it takes no turn
TURN_PAUSE = 1  # seconds between a waiting run's tries
HOLD_NOTICE = 900  # seconds a validation waits for a turn before the owner queue is told
HOLD_KEY = "validation-hold"
GROW_AFTER = 120  # seconds of room a waiting validation sees before the turn count rises by one


LIMITS = ("validationTurns", "maxBuilders")  # the two limits that size themselves to the room


def pin_of(name: str) -> int | None:
    """The owner's pinned number for a limit: a whole number from 1. Else None."""
    saved = setting(name)
    return saved if isinstance(saved, int) and not isinstance(saved, bool) and saved >= 1 else None


def is_fixed(name: str) -> bool:
    """True when the owner pinned the limit and listed it in fixedLimits."""
    fixed = setting("fixedLimits")
    return pin_of(name) is not None and isinstance(fixed, list) and name in fixed


def default_turns() -> int:
    """The ceiling for validations at once: the smaller of the cores divided by 3
    and the GB divided by 5, each rounded down, at least 1. A 10 core 16 GB Mac
    gets 3, and the load, memory pressure and GitHub budget lower it below that."""
    try:
        gb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2**30
    except (ValueError, OSError, AttributeError):  # memory that cannot be read gets one turn
        gb = 0
    return max(1, min((os.cpu_count() or 1) // 3, gb // 5))


def _state_file() -> Path:
    return failure_log.home() / "limits.json"


def _start(name: str) -> int:
    """Where a limit begins: the pin, else 1 turn or the builder rule for this computer."""
    return pin_of(name) or (1 if name == "validationTurns" else local_config.max_builders())


def ceiling(name: str) -> int:
    """How far a limit may rise. Validations: default_turns(), or a saved maxBuilders
    when that is lower. Builders: the cores and memory rule, never below the start."""
    if name == "maxBuilders":
        return max(_start(name), local_config.default_builders())
    saved = setting("maxBuilders")
    if isinstance(saved, bool) or not isinstance(saved, int) or saved < 1:
        return default_turns()
    return min(default_turns(), saved)


def limit(name: str) -> int:
    """The number a limit has now: a fixed pin as it stands, else the level the waits
    moved it to from its start, at least 1 and no higher than its ceiling or its pin."""
    start = _start(name)
    if is_fixed(name):
        return start
    row = failure_log.read_json(_state_file()).get(name)
    seen = isinstance(row, dict) and row.get("start") == start and isinstance(row.get("level"), int)
    return max(1, min(row["level"] if seen else start, max(ceiling(name), start)))


def turns() -> int:
    """How many validations this computer runs at once."""
    return limit("validationTurns")


def builders() -> int:
    """How many builders the drain holds at once on this computer."""
    return limit("maxBuilders")


def limit_note(name: str) -> str:
    """One sentence for a pinned limit that a run adjusted or the owner fixed: the pin,
    the number used, why and how to fix it. '' otherwise."""
    pin, used = pin_of(name), limit(name)
    if pin is None or (used == pin and not is_fixed(name)):
        return ""
    if is_fixed(name):
        return f"{name} is pinned at {pin} and fixed, so {pin} is used."
    why = (failure_log.read_json(_state_file()).get(name) or {}).get("why") or "the room"
    return (f"{name} is pinned at {pin} and {used} is used this run because of {why}; "
            f'the saved setting is unchanged. To keep {pin}, add "{name}" to fixedLimits '
            "in olivercode.local.json.")


def _tune(calm, say=print):
    """Move each limit one step from what the machine shows and return the state for the next call:
    None at first, False after a load drop, "hard" after a memory or budget one, else the time room
    began. GROW_AFTER seconds of room raise a limit, and outside_load() above the cores is no room.
    It drops once per overload: memory pressure, under half the GitHub points (said once), or load
    above the cores with none of OliverCode's processes among the three busiest, which never goes
    under the pin. A pin moves for the run, unsaved, and a fixed pin never. Passing the state back
    lets a drain's builder wait grow the limit too.
    shortcut: two runs writing the level at once may lose a step, upgrade when the limit drifts."""
    from lib import gh_budget
    from lib.health_machine import LOW, memory_pressure
    points = gh_budget.points_reading()
    spent = bool(points.get("limit")) and points["remaining"] / points["limit"] < 0.5
    loaded = "the load was above the core count"
    cores = os.cpu_count() or 1
    over = os.getloadavg()[0] > cores
    rows = processes() if over else []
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
    state = failure_log.read_json(_state_file())
    for name in LIMITS:
        if is_fixed(name):
            continue
        level, reason = limit(name), (state.get(name) or {}).get("why", "")
        if grow and level < ceiling(name):
            level, reason = level + 1, "the machine having room"
        elif drop and (why != loaded or level > (pin_of(name) or 1)):
            level, reason = level - 1, why
        state[name] = {"start": _start(name), "level": max(1, level), "why": reason}
    with contextlib.suppress(OSError):
        _state_file().parent.mkdir(parents=True, exist_ok=True)
        _state_file().write_text(json.dumps(state))
    return calm


def processes() -> list[tuple[str, float, bool]]:
    """(name, CPU percent, whether it is OliverCode's own) for each process, busiest first, or []
    when ps fails. Its own descend from this run or name a story worktree (main checkout name and
    story number) in their command or environment, as a landing's validation does through PWD."""
    from lib import placement
    worktree = re.compile(rf"/_worktrees(?:\.noindex)?/{re.escape((placement.main_checkout(OC_ROOT) or OC_ROOT).name)}-\d+(?![^/\s])")
    listed = process_table.listing("-Ao", "pid=,ppid=,pcpu=,comm=").splitlines()
    shown = process_table.listing("-E", "-ww", "-Ao", "pid=,command=").splitlines()
    rows = [r for r in (line.split(None, 3) for line in listed) if len(r) == 4]
    marked = {line.split(None, 1)[0] for line in shown if worktree.search(line)}
    parent = {int(r[0]): int(r[1]) for r in rows}
    def ours(pid):
        while pid > 1 and pid != os.getpid():
            pid = parent.get(pid, 0)
        return pid == os.getpid()
    found = [(Path(r[3]).name, float(r[2]), r[0] in marked or ours(int(r[0]))) for r in rows]
    return sorted(found, key=lambda p: -p[1])


def outside_load(rows: list[tuple[str, float, bool]]) -> float:
    """The 1-minute load less the CPU of OliverCode's own processes among rows."""
    return os.getloadavg()[0] - sum(cpu for _, cpu, own in rows if own) / 100


def busiest() -> str:
    """The three processes using the most CPU with their percentages, and whether OliverCode's own processes are among them, or "" when ps cannot be read."""
    top = processes()[:3]
    if not top:
        return ""
    names = ", ".join(f"{name} {cpu:.0f}%" for name, cpu, _ in top)
    return f"{names}; " + ("OliverCode's own processes are among them" if any(own for *_, own in top) else "OliverCode's own processes are not among them")


@contextlib.contextmanager
def turn(say=print):
    """Hold one of this computer's validation turns, a lock file in the OliverCode home, while the block runs. Yields (the seconds it waited,
    the environment the validation runs in). While every turn is held it says so once and tries each file again, without blocking, until one is free.
    After HOLD_NOTICE seconds it adds one owner-queue line, closed when the turn comes free. The system frees a turn when its holder dies. A run inside another validation, or with no home to write, takes none."""
    held = began = calm = None
    told = False
    if TURN_MARK not in os.environ:
        try:
            folder = failure_log.home() / "validate-turns"
            folder.mkdir(parents=True, exist_ok=True)
            while not (held := next(filter(None, (smoke_runner.lock_slot(folder / f"turn-{n}") for n in range(turns()))), None)):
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
                    cmd_owner.add("drain", f"Validation has waited 15 minutes for a turn. The load is {load:.1f} on {cores} cores. {why}", key=HOLD_KEY)
                calm = _tune(calm, say)
                time.sleep(TURN_PAUSE)
        except OSError:
            pass
    if told:
        cmd_owner.close_key(HOLD_KEY, "the validation turn came free")  # the next hold queues a new line
    try:
        yield 0.0 if began is None else time.monotonic() - began, {**os.environ, TURN_MARK: "1"}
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
    """(exit code, the end of its output, both streams merged as land logs them, so two runs of one failure compare equal). A pass is recorded for the worktree's tree, so land reuses it and never runs the same validation again.
    The run holds a validation turn, and its time limit and seconds count from there. `started` is called at that point.
    Given `tests`, only those files run through smoke_runner and no pass is recorded, so the landing still runs the full suite.
    A full validation of a clean tree with a recorded pass takes no turn and says so, unless `holding` asked for a fresh one. The run-log row names the holder `holding` set, else session."""
    holder, fresh = HOLDER.get()
    holder = holder or "session"
    command = validation_command(cwd)
    if command is None:
        return 1, NO_VALIDATION
    if tests:
        command = [sys.executable, smoke_runner.__file__, ".", *tests]
    elif not fresh and (tree := gitfiles.out(cwd, "rev-parse", "HEAD^{tree}").strip()) and validated.working_tree(Path(cwd)) == tree and validated.recorded_pass(tree):
        print(f"Validation: tree {tree[:12]} already passed, so it takes no turn.", flush=True)  # a clean tree only, since a dirty one is not the committed tree
        return 0, ""
    with turn() as (waited, env):
        if waited and (story := _story_of(cwd)) in STAGE_START:
            STAGE_START[story] += waited  # the story's stage seconds, which a landing row reports, leave the wait out too
        began = time.monotonic()
        if started:
            started()
        try:
            ran = run_scope.run(command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", timeout=VALIDATE_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            stopped = f"Validation ran past {VALIDATE_TIMEOUT} seconds and was stopped."
            log_validation(cwd, waited, time.monotonic() - began, TIMED_OUT, stopped, exc.output if isinstance(exc.output, str) else "", holder)
            return TIMED_OUT, stopped
        seconds, tail = time.monotonic() - began, gate_tail(ran.stdout)
        if ran.returncode == 0 and not tests:
            validated.record(Path(cwd))
        log_validation(cwd, waited, seconds, ran.returncode, tail, ran.stdout, holder)
        return ran.returncode, tail


def _story_of(cwd: str | Path) -> str:
    """'story-N' for a worktree on branch story/N, else ''."""
    branch = re.fullmatch(r"story/(\d+)", gitfiles.out(cwd, "branch", "--show-current", timeout=10).strip())
    return f"story-{branch[1]}" if branch else ""


def log_validation(cwd: str | Path, waited: float, seconds: float, code: int, tail: str, output: str, holder="") -> None:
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
    """The last TAIL_LINES lines of a gate's output, which is all a fix session sees of the failure."""
    tail = Tail("\n".join(output.strip().splitlines()[-TAIL_LINES:])[-TAIL_CHARS:])
    tail.key, tail.whole = failure_key(output), output
    return tail


def comparable(lines) -> frozenset[str]:
    """Lines as two rounds' failures are compared: in no order, with timestamps and the rest of VARYING left out."""
    return frozenset(filter(None, (VARYING.sub("", line).strip() for line in lines)))


def failure_key(output: str) -> frozenset[str]:
    """What one failed validation is compared to the last by: the names of every failing test in its output, or its last TAIL_LINES whole
    lines when it names none, gate progress and timing lines aside."""
    if named := [a or b for a, b in FAILED_TEST.findall(output)]:
        return comparable(named)
    lines = [line for line in output.strip().splitlines() if not line.startswith((PROGRESS, "validate: gates took"))]
    return comparable(lines[-TAIL_LINES:])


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
    span = f"{since}..HEAD" if since else f"origin/{default_branch(cwd)}...HEAD"
    ran = subprocess.run(["git", "-C", str(cwd), "diff", span], capture_output=True, text=True)
    if ran.returncode != 0:
        return ""
    return cut_diff(ran.stdout) if cut else ran.stdout


def cut_diff(full: str) -> str:
    """The diff, or its first DIFF_LIMIT characters followed by the files the cut left unseen in full, so no reader passes a diff it did not see."""
    if len(full) <= DIFF_LIMIT:
        return full
    starts = [(m.start(), m.group(1)) for m in re.finditer(r"^diff --git a/(\S+) b/", full, re.M)]
    ends = [start for start, _ in starts[1:]] + [len(full)]
    unseen = [name for (_, name), end in zip(starts, ends) if end > DIFF_LIMIT]  # the file the cut lands in is partly seen, so it is named too
    which = ", ".join(unseen) if unseen else "the rest of the diff"
    return f"{full[:DIFF_LIMIT]}\n[The diff was cut at {DIFF_LIMIT} characters. The reader did not see these files in full: {which}.]\n"


def story_and_diff(task: str, cwd: str | Path) -> str:
    """The story and diff sections of both fix briefs."""
    return f"The story:\n{task}\n\nThe diff so far:\n{branch_diff(cwd)}"


def fix_brief(task: str, cwd: str | Path, tail: str) -> str:
    """The brief of the one short fix session: the story, its diff and the end of the failing gate, and nothing from the builder's session."""
    return (f"The runner validated your story's commit and a gate failed. Fix what it reports and commit by explicit path, then stop: the runner validates and lands again.\n\n"
            f"{story_and_diff(task, cwd)}\n\nThe last {TAIL_LINES} lines of the failing gate:\n{tail}")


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
    ran = gitfiles.run(cwd, "diff", "--no-renames", "--name-only", "-z", f"origin/{default_branch(cwd)}...HEAD")
    return ran.returncode != 0 or bool(risky_paths(ran.stdout.split("\0")))


def review_mode(size: str, labels=(), files=(), priority: str = "", rewrite: bool = False) -> str:
    """The review lane: none for a story route starts on the smallest model, which validation and the commit gates cover, else full."""
    return "none" if route(size, labels, files, priority, rewrite)[0] == LADDER[0] else "full"


def route(size: str, labels=(), files=(), priority: str = "", rewrite: bool = False) -> tuple[str, str]:
    """(model, reason) a story starts on. A rewrite takes the middle. Else only a story labeled design takes the largest. A story
    labeled security, M and L take the middle. XS and S take the smallest unless their Files area
    touches a risky path, which takes the middle. Priority never changes the route. The reason
    names the rule."""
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
    """The model a story's next build starts on: one level above `base` when its last build reached RESTART_ROUND, which the run log keeps,
    so an escalation survives a restart. `base` for a story whose last build did not get that far, or whose log cannot be read. A build the reader
    failed on is left out, so the build before it still decides."""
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
    """`say` with each line of a story's message starting `HH:MM:SS #N`, so builds side by side stay apart in one log. A session that is no story's, such as bug intake's, is said as it is."""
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


ABSENCE = re.compile(r"\b(?:no|not|none|nothing|never|absent|without|zero|empty|gone|removed)\b", re.I)  # a Then line that expects a grep to find nothing


def named_checks(task: str) -> list[tuple[str, bool]]:
    """(command, judged) for the backticked `git grep`, `grep`, `wc -l` or `test` commands a story's Then or And lines name, each once, in the order they
    first appear. `judged` is True where the exit status is the answer: `test`, and a grep on a line that expects a match."""
    found: dict[str, bool] = {}
    for line in CHECK_LINE.findall(task):
        for command in NAMED_CHECK.findall(line):
            found.setdefault(command, command.startswith("test ") or (command.startswith(("grep", "git grep")) and not ABSENCE.search(line)))
    return list(found.items())


def plain_argv(command: str) -> list[str] | None:
    """The words of `command`, or None when it holds a shell operator or a substitution, which nothing here runs."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return None
    return None if "$(" in command or any(set(w) <= set(lexer.punctuation_chars) for w in words) else words


def run_named_checks(cwd: str | Path, checks: list[tuple[str, bool]]) -> list[tuple[str, bool, int | None, str]]:
    """(command, judged, exit code, output) for each of `checks` run without a shell in `cwd`. A command with a shell operator or substitution is not
    run: it comes back unjudged with no code, left to the reader. A command that ran past CHECK_TIMEOUT has no code and the timeout's own message."""
    results = []
    for command, judged in checks:
        argv = plain_argv(command)
        if argv is None:
            results.append((command, False, None, "not run: it holds a shell operator or substitution"))
            continue
        try:
            ran = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, timeout=CHECK_TIMEOUT)
            results.append((command, judged, ran.returncode, (ran.stdout + ran.stderr).strip()))
        except (subprocess.SubprocessError, OSError) as exc:
            results.append((command, judged, None, str(exc)))
    return results


def review(task: str, cwd: str | Path, session: str, tail: str, run=None, say=print, model_name: str = READER,
           attempts: int = 2, brief: str = REVIEW_BRIEF, rewrite: bool = False, since: str = "", earlier: str = "") -> dict:
    """One fresh headless reader on the diff, the story and the test output. A brief that asks it to "Answer PASS" is answered in VERDICT_SCHEMA,
    and only its `pass` passes. Any other brief's reply is returned as text for its caller to read, under verdict 'findings'.
    The reader of a rewrite gets the diff uncut.
    A diff over DIFF_LIMIT doubles the first attempt's turns. A reader that exits non-zero or replies with nothing is asked once more, with twice the
    stopped attempt's turns after a stop on the turn cap, and a second failure returns verdict 'none' with its cause, so nothing is pushed. Every attempt gets a run-log row.
    A reply that fails on a usage limit gets no second attempt, and its 'none' verdict adds what `usage_limit` reads from it.
    `brief` swaps the question: bug intake asks about a failure, not a diff. `since` and `earlier` make the read a second one: the diff after that commit and the findings it held on.
    No reader starts when the run log's last verdict for this story on a diff of the same hash is a PASS, and the log records the reuse.
    Before a commit read, the story's own named checks (named_checks) run in `cwd`. A failing one holds the story as a finding, named with its command
    and output, so the builder fixes it with no reader started and no model call spent. Passing checks are listed in `tail` as passing, so the reader
    reads them and never reruns them. Only `test` and a grep that expects a match are judged by exit status; any other check's exit code and output go to the reader as evidence.
    Returns {'verdict': 'pass' | 'findings' | 'none', 'text': str} and appends one line for it to the run log."""
    run, tell = run or model.run_cli, story_say(say, session)
    kind = "read" if brief in (REVIEW_BRIEF, REREAD_BRIEF) else "overhead"  # any other question is the drain's own, not a read of the story's commit
    if kind == "read" and (checks := named_checks(task)):
        ran = run_named_checks(cwd, checks)
        if failed := [(command, output or f"exited {code}") for command, judged, code, output in ran if judged and code != 0]:
            command, output = failed[0]
            text = f"`{command}` fails:\n{output[:2000]}"
            log_review(session, "findings", text)
            tell(f"Review: a named check failed before the reader started. {text[:300]}")
            return {"verdict": "findings", "text": text}
        tail = f"{tail}\n\nThe story's named checks:\n" + "\n".join(
            f"`{c}` passes" if judged else f"`{c}` is evidence only, exit {code}:\n{output[:500]}" for c, judged, code, output in ran)
    full = branch_diff(cwd, cut=False, since=since) if "{diff}" in brief else ""
    # the uncut diff is hashed, so a change past the cut is read again, with the repo, since two repos reuse a story number
    key = hashlib.sha256(f"{STORY_SLUG.get(session, '')}\n{full}".encode()).hexdigest() if full else ""
    if key and passed_before(session, key):
        log_review(session, "pass", "", diff=key, reused=True)
        tell("Review: pass, reused from an earlier read of the same diff.")
        return {"verdict": "pass", "text": "PASS"}
    diff = full if rewrite else cut_diff(full)
    prompt = brief.format(task=task, diff=diff, tail=tail, earlier=earlier)
    schema = VERDICT_SCHEMA if "Answer PASS" in brief else None
    failure, turns = "", READER_TURNS * 2 if len(diff) > DIFF_LIMIT else READER_TURNS  # a cut or rewrite diff takes longer to check
    limit: dict = {}
    for attempt in range(1, attempts + 1):
        began = time.time()
        try:
            reply = run(prompt, str(cwd), allowed_tools=READER_TOOLS, max_turns=turns, session=f"{session}-review", system=READER_SYSTEM, model=model_name, schema=schema)
        except (model.ModelError, OSError, subprocess.SubprocessError) as exc:
            failure = str(exc)
            reply = timed_out(exc, began) if isinstance(exc, model.ModelTimeout) else {"stderr": failure}
        else:
            text, answer = (reply.get("text") or "").strip(), reply.get("structured") or {}
            if reply.get("code", 0) == 0 and (text or answer):
                verdict = "pass" if answer.get("verdict") == "pass" else "findings"
                # never empty: the loop knows a second findings verdict by the first one's text
                text = str(answer.get("findings") or "").strip() or text or f"The reader answered {verdict} and listed nothing."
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


LOG_CAP = health_checks.state_limits()["stateLogBytes"]  # bytes a log grows to before it rolls


# the run log keeps more raw rows, since what it replaces is summed up and not kept
RUN_LOG_CAP = LOG_CAP * 32


def roll(path: Path, summary: bool = False) -> None:
    """Move a log over LOG_CAP to its one backup `<name>.1`, so the next append starts a small live
    log. With `summary`, for the run log, the cap is RUN_LOG_CAP and the backup it replaces is first
    summed into run-summary.jsonl. A log that cannot be moved or summed is left as it is."""
    cap = RUN_LOG_CAP if summary else LOG_CAP
    try:
        if path.stat().st_size <= cap:
            return
        backup = path.with_name(path.name + ".1")
        if not summary:
            os.replace(path, backup)
            return
        with failure_log.locked(path):  # two writers that roll at once would lose a backup
            if path.stat().st_size <= cap:
                return
            if backup.exists():
                summarize_runs(_lines_of(backup), _lines_of(path))
            os.replace(path, backup)
    except (OSError, ValueError, TypeError, KeyError):
        pass


def _lines_of(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8", errors="replace").splitlines()


SUMMARY_SECONDS = 2 * 3600  # the window one summary row covers


def summarize_runs(old: list[str], more: list[str]) -> list[str]:
    """Adds to run-summary.jsonl one row per repo and 2-hour window that the run-log lines `old`
    hold, with the lines of `more` completing those windows. A line in both counts once, and a
    window already there is not written again. A row older than a year is dropped. Returns the windows written, and raises OSError when
    the file does not read them back."""
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    names: dict = {}  # story -> repo name, since a reader's row names no repo
    placed: dict = {}  # (repo, window) -> its rows
    claimed: dict = {}  # (repo, story) -> its first claim
    wanted = set(old)
    keys = set()
    for line in dict.fromkeys([*old, *more]):
        for row in json_objects([line]):
            story = str(row.get("story", "")).removesuffix("-review")
            name = str(row.get("slug") or "").rsplit("/", 1)[-1] or row.get("repo") or ""
            name = (name or names.get(story, "")).lower()
            if not name or not row.get("at"):
                continue
            names[story] = name
            at = datetime.strptime(row["at"], stamp).replace(tzinfo=timezone.utc).timestamp()
            start = datetime.fromtimestamp(at - at % SUMMARY_SECONDS, timezone.utc)
            key = (name, start.strftime(stamp))
            placed.setdefault(key, []).append((at, row))
            if row.get("stage") == "claimed":
                claimed[name, story] = min(at, claimed.get((name, story), at))
            if line in wanted:
                keys.add(key)
    path = failure_log.home() / "run-summary.jsonl"
    with failure_log.locked(path):
        have = _windows(path)
        year_ago = datetime.fromtimestamp(time.time() - 365 * 86400, timezone.utc).strftime(stamp)
        new = sorted(k for k in keys - have if k[1] >= year_ago)
        text = "".join(json.dumps(_window_row(key, placed[key], claimed)) + "\n" for key in new)
        failure_log.append_private(path, text)
        rows = list(json_objects(_lines_of(path)))
        kept = [r for r in rows if str(r.get("window", "")) >= year_ago]
        if len(kept) < len(rows):
            failure_log.write_private(path, "".join(json.dumps(r) + "\n" for r in kept))
        if not set(new) <= _windows(path):
            raise OSError(f"{path} does not read back the windows written")
    return [f"{name} {window}" for name, window in new]


def _windows(path: Path) -> set:
    if not path.exists():
        return set()
    return {(row.get("repo"), row.get("window")) for row in json_objects(_lines_of(path))}


def _window_row(key: tuple, rows: list, claimed: dict) -> dict:
    """The summary row of one repo's 2-hour window, from its (time, run-log row) pairs."""
    from lib.cmd_status import stop_kind  # lazy: cmd_status imports this module

    def stage(name):
        return [(at, r) for at, r in rows if r.get("stage") == name]

    def median(values):
        return round(statistics.median(values), 1) if values else None

    landed, stopped = stage("landed"), stage("stopped")
    took = [(at - claimed[key[0], r["story"]]) / 60 for at, r in landed
            if (key[0], r.get("story")) in claimed]
    reasons = collections.Counter(stop_kind(r.get("reason", "")) for _, r in stopped)
    sizes = collections.Counter(r.get("size") for _, r in landed)
    reviews = collections.Counter(r.get("review") for _, r in rows)
    stops = [str(r.get("stop", "")) for _, r in rows]
    models: dict = {}
    for _, row in rows:
        if not row.get("model"):
            continue
        zero = {"build": 0, "read": 0, "overhead": 0, "output": 0, "cost": 0.0, "unknown_cost": 0}
        spent = models.setdefault(row["model"], zero)
        kind = row.get("kind") if row.get("kind") in ("read", "overhead") else "build"
        spent[kind] += 1
        spent["output"] += int(row.get("output") or 0)
        if row.get("cost_usd") is None:
            spent["unknown_cost"] += 1
        else:
            spent["cost"] = round(spent["cost"] + float(row["cost_usd"]), 6)
    return {"repo": key[0], "window": key[1], "landed": len(landed), "stopped": len(stopped),
            "stop_reasons": dict(reasons.most_common(5)), "already_met": len(stage("closed")),
            "claim_to_land_minutes": median(took),
            "sizes": {size: sizes[size] for size in ("XS", "S", "M", "L", "XL")},
            "test_added": sum(int(r.get("test_added") or 0) for _, r in landed),
            "other_added": sum(int(r.get("other_added") or 0) for _, r in landed),
            "with_lines": sum("test_added" in r for _, r in landed),
            "reader_passes": reviews["pass"], "reader_findings": reviews["findings"],
            "validation_seconds": median([float(r.get("seconds") or 0) for _, r in rows
                                          if r.get("check") == "validation"]),
            "max_turns": sum("max_turns" in s for s in stops),
            "timeouts": sum("timeout" in s for s in stops), "models": models}


def run_log_lines() -> list[str]:
    """The run log's lines, oldest first: its backup `run-log.jsonl.1` before the live log, so a roll never hides history. A part that cannot be read is skipped."""
    lines = []
    for path in (failure_log.home() / "run-log.jsonl.1", failure_log.home() / "run-log.jsonl"):
        try:
            lines += path.read_text(encoding="utf-8").splitlines()
        except OSError:
            pass
    return lines


def json_objects(lines):
    """The JSON objects among LINES, in order. A line that is not one is skipped."""
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            yield row


def run_log_rows() -> list[dict]:
    """The run log's JSON object rows, oldest first."""
    return list(json_objects(run_log_lines()))


def logged_spend(story: str, slug: str) -> float:
    """Dollars the run log's cost rows hold for a story of repo `slug`, reader reviews included, so its spend toward BACKSTOP survives a new drain.
    shortcut: a row that names no repo counts for every repo, and a row older than the log's one backup is not read; upgrade when a story is capped by either."""
    total = 0.0
    for row in run_log_rows():
        if row.get("story") in (story, f"{story}-review") and row.get("slug", slug) == slug and not row.get("reader_failed"):  # as in SPEND
            total += float(row.get("cost_usd") or 0)
    return total


@functools.lru_cache(maxsize=None)
def engine_commit() -> str:
    """The commit of the OliverCode checkout this process runs, read once so a checkout that moves under a long drain never renames its code. '' when git cannot say."""
    return gitfiles.out(OC_ROOT, "rev-parse", "HEAD", timeout=10).strip()


def append_run_log(row: dict) -> None:
    """Append one JSON row to the run log with the commit that wrote it, unless the row names its
    own, rolling the log first. A log that cannot be written never stops a loop."""
    try:
        path = failure_log.home() / "run-log.jsonl"
        roll(path, summary=True)
        line = json.dumps({"commit": engine_commit(), **row})
        failure_log.append_private(path, line + "\n")
    except OSError:
        pass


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
    return {"session_id": exc.session_id, "stop": "timeout", "stderr": str(exc), "usage": used, "usage_unknown": not used.get("model")}


def log_round(story: str, n: int, model_name: str, reply: dict, why: str = "", reader_failed: bool = False,
              kind: str = "overhead") -> None:
    """Append one JSON line for a model call to the run log in the OliverCode home folder: the CLI's own usage, cost, stop reason and write time.
    `kind` is 'build', 'read', or 'overhead' for every other call, and `session` is the call's Claude Code session id, left out when none is known, as on an older row.
    A log that cannot be written never stops a loop."""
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
    else:
        SPEND[owner] = SPEND.get(owner, 0.0) + float(reply.get("cost_usd") or 0)
    if reply.get("usage_unknown"):
        row["usage_unknown"] = True  # its 0 tokens are a gap, not a count
    if why:
        row["route"] = why  # the rule that chose the model the build started on
    append_run_log(row)


STORY_SIZE: dict[str, str] = {}  # story -> its board Size, set when the drain claims it, so every later row carries it
STORY_SLUG: dict[str, str] = {}  # story -> its repo's 'owner/name', set when the drain claims it, so every cost row names it
SPEND: dict[str, float] = {}  # story -> dollars its rounds and reader reviews have cost: read from the run log at each claim, then added to by every round
STAGE_START: dict[str, float] = {}  # story -> when its current stage began, so each row says how long the stage before it took


def log_stage(story: str, repo: str, stage: str, started_at: float | None = None, reason: str = "", **extra) -> None:
    """Append one stage row to the run log: claimed, building, validating, queued, landing, landed,
    stopped or run-end (a drain's last row, with `extra` counts). `at` is when the stage began
    and `seconds` is how long the
    stage before it took, counted from `started_at` (default: when this story's previous stage began). Status reads these rows for what is building."""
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
                  system: str = SYSTEM) -> dict:
    """One round's builder call, resumed in the same session up to RESUME_LIMIT times when it stops
    on a turn cap or a timeout. SO_FAR holds the loop's 'rounds' (this one), 'tokens' and 'summary'.
    A failed call returns the loop's result, with 'done'. A call that exited 0 returns
    'claude_session', 'tokens' and 'summary'."""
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
            log_round(session, n, model_name, {**timed_out(exc, began), "resumed": resumes > 0},
                      why=why, kind="build")
            if resumes == RESUME_LIMIT or not exc.session_id:
                again = f" It was resumed {resumes} times and ran past the limit again."
                return failed(f"{exc}{again if resumes else ''}")
            tell(f"Round {n}: {exc} Resuming the same session.")
            claude_session, resumes = exc.session_id, resumes + 1
            prompt = CONTINUE.format(why="it ran past the time limit")
            continue
        except (model.ModelError, OSError, subprocess.SubprocessError) as exc:
            return failed(str(exc), rounds=max(n - 1, 0))
        reply = {**reply, "resumed": resumes > 0}
        total = reply.get("cost_usd") or 0.0
        if total > 0 and total >= earlier:  # a resumed session reports its total, earlier rows too
            reply["cost_usd"] = total - earlier
        tokens += reply["tokens"]
        claude_session = reply["session_id"] or claude_session
        log_round(session, n, model_name, reply, why=why, kind="build")
        summary = reply["text"]
        tell(f"Round {n}: {summary.strip()[:300]}")
        if limit := usage_limit(reply):  # a restart would hit the same limit
            return failed(f"{USAGE_LIMIT_REASON}: {exit_reason(reply, n, resumes)}", **limit)
        if reply["code"] == 0:
            return {"claude_session": claude_session, "tokens": tokens, "summary": summary}
        if reply.get("stop") not in RESUMABLE or resumes == RESUME_LIMIT or not claude_session:
            return failed(exit_reason(reply, n, resumes))
        tell(f"Round {n}: claude stopped on {reply['stop']}. Resuming the same session.")
        prompt = CONTINUE.format(why=f"the CLI stopped on {reply['stop']}")
        earlier, resumes = total, resumes + 1


def after_pass(task: str, cwd: str, session: str, tail: str, run, say, model_name: str,
               review_mode: str, ahead: str, gate, first_finding: str, so_far: dict, rewrite: bool = False, held_at: str = "",
               returns: int = 0) -> dict:
    """What follows a passed validation: no reader for a routine story, unless a risky path calls
    for one, else a fresh reader of the commits. Returns the loop's result, with 'done', or
    {'finding'} when a fix session is due."""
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
                            f"origin/{default_branch(cwd)}..HEAD").strip()
    again = {"brief": REREAD_BRIEF, "since": held_at, "earlier": first_finding} if first_finding and held_at else {}
    verdict = review(task, cwd, session, f"{tail}\n\nThe commit messages:\n{messages}",
                     run=run, say=say, model_name=reader_for(model_name), rewrite=rewrite, **again)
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


def plan_first(task: str, cwd: str, session: str, run, say, tell, model_name: str, why: str, turns: int, system: str, post) -> dict:
    """The plan step of an L or XL story, logged as round 0: the builder's model plans with read-only tools, `post` publishes the plan and a fresh
    reader checks it against the story. Returns the loop's result, with 'done', when either call fails, else {'prompt', 'tokens'} for the first build
    round, whose prompt holds the plan and any findings. `post` publishes the findings too, since a later build reads them there and plans nothing."""
    so_far = {"rounds": 0, "tokens": 0, "summary": ""}
    planned = build_attempt(functools.partial(run, allowed_tools=READER_TOOLS), PLAN_ASK.format(task=task), cwd, session, model_name, "", why,
                            tell, so_far, turns, system)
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


def run_loop(task: str, cwd: str | Path, session: str, model_name: str = "",  # shortcut: "" stays for tests that stub the CLI, make it required when they pass a model
             run=None, check=None, say=print, why: str = "", review_mode: str = "full", repo: str = "", gate=None, rewrite: bool = False, post=None) -> dict:
    """{'done': bool, 'reason': str, 'rounds': int, 'tokens': int, 'summary': str}, plus 'stuck' when two rounds in a row failed validation the same way or
    changed nothing in the worktree, the latter with 'idle', or when a round left no commit and no changed file, which adds 'no_commit', and 'capped' when the story's spend reached BACKSTOP. 'split' marks a struggling story that stops before the hard backstop: a reader
    returned findings a second time, in any wording, which also adds 'held' with the latest finding and 'earlier' with the first. A reader that gave
    no verdict twice adds 'reader_failed' with the cause. Either way nothing is pushed. A builder or reader that fails on a usage limit ends the loop
    with 'usage_limit', and 'reset' in epoch seconds when the message names one that can be read.
    `run` and `check` default to model.run_cli and validate. `why` is the rule that chose the model, which the run log records.
    `review_mode` `full` sends every commit to a fresh reader before it lands, and the drain selects `none` for routine stories, which are still read when their commits
    change a risky path.
    `gate(cwd)` runs before the reader and returns the landing's refusal of the commit, or ''. A refusal adds 'refused' and starts no reader.
    `rewrite` gives each round REWRITE_TURNS, each call REWRITE_TIMEOUT seconds and the reader the whole diff.
    An L or XL story is planned and the plan read before its first code, once: a branch that holds a commit or a changed file, and a story whose plan
    was already read, start with the build. `post(text)` publishes the plan."""
    run, check, tell = run or model.run_cli, check or (validate), story_say(say, session)
    size = re.search(r"\bSize: (XS|S|M|L|XL)\b", task)  # a larger story gets more turns a round
    turns = SIZE_TURNS.get(size.group(1) if size else "", BUILD_TURNS)
    if rewrite:
        turns, run = REWRITE_TURNS, functools.partial(run, timeout=REWRITE_TIMEOUT)
    system = f"{SYSTEM}\n\n{standard.text('build')}"
    cwd, prompt, claude_session, tokens, summary = str(cwd), task, "", 0, ""
    checked = validation_command(cwd) is not None
    start, failures, last, n = model_name, 0, None, 0  # `last` is the failure_key of the previous round's failed validation
    first_finding = held_at = ""  # the reader's findings that earned this build's one reader fix session, and the commit it held
    finding_returns = 0  # how many times the reader has already returned findings on this build, read against SPLIT_RETURNS
    commits, made = 0, 0  # commits the plan numbers, and the branch's commits when the last round ended
    idle = 0  # rounds in a row that left HEAD and the uncommitted work as they found them
    unplanned = (bool(size) and size.group(1) in ("L", "XL") and not planned_before(session) and not gitfiles.changed_paths(cwd)
                 and gitfiles.out(cwd, "rev-list", "--count", f"origin/{default_branch(cwd)}..HEAD").strip() in ("", "0"))
    while True:  # a failure that changed earns another fix session on the same worktree
        spent = SPEND.get(session, 0.0)
        if spent >= BACKSTOP:  # a story whose failures keep changing still ends
            from lib import cmd_status  # local import: cmd_status reads this module
            return {"done": False, "capped": True, "reason": f"Spend ${spent:.2f} ({cmd_status.PRICE_NOTE}) reached the backstop of ${BACKSTOP:.2f}, so no further round starts.",
                    "rounds": n, "tokens": tokens, "summary": summary}
        if unplanned:
            planned = plan_first(task, cwd, session, run, say, tell, start, why, turns, system, post)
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
                              so_far, turns, system)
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
        ahead = gitfiles.out(cwd, "rev-list", "--count", f"origin/{default_branch(cwd)}..HEAD").strip()  # validation makes no commit, so one count serves the round
        # `idle` here means HEAD and the files are as the round found them, so a builder that moved HEAD, such as by landing, is still checked
        if idle and not gitfiles.changed_paths(cwd) and ahead == "0":
            return {"done": False, "stuck": True, "no_commit": True, "reason": f"The builder finished with no commit on the branch and changed no file, so nothing is validated. Its reason: {summary.strip()[:2000] or 'none'}",
                    "rounds": n, "tokens": tokens, "summary": summary}
        if repo:
            log_stage(session, repo, "validating")
        passed, tail = check(cwd)
        if passed and ahead.isdigit() and int(ahead) < commits and int(ahead) > made:  # a planned commit is left: the next one starts fresh and no reader runs yet
            made = int(ahead)
            tell(f"Round {n}: commit {made} of {commits} planned passed. The next starts a fresh session.")
            log = gitfiles.out(cwd, "log", "--oneline", f"origin/{default_branch(cwd)}..HEAD").strip()
            prompt, claude_session = f"{prompt}\n\nThe commits so far:\n{log}\n\nBuild the next planned commit only.", ""
            continue
        if passed:
            so_far = {"rounds": n, "tokens": tokens, "summary": summary}
            outcome = after_pass(task, cwd, session, tail, run, say, model_name, review_mode, ahead,
                                 gate, first_finding, so_far, rewrite, held_at, finding_returns)
            if "done" in outcome:
                return outcome
            tell(f"Round {n}: the reader found a problem. "
                 "A fix session, then the reader reads again.")
            first_finding, last = outcome["finding"], None  # validation passed in between
            finding_returns += 1
            held_at = gitfiles.out(cwd, "rev-parse", "HEAD").strip()
            review_mode = "full"  # a fix round that undoes the risky change is still read again
            prompt, claude_session = review_brief(task, cwd, first_finding), ""
            continue
        failures += 1
        tell(f"Round {n}: validation failed.")
        failure = tail.key if isinstance(tail, Tail) else failure_key(tail)  # a plain string, such as a timeout's, is its own whole output
        if failure == last:
            repeated = sorted(line for line in failure if "FAIL" in line or "BLOCKED" in line) or sorted(failure)
            return {"done": False, "stuck": True, "reason": f"Stuck: rounds {n - 1} and {n} failed validation the same way, so no further round starts. "
                    f"The tree is as the last round left it. Repeated: {'; '.join(repeated)[:600] or 'no output'}", "rounds": n, "tokens": tokens, "summary": summary}
        last = failure
        prompt, claude_session = fix_brief(task, cwd, tail), ""  # a fresh session: the builder's context and its expired cache are not carried over
