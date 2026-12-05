"""OliverCode's own agent loop: Claude Code headless does the work, OliverCode owns the rounds around it.

The builder session runs `claude -p` on the task and exits at its commit. The runner then runs the repo's own validation directly, outside any session. A pass goes to the commit gate, which runs before the reader. A failure starts one short fix session whose brief is the story, the diff and the last 60 lines of the gate (#888). Each later failure that differs from the last round's earns another. The loop
stops when validation passes, when a builder ends with no commit and no changed file, when two rounds in a row change nothing in the worktree or fail validation the same way, when the fresh reader returns findings a second time, when the story's spend reaches BACKSTOP, when `claude` exits with an error or when
the caller's gate refuses the commit ahead of the reader, and a stopped loop leaves the working tree as it is. The model's tools run under the installed pretool guards, and the repo's commit gates run on every commit it makes.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import re
import shlex
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from lib import failure_log, gitfiles, model, run_scope, smoke_runner, usage_sessions, validated
from lib.local_config import OC_ROOT, setting
from lib.validate_gates import PROGRESS

# what the CLI says when the account's allowance is spent (#1299, #1677). A limit is named by its kind, so a full context never matches.
# shortcut: a wording Claude Code adds later is missed, add it here when a drain runs past it
USAGE_LIMIT = re.compile(r"(?:usage|session|weekly|\d+-hour|opus|sonnet) limit"
                         r"|^[ \t]*(?:You['’]ve (?:hit|reached) your|You['’]re out of (?:usage credits|extra usage)|Your org is out of usage)", re.I | re.M)
USAGE_LIMIT_REASON = "Claude usage limit reached"
RESET_EPOCH = re.compile(r"\|[ \t]*(\d{10})\b")
# 'resets 3pm (Europe/London)' or 'resets Oct 6 at 1:30pm (America/New_York)'. shortcut: a reset with no zone is unreadable, upgrade when the CLI prints one
RESET_AT = re.compile(r"\bresets(?:\s+at)?\s+(?:(?P<month>[a-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:,?\s+(?P<year>\d{4}))?(?:,|\s+at)?\s+)?"
                      r"(?P<hour>\d{1,2})(?::(?P<minute>\d\d))?\s*(?P<half>[ap]m)?\s*\((?P<zone>[^()\n]+)\)", re.I)
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
RESUMABLE = ("max_turns", "timeout")  # stops that leave a healthy session worth one more round (#877)
CONTINUE = "Your session stopped before you finished ({why}). Continue from where you left off, commit by explicit path and stop."
TAIL_LINES = 60
TAIL_CHARS = 6000
DIFF_LIMIT = 40_000
VALIDATE_TIMEOUT = 3600
DEFAULT_MODEL = "sonnet"  # builders run on Sonnet; Opus is for design judgment and cold review
LADDER = ("haiku", "sonnet", "opus")
BACKSTOP = 12.00  # dollars any story may spend, reader reviews included and carried across drains, before no further round starts: three times the old M ceiling (#1513)
COST_CEILING = {"XS": 1.00, "S": 2.00, "M": 4.00}  # the per-size cost status measures landed stories against; it stops no build (#1513)
RESTART_ROUND = 3  # a story whose last build reached this round starts its next build one level up (#1015)
# unittest's and pytest's lines that name a failing test
FAILED_TEST = re.compile(r"^(?:(?:FAIL|ERROR): (\w+ \([\w.]+\).*)|FAILED (\S+::\S+))", re.M)
# what differs between two runs of one failure: dates and times, durations, addresses and temporary paths
VARYING = re.compile(r"\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?)?|\b\d\d:\d\d:\d\d(?:\.\d+)?"
                     r"|\b\d+(?:\.\d+)? ?(?:ms|s|seconds?)\b|\b0x[0-9a-fA-F]+|(?:/private)?/(?:var/folders|tmp)/[^\s'\":]+")
READER = "sonnet"  # the least capable model that reads a commit: no story is read by anything weaker (#1015)
RISKY_FILES = ("cmd_land.py", "cmd_drain.py", "agent_loop.py", "log_action.py", "complete_story.py")  # landing, claims, gates and the loop itself (#1026)
RISKY_DIRS = ("core/hooks", "scripts/hooks")
RISKY_LIBS = tuple(f"scripts/lib/{n}.py" for n in ("policy", "main_checkout", "placement", "repo_gates", "repo_state", "gh_budget"))  # they decide what a guard allows (#1760)
SYSTEM = ("When you wait for a result, end your turn and never poll: every wait re-reads the whole context. Before you commit, run every test file that imports a module you changed and fix any failure. "
          "Run affected unittest files together, in parallel, from the repo root: "
          f"`python3 {shlex.quote(smoke_runner.__file__)} . FILE...`. Other tests keep the repo's own command. "
          "Commit by explicit path and stop: the runner runs the repo's validation and lands the commit, so run neither. A refused call says why: "
          "change your approach and never look for a way around a gate. End with one short summary.")
VERDICT_FIRST = "Your verdict is the first line of your reply, with no progress note before it."
TAKEN_BACK = re.compile(r"\bI (?:cannot|can not|can['’]t|won['’]t|will not|don['’]t|do not) (?:pass|give (?:it |this )?(?:a )?pass)\b|\bPASS is not the verdict\b", re.I)
READER_SYSTEM = ("You are a fresh reader of one story's commit. You check the story, the diff and the test output you are given, answer as the brief asks, "
                 "and change nothing. Read or search the worktree only to settle a point the diff alone cannot. " + VERDICT_FIRST)
READER_TOOLS = "Read,Grep,Glob"  # read-only, so the reader can open the file a diff calls into (#1079)
READER_TURNS = 20  # room for the lookups and the answer on the first attempt, since a read stopped on the cap is paid for twice (#1079, #1717)


NO_VALIDATION_FIX = "add scripts/validate.sh, or an npm validate or check script, and name it in the repo's CLAUDE.md."
NO_VALIDATION = f"The repo has no validation command to run. Fix: {NO_VALIDATION_FIX}"


def validation_command(cwd: str | Path) -> list[str] | None:
    """The repo's own validation command, or None when it has none this loop can run (#1012): scripts/validate.sh, then an
    `npm run NAME` that CLAUDE.md names and package.json defines, then an npm validate or check script."""
    root = Path(cwd)
    if (root / "scripts" / "validate.sh").is_file():
        return ["bash", "scripts/validate.sh"]
    try:
        scripts = json.loads((root / "package.json").read_text(encoding="utf-8")).get("scripts", {})
    except (OSError, ValueError, AttributeError):
        return None
    try:
        text = (root / "CLAUDE.md").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        text = ""
    for name in re.findall(r"npm run ([\w:.-]+)", text):
        if name in scripts:
            return ["npm", "run", name]
    for name in ("validate", "check"):
        if name in scripts:
            return ["npm", "run", name]
    return None


def origin_of(path: str | Path) -> str:
    """'owner/name' of a checkout's origin remote, lower-cased, or '' when it has none."""
    ran = subprocess.run(["git", "-C", str(path), "remote", "get-url", "origin"], capture_output=True, text=True)
    url = ran.stdout.strip().removesuffix(".git") if ran.returncode == 0 else ""
    return url.replace(":", "/").split("github.com/")[-1].lower() if url else ""


def is_engine_repo(path: str | Path) -> bool:
    """True when `path` is any checkout of the repository OliverCode runs from (#1293)."""
    found = origin_of(path)
    return bool(found) and found == origin_of(OC_ROOT)


def default_branch(cwd: str | Path) -> str:
    """The branch a story starts from and lands on: the owner's engineBranch for an OliverCode checkout (#1293), else origin/HEAD, else the first of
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


TIMED_OUT = 124  # the exit validate_gates.py gives when a run passes its time budget, and the code a runner timeout gets here (#1436)
# smoke_runner's lines for the test processes it holds, and for the tests it ran
PROCESSES = re.compile(r"^\s*Test processes at once: (\d+), set by (.+)$", re.M)
TESTS_RAN = re.compile(r"^\s*Ran (\d+) tests across", re.M)


TURN_MARK = "OLIVERCODE_VALIDATION_TURN"  # set in a validation's environment, so a validation started inside it takes no turn (#1714)
TURN_PAUSE = 1  # seconds between a waiting run's tries


def turns() -> int:
    """How many validations this computer runs at once: the smaller of its cores and its GB of memory, each divided by 8 and rounded down, from 1 to 4 (#1714)."""
    try:
        gb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // 2**30
    except (ValueError, OSError, AttributeError):  # memory that cannot be read gets one turn
        gb = 0
    return max(1, min((os.cpu_count() or 1) // 8, gb // 8, 4))


def busiest() -> str:
    """The three processes using the most CPU with their percentages, and whether this run's own processes are among them, or "" when ps cannot be read."""
    ran = subprocess.run(["ps", "-Ao", "pid=,ppid=,pcpu=,comm="], capture_output=True, text=True)
    rows = [r.split(None, 3) for r in ran.stdout.splitlines() if len(r.split(None, 3)) == 4]
    parent = {int(r[0]): int(r[1]) for r in rows}
    def ours(pid):
        while pid > 1 and pid != os.getpid():
            pid = parent.get(pid, 0)
        return pid == os.getpid()
    top = sorted(rows, key=lambda r: -float(r[2]))[:3]
    if not top:
        return ""
    names = ", ".join(f"{Path(r[3]).name} {float(r[2]):.0f}%" for r in top)
    return f"{names}; " + ("OliverCode's own processes are among them" if any(ours(int(r[0])) for r in top) else "OliverCode's own processes are not among them")


@contextlib.contextmanager
def turn(say=print):
    """Hold one of this computer's validation turns, a lock file in the OliverCode home, while the block runs (#1714). Yields (the seconds it waited,
    the environment the validation runs in). While every turn is held it says so once and tries each file again, without blocking, until one is free.
    The system frees a turn when its holder dies. A run inside another validation, or with no home to write, takes none."""
    held = began = None
    if TURN_MARK not in os.environ:
        try:
            folder = failure_log.home() / "validate-turns"
            folder.mkdir(parents=True, exist_ok=True)
            while not (held := next(filter(None, (smoke_runner.lock_slot(folder / f"turn-{n}") for n in range(turns()))), None)):
                if began is None:
                    began = time.monotonic()
                    load = f" The load is above the core count. Busiest: {busiest()}." if os.getloadavg()[0] > (os.cpu_count() or 1) else ""  # #2091
                    say(f"Validation is waiting: every validation turn on this computer is held.{load}", flush=True)
                time.sleep(TURN_PAUSE)
        except OSError:
            pass
    try:
        yield 0.0 if began is None else time.monotonic() - began, {**os.environ, TURN_MARK: "1"}
    finally:
        if held:
            held.close()


def validate_code(cwd: str | Path, started=None) -> tuple[int, str]:
    """(exit code, the end of its output, both streams merged as land logs them, so two runs of one failure compare equal (#1481)). A pass is recorded for the worktree's tree, so land reuses it and never runs the same validation again.
    The run holds a validation turn, and its time limit and seconds count from there. `started` is called at that point (#1714)."""
    command = validation_command(cwd)
    if command is None:
        return 1, NO_VALIDATION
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
            log_validation(cwd, waited, time.monotonic() - began, TIMED_OUT, stopped, exc.output if isinstance(exc.output, str) else "")
            return TIMED_OUT, stopped
        seconds, tail = time.monotonic() - began, gate_tail(ran.stdout)
        if ran.returncode == 0:
            validated.record(Path(cwd))
        log_validation(cwd, waited, seconds, ran.returncode, tail, ran.stdout)
        return ran.returncode, tail


def _story_of(cwd: str | Path) -> str:
    """'story-N' for a worktree on branch story/N, else ''."""
    branch = re.fullmatch(r"story/(\d+)", gitfiles.out(cwd, "branch", "--show-current", timeout=10).strip())
    return f"story-{branch[1]}" if branch else ""


def log_validation(cwd: str | Path, waited: float, seconds: float, code: int, tail: str, output: str) -> None:
    """Append the run-log row of one validation (#1702). A figure that cannot be read is left out, never written as zero. Its `check` key and its lack of
    `stage`, `round`, `review` and `repo` keep it out of what reads stories, runs and spend."""
    from lib import cmd_drain  # imported here because cmd_drain imports this module
    row = {"check": "validation", "at": failure_log.stamp(), "waited": int(waited), "seconds": int(seconds), "exit": code}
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
        row["failing_line"] = cmd_drain.failing_line(tail)[:300]
    append_run_log(row)


def validate(cwd: str | Path, started=None) -> tuple[bool, str]:
    """(passed, the end of its output). `started` is as in validate_code."""
    code, tail = validate_code(cwd, started)
    return code == 0, tail


class Tail(str):
    """The end of a failed gate's output, with the whole output as `whole` (#1602) and its failure_key as `key`, since the cut can drop what tells two failures apart (#1513)."""

    key: frozenset[str]
    whole: str


def gate_tail(output: str) -> Tail:
    """The last TAIL_LINES lines of a gate's output, which is all a fix session sees of the failure (#888)."""
    tail = Tail("\n".join(output.strip().splitlines()[-TAIL_LINES:])[-TAIL_CHARS:])
    tail.key, tail.whole = failure_key(output), output
    return tail


def comparable(lines) -> frozenset[str]:
    """Lines as two rounds' failures are compared (#1513): in no order, with timestamps and the rest of VARYING left out."""
    return frozenset(filter(None, (VARYING.sub("", line).strip() for line in lines)))


def failure_key(output: str) -> frozenset[str]:
    """What one failed validation is compared to the last by (#1513): the names of every failing test in its output, or its last TAIL_LINES whole
    lines when it names none, gate progress and timing lines aside."""
    if named := [a or b for a, b in FAILED_TEST.findall(output)]:
        return comparable(named)
    lines = [line for line in output.strip().splitlines() if not line.startswith((PROGRESS, "validate: gates took"))]
    return comparable(lines[-TAIL_LINES:])


def tree_state(cwd: str | Path) -> tuple[str, str] | None:
    """(HEAD, the tree of the working files) of a worktree, which a round that commits or edits changes, or None when git cannot say (#1531)."""
    if not (head := gitfiles.out(cwd, "rev-parse", "HEAD")):
        return None
    try:
        return head, validated.working_tree(Path(cwd))
    except (OSError, subprocess.CalledProcessError):
        return None


def branch_diff(cwd: str | Path, cut: bool = True) -> str:
    """The story's whole diff against origin's default branch, cut at DIFF_LIMIT characters with a marker that names the files it cut (#1015) unless
    `cut` is False, or '' when git cannot give it."""
    ran = subprocess.run(["git", "-C", str(cwd), "diff", f"origin/{default_branch(cwd)}...HEAD"], capture_output=True, text=True)
    if ran.returncode != 0:
        return ""
    return cut_diff(ran.stdout) if cut else ran.stdout


def cut_diff(full: str) -> str:
    """The diff, or its first DIFF_LIMIT characters followed by the files the cut left unseen in full, so no reader passes a diff it did not see (#1015)."""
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
    """The brief of the one short fix session: the story, its diff and the end of the failing gate, and nothing from the builder's session (#888)."""
    return (f"The runner validated your story's commit and a gate failed. Fix what it reports and commit by explicit path, then stop: the runner validates and lands again.\n\n"
            f"{story_and_diff(task, cwd)}\n\nThe last {TAIL_LINES} lines of the failing gate:\n{tail}")


def risky_paths(files) -> list[str]:
    """The paths that touch landing, claims, gates, hooks or what a guard allows (#1026): a file named in RISKY_FILES or RISKY_LIBS, or anything under RISKY_DIRS."""
    hits = []
    for path in files:
        name = path.rstrip("/")
        if name in RISKY_LIBS or name.rsplit("/", 1)[-1] in RISKY_FILES or any(name == d or name.startswith(d + "/") for d in RISKY_DIRS):
            hits.append(path)
    return hits


def changes_risky(cwd: str | Path) -> bool:
    """True when the branch's commits change a risky path (#1760), or git cannot say. A folder with no git has nothing to land."""
    if not (Path(cwd) / ".git").exists():
        return False
    ran = gitfiles.run(cwd, "diff", "--no-renames", "--name-only", "-z", f"origin/{default_branch(cwd)}...HEAD")
    return ran.returncode != 0 or bool(risky_paths(ran.stdout.split("\0")))


def review_mode(size: str, labels=(), files=(), priority: str = "") -> str:
    """Return the safe review lane: full for substantial or risky work, none for routine XS/S work (#1015).

    Every story still runs repository validation and commit gates. A fresh reader is required for medium-or-larger work,
    design, security and P0 work, and changes to the runner's safety boundary. Keeping this decision here gives every runner
    caller the same conservative policy.
    """
    names = {(l.get("name") if isinstance(l, dict) else l or "").lower() for l in labels or []}
    if size not in ("XS", "S") or names & {"design", "security"} or priority == "P0" or risky_paths(files):
        return "full"
    return "none"


def route(size: str, labels=(), files=(), priority: str = "") -> tuple[str, str]:
    """(model, reason) a story starts on (#890, #1026). Only a story labeled design takes the largest. A story labeled security, M and L take the middle. XS and S take the
    smallest unless their Files area touches a risky path, or their priority is P0, which take the middle. The reason names the rule."""
    names = {(l.get("name") if isinstance(l, dict) else l or "").lower() for l in labels or []}
    if "design" in names:
        return LADDER[-1], "labeled design"
    if "security" in names:
        return LADDER[1], "labeled security"
    if size not in ("XS", "S"):
        return LADDER[1], f"size {size}"
    if risky := risky_paths(files):
        return LADDER[1], f"its Files area touches {', '.join(risky)}"
    if priority == "P0":
        return LADDER[1], "priority P0"
    return LADDER[0], f"size {size} with no risky path or P0 priority"


def escalate(model_name: str, failures: int) -> str:
    """One level up the ladder after a second failed validation, and the same model before that or when the name is not on the ladder."""
    if failures < 2 or model_name not in LADDER:
        return model_name
    return LADDER[min(LADDER.index(model_name) + 1, len(LADDER) - 1)]


def restart_model(session: str, base: str) -> str:
    """The model a story's next build starts on (#1015): one level above `base` when its last build reached RESTART_ROUND, which the run log keeps,
    so an escalation survives a restart. `base` for a story whose last build did not get that far, or whose log cannot be read. A build the reader
    failed on is left out, so the build before it still decides (#1489)."""
    reached = before = 0
    slug = STORY_SLUG.get(session)  # rows of another repo's same-numbered story are left out (#1860)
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
    """The model that reads a story's commit (#1015): the builder's own model when it is Sonnet or larger, else Sonnet, so a Haiku build is never read by a weaker reader."""
    return LADDER[max(LADDER.index(READER), LADDER.index(builder) if builder in LADDER else 0)]


BLOAT = ("an assertion on text no code prints", "a test that repeats another test's guard", "an assertion that pins prose and not behavior",
         "a parameter only a test passes", "a test in another module's file", "a block copied from another function")  # the six patterns the audit confirmed most (#2093)
REVIEW_BRIEF = ("You are a fresh reader. You get the story, the diff and the test output below, and you may read and search the worktree. Check that the diff does what the "
                "story's scenarios say, breaks nothing and keeps the builder rules on simplicity, callers, tests, docs and sharing. Report such a miss only "
                "when you can name its file. An added test that repeats what another test checks is such a miss: name both tests. Name each added line that matches one of these as a finding: " + "; ".join(BLOAT) + ". The size of an addition is not itself a finding. A scenario about wording or a removal that the commit proves with a live command, such as a search that finds no trace, needs no test, so do not report the missing test; still report a logic scenario no test covers. Never report style, and never ask to cut a safety check. When the diff alone cannot settle a point, such as whether a "
                "helper it calls exists, open the file and check: a doubt you did not check is not a finding. If the diff says it was cut, read the files it names. When the story has a `Removes tests:` line, "
                "confirm for each test it names that the removed test only checked wording or that another test covers what it checked, opening that test "
                "to see. A named removal that was neither, or that you cannot confirm, is a finding. Answer PASS on the first line "
                "when it does. Otherwise list each finding on its own line with the file and what is wrong. " + VERDICT_FIRST + "\n\nThe story:\n{task}\n\nThe diff:\n{diff}\n\nThe test output:\n{tail}")


def review_brief(task: str, cwd: str | Path, finding: str) -> str:
    """The brief of the one fix session a reader's finding earns: the story, its diff and the finding, and nothing from the builder's session (#975)."""
    return ("You are a new session, not the story's builder. A fresh reader checked the story's commit and reports the findings below. Fix every finding "
            "in one commit by explicit path and stop: the runner validates and the reader reads the commit again.\n\n"
            f"{story_and_diff(task, cwd)}\n\nThe reader's finding:\n{finding}")


def verdict_line(text: str, answers: str) -> tuple[str, str]:
    """(the verdict line, the text after it) of a reader's reply, or ('', '') when it gives none (#1477). The verdict opens the first line, or is the whole
    second line after one line of progress note. `answers` is a regex of the verdicts, matched in lower case with each run of markdown and punctuation read as one space."""
    lines = text.strip().splitlines()
    for k, i in enumerate([i for i, line in enumerate(lines) if line.strip()][:2]):
        word = re.sub(r"[^a-z0-9#]+", " ", lines[i].lower()).strip()
        if (re.fullmatch if k else re.match)(rf"(?:{answers})\b", word):
            return word, "\n".join(lines[i + 1:]).strip()
    return "", ""


def story_say(say, session: str):
    """`say` with each line of a story's message starting `HH:MM:SS #N`, so builds side by side stay apart in one log (#1552). A session that is no story's, such as bug intake's, is said as it is."""
    if not (story := re.fullmatch(r"story-(\d+)", session)):
        return say
    return lambda text: say("\n".join(f"{time.strftime('%H:%M:%S')} #{story[1]} {line}" for line in text.splitlines()))


def reset_time(said: str, now: float | None = None) -> int | None:
    """The epoch seconds a usage-limit message names as its reset, or None when it names none that can be read (#1677): an epoch after `|`, else the
    next moment after `now` that matches the time, or the date and time, after `resets`, in the zone in brackets."""
    if epoch := RESET_EPOCH.search(said):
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
        today = datetime.fromtimestamp(time.time() if now is None else now, ZoneInfo(found["zone"].strip()))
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
    """{'usage_limit': True} for a failed reply that names a usage limit, with 'reset' in epoch seconds when it names one that can be read, else {} (#1299, #1677)."""
    said = f"{reply.get('text') or ''}\n{reply.get('stderr') or ''}"
    if not reply.get("code") or not USAGE_LIMIT.search(said):
        return {}
    reset = reset_time(said)
    return {"usage_limit": True, **({} if reset is None else {"reset": reset})}


def review(task: str, cwd: str | Path, session: str, tail: str, run=None, say=print, model_name: str = READER,
           max_turns: int = READER_TURNS, attempts: int = 2, brief: str = REVIEW_BRIEF) -> dict:
    """One fresh headless reader on the diff, the story and the test output (#891). Only a PASS verdict that the reply never takes back passes (#1015, #1477).
    A cut diff doubles the first attempt's turns (#1550). A reader that exits non-zero or replies with nothing is asked once more, with twice the
    stopped attempt's turns after a stop on the turn cap, and a second failure returns verdict 'none' with its cause, so nothing is pushed. Every attempt gets a run-log row (#1489).
    A reply that fails on a usage limit gets no second attempt, and its 'none' verdict adds what `usage_limit` reads from it (#1677).
    `brief` swaps the question: bug intake asks about a failure, not a diff (#1371).
    No reader starts when the run log's last verdict for this story on a diff of the same hash is a PASS, and the log records the reuse (#1549).
    Returns {'verdict': 'pass' | 'findings' | 'none', 'text': str} and appends one line for it to the run log."""
    run, tell = run or model.run_cli, story_say(say, session)
    kind = "read" if brief == REVIEW_BRIEF else "overhead"  # any other question is the drain's own, not a read of the story's commit (#1660)
    full = branch_diff(cwd, cut=False) if "{diff}" in brief else ""
    # the uncut diff is hashed, so a change past the cut is read again, with the repo, since two repos reuse a story number (#1481)
    key = hashlib.sha256(f"{STORY_SLUG.get(session, '')}\n{full}".encode()).hexdigest() if full else ""
    if key and passed_before(session, key):
        log_review(session, "pass", "", diff=key, reused=True)
        tell("Review: pass, reused from an earlier read of the same diff.")
        return {"verdict": "pass", "text": "PASS"}
    diff = cut_diff(full)
    prompt = brief.format(task=task, diff=diff, tail=tail)
    failure, turns = "", max_turns * 2 if len(diff) > DIFF_LIMIT else max_turns  # only a cut diff is longer than the limit, and its reader has files to open
    limit: dict = {}
    for attempt in range(1, attempts + 1):
        began = time.time()
        try:
            reply = run(prompt, str(cwd), allowed_tools=READER_TOOLS, max_turns=turns, session=f"{session}-review", system=READER_SYSTEM, model=model_name)
        except (model.ModelError, OSError, subprocess.SubprocessError) as exc:
            failure = str(exc)
            reply = timed_out(exc, began) if isinstance(exc, model.ModelTimeout) else {"stderr": failure}
        else:
            text = (reply.get("text") or "").strip()
            if reply.get("code", 0) == 0 and text:
                verdict = "pass" if verdict_line(text, "pass")[0] and not TAKEN_BACK.search(text) else "findings"
                log_round(f"{session}-review", attempt, model_name, reply, kind=kind)
                log_review(session, verdict, text, **({"diff": key} if key else {}))
                tell(f"Review: {verdict}." + ("" if verdict == "pass" else f" {text[:300]}"))
                return {"verdict": verdict, "text": text}
            failure = exit_reason(reply, attempt, unit="attempt") if reply.get("code", 0) != 0 else "The reader replied with nothing."
        if reply.get("stop") == "max_turns":
            turns *= 2
        log_round(f"{session}-review", attempt, model_name, reply, reader_failed=True, kind=kind)
        tell(f"Review: no verdict on attempt {attempt}. {failure}")
        if limit := usage_limit(reply):  # a second attempt would hit the same limit (#1677)
            break
    log_review(session, "none", failure)
    return {"verdict": "none", "text": failure, **limit}


LOG_CAP = 262144  # bytes a log grows to before it rolls (#1429)


def roll(path: Path, keep: Path | None = None) -> None:
    """Move a log over LOG_CAP to its one backup `<name>.1`, so the next append starts a small live log. With `keep`, the backup it replaces first moves into
    that folder under a name no later roll overwrites (#1607). A log that cannot be moved, or whose backup cannot be kept, is left as it is."""
    try:
        if path.stat().st_size <= LOG_CAP:
            return
        backup = path.with_name(path.name + ".1")
        if keep is None:
            os.replace(path, backup)
            return
        with failure_log.locked(path):  # two writers that roll at once would push a new backup over the one just made
            if path.stat().st_size <= LOG_CAP:
                return
            if backup.exists():
                keep.mkdir(mode=0o700, exist_ok=True)
                os.link(backup, keep / f"{path.name}.{time.time_ns()}")  # a link fails on a taken name, where a rename would overwrite it
            os.replace(path, backup)
    except OSError:
        pass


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
    """Dollars the run log's cost rows hold for a story of repo `slug`, reader reviews included, so its spend toward BACKSTOP survives a new drain (#1481).
    shortcut: a row that names no repo counts for every repo, and a row older than the log's one backup is not read; upgrade when a story is capped by either."""
    total = 0.0
    for row in run_log_rows():
        if row.get("story") in (story, f"{story}-review") and row.get("slug", slug) == slug and not row.get("reader_failed"):  # as in SPEND (#1489)
            total += float(row.get("cost_usd") or 0)
    return total


@functools.lru_cache(maxsize=None)
def engine_commit() -> str:
    """The commit of the OliverCode checkout this process runs, read once so a checkout that moves under a long drain never renames its code. '' when git cannot say."""
    return gitfiles.out(OC_ROOT, "rev-parse", "HEAD", timeout=10).strip()


def append_run_log(row: dict) -> None:
    """Append one JSON row to the run log with the commit that wrote it, unless the row names its own, rolling the log first and keeping the older backup in
    the backups folder (#1607). A log that cannot be written never stops a loop."""
    try:
        path = failure_log.home() / "run-log.jsonl"
        roll(path, path.parent / "backups")
        line = json.dumps({"commit": engine_commit(), **row})
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def log_review(story: str, verdict: str, text: str, **extra) -> None:
    """Append the reader's pass or findings for a story to the run log, with `extra` such as the hash of the diff it read. A log that cannot be written never stops a loop."""
    append_run_log({"story": story, "review": verdict, "findings": "" if verdict == "pass" else text[:2000],
                    "at": failure_log.stamp(), **extra})


def passed_before(story: str, key: str) -> bool:
    """True when the run log's last verdict for a story on the diff hashed as `key` is a PASS, so a findings verdict is never reused (#1549)."""
    last = ""
    for row in run_log_rows():
        if row.get("story") == story and row.get("diff") == key:
            last = row.get("review")
    return last == "pass"


def start_size(session_id: str, projects: Path | None = None) -> int | None:
    """The context size of a session's first call (#976): the input, cache read and cache write tokens on the first assistant line of its transcript.
    Only that line is read, so the start size costs no pass over the whole session. None when the transcript or its usage is not there."""
    path = usage_sessions.transcript(session_id, projects)
    if path is None:
        return None
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for row in json_objects(fh):
                message = row.get("message") or {}
                usage = message.get("usage") or {}
                if message.get("role") == "assistant" and usage:
                    return sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    except OSError:
        return None
    return None


def timed_out(exc: model.ModelTimeout, began: float) -> dict:
    """The reply of a run stopped at its time limit (#1553). The CLI printed no usage, so it is summed from the session's transcript, from BEGAN to now, which leaves
    a resumed session's other runs out. 'usage_unknown' marks a run whose transcript gives no assistant message to sum."""
    path = usage_sessions.transcript(exc.session_id)
    used = usage_sessions.usage_between(path, began, time.time()) if path else {}
    return {"session_id": exc.session_id, "stop": "timeout", "stderr": str(exc), "usage": used, "usage_unknown": not used.get("model")}


def log_round(story: str, n: int, model_name: str, reply: dict, start_tokens: int | None = None, why: str = "", reader_failed: bool = False,
              kind: str = "overhead") -> None:
    """Append one JSON line for a model call to the run log in the OliverCode home folder: the CLI's own usage, cost, stop reason and write time, and on a session's first round the tokens it started with (#878, #987).
    `kind` is 'build', 'read', or 'overhead' for every other call, and `session` is the call's Claude Code session id, left out when none is known, as on an older row (#1660).
    A log that cannot be written never stops a loop."""
    usage = reply.get("usage") or {}
    row = {"story": story, "round": n, "kind": kind, "model": model_name, "input": usage.get("input", 0), "output": usage.get("output", 0),
           "cache_read": usage.get("cache_read", 0), "cache_write": usage.get("cache_write", 0), "cost_usd": reply.get("cost_usd"),
           "stop": reply.get("stop", ""), "stderr_tail": reply.get("stderr", ""), "resumed": bool(reply.get("resumed")),
           "settings": reply.get("settings", ""),  # which setup ran, so the two start sizes can be compared (#911)
           "at": failure_log.stamp()}  # when the row was written, so a stall shows as no newer row (#987)
    if reply.get("session_id"):
        row["session"] = reply["session_id"]
    if STORY_SIZE.get(story):
        row["size"] = STORY_SIZE[story]
    owner = story.removesuffix("-review")
    if STORY_SLUG.get(owner):
        row["slug"] = STORY_SLUG[owner]  # which repo's story this cost is, since two repos reuse a number (#1481)
    if reader_failed:
        row["reader_failed"] = True  # its cost is logged and never counts toward BACKSTOP (#1489)
    else:
        SPEND[owner] = SPEND.get(owner, 0.0) + float(reply.get("cost_usd") or 0)
    if reply.get("usage_unknown"):
        row["usage_unknown"] = True  # its 0 tokens are a gap, not a count (#1553)
    if start_tokens is not None:
        row["start_tokens"] = start_tokens
    if why:
        row["route"] = why  # the rule that chose the model the build started on (#1026)
    append_run_log(row)


STORY_SIZE: dict[str, str] = {}  # story -> its board Size, set when the drain claims it, so every later row carries it (#1301)
STORY_SLUG: dict[str, str] = {}  # story -> its repo's 'owner/name', set when the drain claims it, so every cost row names it (#1481)
SPEND: dict[str, float] = {}  # story -> dollars its rounds and reader reviews have cost: read from the run log at each claim, then added to by every round (#1318, #1481)
STAGE_START: dict[str, float] = {}  # story -> when its current stage began, so each row says how long the stage before it took (#1291)


def log_stage(story: str, repo: str, stage: str, started_at: float | None = None, reason: str = "", **extra) -> None:
    """Append one stage row to the run log: claimed, building, validating, landing, landed, stopped or run-end (a drain's last row, with `extra` counts). `at` is when the stage began and `seconds` is how long the
    stage before it took, counted from `started_at` (default: when this story's previous stage began). Status reads these rows for what is building (#1291)."""
    now = time.time()
    began = now if stage == "claimed" else (started_at if started_at is not None else STAGE_START.get(story, now))
    STAGE_START[story] = now
    row = {"story": story, "repo": repo, "stage": stage, "at": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "seconds": int(max(0, now - began))}
    if reason:
        row["reason"] = reason[:300]
    if STORY_SIZE.get(story):
        row["size"] = STORY_SIZE[story]
    if STORY_SLUG.get(story):
        row["slug"] = STORY_SLUG[story]  # which repo's story moved, since two repos reuse a number (#1664)
    row.update(extra)
    append_run_log(row)


def exit_reason(reply: dict, n: int, resumed: bool = False, unit: str = "round") -> str:
    """Why a round or a reader attempt ended in a non-zero exit, with the CLI's own stop reason and the tail of its stderr, so the run log and the story comment can be diagnosed (#877)."""
    why = f"claude exited {reply['code']} in {unit} {n}"
    if reply.get("stop"):
        why += f", stop reason {reply['stop']}"
    if resumed:
        why += " after one resume"
    why += "."
    tail = (reply.get("stderr") or "").strip()
    return why + (f" stderr: {tail[-300:]}" if tail else "")


def run_loop(task: str, cwd: str | Path, session: str, max_turns: int = 30, model_name: str = "",
             run=None, check=None, say=print, why: str = "", review_mode: str = "full", repo: str = "", gate=None) -> dict:
    """{'done': bool, 'reason': str, 'rounds': int, 'tokens': int, 'summary': str}, plus 'stuck' when two rounds in a row failed validation the same way or
    changed nothing in the worktree, the latter with 'idle' (#1531), or when a round left no commit and no changed file (#1582), which adds 'no_commit' (#1793), and 'capped' when the story's spend reached BACKSTOP (#1513). A reader that returns findings a second time, in any wording, adds 'held' with the latest finding and 'earlier' with the first (#975, #1548), and a reader that gave
    no verdict twice adds 'reader_failed' with the cause (#1489). Either way nothing is pushed. A builder or reader that fails on a usage limit ends the loop
    with 'usage_limit', and 'reset' in epoch seconds when the message names one that can be read (#1299, #1677).
    `run` and `check` default to model.run_cli and validate. `why` is the rule that chose the model, which the run log records (#1026).
    `review_mode` is `full` for the historical direct-run behavior, and the drain selects `none` for routine stories, which are still read when their commits
    change a risky path (#1760).
    `gate(cwd)` runs before the reader and returns the landing's refusal of the commit, or ''. A refusal adds 'refused' and starts no reader (#1551)."""
    run, check, tell = run or model.run_cli, check or (validate), story_say(say, session)
    model_name = model_name or os.environ.get("OLIVERCODE_MODEL") or DEFAULT_MODEL
    cwd, prompt, claude_session, tokens, summary = str(cwd), task, "", 0, ""
    checked = validation_command(cwd) is not None
    start, failures, last, n = model_name, 0, None, 0  # `last` is the failure_key of the previous round's failed validation
    first_finding = ""  # the reader's findings that earned this build's one reader fix session (#1548)
    idle = 0  # rounds in a row that left HEAD and the uncommitted work as they found them (#1531)
    while True:  # a failure that changed earns another fix session on the same worktree (#1513)
        spent = SPEND.get(session, 0.0)
        if spent >= BACKSTOP:  # a story whose failures keep changing still ends (#1513)
            from lib import cmd_status  # local import: cmd_status reads this module
            return {"done": False, "capped": True, "reason": f"Spend ${spent:.2f} ({cmd_status.PRICE_NOTE}) reached the backstop of ${BACKSTOP:.2f}, so no further round starts.",
                    "rounds": n, "tokens": tokens, "summary": summary}
        n += 1
        if repo and n > 1:
            log_stage(session, repo, "building")  # a fix round is building time again (#1291)
        model_name = escalate(start, failures)
        resumed, earlier, before = False, 0.0, tree_state(cwd)  # `earlier` is the cost the stopped row logged for the session this round resumes
        while True:
            began = time.time()
            try:
                reply = run(prompt, cwd, max_turns=max_turns, session=session, system=SYSTEM, model=model_name, resume=claude_session)
            except model.ModelTimeout as exc:  # the session survives a timeout, so it is resumed once (#877)
                log_round(session, n, model_name, {**timed_out(exc, began), "resumed": resumed}, why=why, kind="build")
                if resumed or not exc.session_id:
                    return {"done": False, "reason": f"{exc} It was resumed once and ran past the limit again." if resumed else str(exc),
                            "rounds": n, "tokens": tokens, "summary": summary}
                tell(f"Round {n}: {exc} Resuming the same session once.")
                claude_session, prompt, resumed = exc.session_id, CONTINUE.format(why="it ran past the time limit"), True
                continue
            except (model.ModelError, OSError, subprocess.SubprocessError) as exc:
                return {"done": False, "reason": str(exc), "rounds": n - 1, "tokens": tokens, "summary": summary}
            reply = {**reply, "resumed": resumed}
            if (reply.get("cost_usd") or 0) > 0 and reply["cost_usd"] >= earlier:  # a resumed session reports its total, the stopped row's cost included (#1759)
                reply["cost_usd"] -= earlier
            tokens += reply["tokens"]
            claude_session = reply["session_id"] or claude_session
            log_round(session, n, model_name, reply, start_size(reply["session_id"]) if n == 1 and not resumed else None, why=why, kind="build")
            summary = reply["text"]
            tell(f"Round {n}: {summary.strip()[:300]}")
            if limit := usage_limit(reply):  # a restart would hit the same limit (#1299)
                return {"done": False, **limit, "reason": f"{USAGE_LIMIT_REASON}: {exit_reason(reply, n, resumed)}",
                        "rounds": n, "tokens": tokens, "summary": summary}
            if reply["code"] != 0 and reply.get("stop") in RESUMABLE and not resumed and claude_session:
                tell(f"Round {n}: claude stopped on {reply['stop']}. Resuming the same session once.")
                prompt, resumed, earlier = CONTINUE.format(why=f"the CLI stopped on {reply['stop']}"), True, reply.get("cost_usd") or 0.0
                continue
            break
        if reply["code"] != 0:
            return {"done": False, "reason": exit_reason(reply, n, resumed), "rounds": n, "tokens": tokens, "summary": summary}
        idle = idle + 1 if before and tree_state(cwd) == before else 0  # a state git cannot read counts as progress
        if idle == 2:  # ahead of the validation and the reader, so no model call follows (#1531)
            return {"done": False, "stuck": True, "idle": True, "reason": f"Stuck: rounds {n - 1} and {n} changed nothing in the worktree, so no further round starts.",
                    "rounds": n, "tokens": tokens, "summary": summary}
        if not checked:
            return {"done": False, "reason": f"The model finished, but nothing checked the result. {NO_VALIDATION}", "fatal": True,
                    "rounds": n, "tokens": tokens, "summary": summary}
        if not Path(cwd).exists():  # the builder landed the story and its worktree is gone, so there is nothing left to validate (#877)
            return {"done": True, "reason": "The story landed during the round, so its worktree is gone and validation is skipped.",
                    "rounds": n, "tokens": tokens, "summary": summary}
        # `idle` here means HEAD and the files are as the round found them, so a builder that moved HEAD, such as by landing, is still checked
        if idle and not gitfiles.changed_paths(cwd) and gitfiles.out(cwd, "rev-list", "--count", f"origin/{default_branch(cwd)}..HEAD").strip() == "0":
            return {"done": False, "stuck": True, "no_commit": True, "reason": f"The builder finished with no commit on the branch and changed no file, so nothing is validated. Its reason: {summary.strip()[:2000] or 'none'}",
                    "rounds": n, "tokens": tokens, "summary": summary}
        if repo:
            log_stage(session, repo, "validating")
        passed, tail = check(cwd)
        if passed:
            from lib import intake  # local import: intake imports this module
            if review_mode == "none" and not intake.removed_tests(task) and not changes_risky(cwd):  # a declared test removal is read whatever the lane (#1484)
                return {"done": True, "reason": "The repo's validation passes; routine story review is covered by validation and commit gates.",
                        "rounds": n, "tokens": tokens, "summary": summary}
            review_mode = "full"  # a fix round that undoes the risky change is still read again (#1760)
            # the commit count, not an empty branch_diff: commits that cancel out would still land, so they are read, as is a count git cannot give
            if gitfiles.out(cwd, "rev-list", "--count", f"origin/{default_branch(cwd)}..HEAD").strip() == "0":
                return {"done": True, "reason": "The repo's validation passes, and there is no commit on the branch to read.",  # done: the drain's landing step decides (#1547)
                        "rounds": n, "tokens": tokens, "summary": summary}
            if gate and (refused := gate(cwd)):  # the free check runs before the paid one (#1551)
                return {"done": False, "refused": refused, "reason": refused, "rounds": n, "tokens": tokens, "summary": summary}
            verdict = review(task, cwd, session, tail, run=run, say=say, model_name=reader_for(model_name))
            if verdict.get("usage_limit"):  # ahead of the reader's failure, so the story counts none (#1677)
                return {"done": False, **{k: verdict[k] for k in ("usage_limit", "reset") if k in verdict},
                        "reason": f"{USAGE_LIMIT_REASON}, so nothing is pushed and the branch is kept in {cwd}: {verdict['text']}",
                        "rounds": n, "tokens": tokens, "summary": summary}
            if verdict["verdict"] == "none":  # the reader failed twice, so nothing lands, and its failure is no finding (#1015, #1489)
                return {"done": False, "reader_failed": verdict["text"], "reason": f"The reader failed, so nothing is pushed: {verdict['text']}",
                        "rounds": n, "tokens": tokens, "summary": summary}
            if verdict["verdict"] == "findings":
                if first_finding:  # readers reword every time, so a second findings verdict holds whatever it says (#1548)
                    return {"done": False, "stuck": True, "held": verdict["text"], "earlier": first_finding,
                            "reason": f"Stuck: the fresh reader returned findings a second time, so nothing is pushed: {verdict['text'][:300]}",
                            "rounds": n, "tokens": tokens, "summary": summary}
                first_finding, last = verdict["text"], None  # validation passed in between, so the next failure repeats nothing
                tell(f"Round {n}: the reader found a problem. A fix session, then the reader reads again.")
                prompt, claude_session = review_brief(task, cwd, verdict["text"]), ""
                continue
            return {"done": True, "reason": "The repo's validation passes.", "rounds": n, "tokens": tokens, "summary": summary}
        failures += 1
        tell(f"Round {n}: validation failed.")
        failure = tail.key if isinstance(tail, Tail) else failure_key(tail)  # a plain string, such as a timeout's, is its own whole output
        if failure == last:
            repeated = sorted(line for line in failure if "FAIL" in line or "BLOCKED" in line) or sorted(failure)
            return {"done": False, "stuck": True, "reason": f"Stuck: rounds {n - 1} and {n} failed validation the same way, so no further round starts. "
                    f"The tree is as the last round left it. Repeated: {'; '.join(repeated)[:600] or 'no output'}", "rounds": n, "tokens": tokens, "summary": summary}
        last = failure
        prompt, claude_session = fix_brief(task, cwd, tail), ""  # a fresh session: the builder's context and its expired cache are not carried over (#888)
