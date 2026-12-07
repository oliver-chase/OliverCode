"""Launcher command `drain`: `olivercode drain REPO` works a repo's open stories until none remain."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from lib import agent_loop, backlog_setup, cli, cmd_dispatch, cmd_land, cmd_owner, failure_log, gh_budget, gitfiles, intake, local_config, model, policy, run_lock, run_scope, storage, validated
from lib.open_issues import fetch as fetch_open, owner_gated, priority, rank
from lib.validate_gates import PROGRESS
from lib.local_config import BACKLOG_CONFIG, LOCAL_BACKLOG_CONFIG, OC_ROOT, backlog_config, has_backlog_config
from lib import placement
from lib.placement import config as placement_config

import batch_project  # noqa: E402  cmd_dispatch puts the backlog skill's scripts on the path
import log_action  # noqa: E402

MOST = 1_000_000  # the largest number an option takes, so no end time overflows a date and no cap is endless
HOLD_WAIT_MAX = 3600  # a GitHub hold that ends within this many seconds is waited out instead of ending the run
HELD_NOTE = " The fresh reader held this story. Fix its latest finding on this branch, unless a later commit already did:\n{finding}\n"
FULL_WAITS = 12  # five-minute waits for another repo's run to free a builder before a full machine ends the drain
RECHECK = 240  # seconds between picks while stories build or land, so a newly Ready story is claimed within five minutes
START_GAP = 120  # seconds from a drain's last builder start before it adds another to the ones it holds
HOLD_REPORT = 600  # seconds a load hold lasts before the run report states it
EPIC = re.compile(intake.FIELDS_LINE + r".*?Work type:\s*epic", re.IGNORECASE | re.MULTILINE)  # the fields line only: a scenario may quote an epic's fields


OPEN_SHOWN = 10  # the open stories the drain lists, highest priority first
HEARTBEAT = 1800  # seconds without a notification before the drain says it is still running
last_notice = time.monotonic()  # the monotonic clock at the last notification, which the heartbeat waits out


def notify(text: str) -> None:
    """One macOS notification for the owner. A missing osascript, or the suite's guard standing in for it, sends nothing and the run goes on."""
    global last_notice
    last_notice = time.monotonic()
    script = f'display notification "{text.replace(chr(92), "").replace(chr(34), chr(39))}" with title "OliverCode drain"'
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


AUDIT_SCRIPTS = OC_ROOT / "skills" / "audit" / "scripts"
UNREAD = re.compile(r"^Unread:\s*(.*)$", re.I | re.M)  # the last line of a reader's reply: `Unread: none` or the files it did not finish


def is_audit(issue: dict) -> bool:
    """An audit story: its title starts with Audit and it names the audit skill."""
    return (issue.get("title") or "").lower().startswith("audit") and "audit skill" in (issue.get("body") or "").lower()


NO_AREA = "it names no Files area"
LARGE = ("L", "XL")  # the text Sizes one builder cannot take
HELD = "Held by the fresh reader"  # how a held comment starts, and FINDING what its finding follows, so the next build can read it back
FINDING = "\n\nFinding:\n"
IDLE = "Drain stopped for the owner:"  # how the comment on a story whose rounds changed nothing starts
REFUSED = "Landing refused, so this story waits in Backlog:"  # a landing no retry can pass, followed by the gate's text from the land log
JUDGED = "Judged by a second reviewer"  # how a judgement comment starts: it quotes a reviewer, so no drain reads a cause from it
POLICY = "Stopped by the policy"  # how the comment, and so the stopped row, of a story a policy ask stopped starts
CONFLICTED = "The branch still conflicts with"  # opens the reason of a build that ended on a conflict
SAVED = "Builder stopped without landing, and its work is kept on branch"  # how the comment on a story with saved partial work starts
GONE = "is not a valid command"  # what `olivercode` prints for a command it no longer has
MET = "the work was already met"  # the run log's reason for a story closed on its builder's report
REPORT_BRIEF = ("You are a fresh reader. A builder made no commit and says the story's work is already met. The story may close on its report below only when "
                "the report holds, for every scenario of the story, a line starting `Run output:` followed by output of a run that proves that scenario. Read or "
                "search the worktree to check what the report claims. Answer PASS on the first line when every scenario is proven. Otherwise name each unproven "
                "scenario on its own line and say why. " + agent_loop.VERDICT_FIRST + "\n\nThe story:\n{task}\n\nThe builder's report:\n{tail}")
WAYS_OUT = ("Your commit was refused. Fix it in this round, by one of two ways: restore each removed assertion in the file and test named, or add the "
            "`Removes assertions: file::test` (or `Removes tests:`) line that names it to the story, which you do by ending your reply with that line, with the file in the Files area.")  # the builder's one second round
NO_RUN_OUTPUT = "Your report has no line starting `Run output:`. Run the story's own tests and paste the real output on such a line, and for a removed name paste the output of a search that finds no trace of it on another."
UNPROVEN = "Your report was not accepted. For each scenario below, run it now and paste the real output on a line starting `Run output:`."
AGAIN = "Your last build of this story stopped, and this is its one more round in this run. Fix what stopped it. The stop:"  # the brief of a stopped story's one retry
END_ENV = "OLIVERCODE_DRAIN_END_FILE"  # names the file that holds a drain's end time, such as 2026-11-29T18:00, in the owner's zone unless it names one
END_REACHED = "The end time was reached."  # in the run-end row's reason, which `watch --until-exit` reads
STOPPED_ENV = "OLIVERCODE_DRAIN_STOPPED"  # hands a restarted drain its stopped stories, as JSON of number to text mark
SPEND_ENV = "OLIVERCODE_DRAIN_SPEND"  # hands a restarted drain when the first one started and the spend recorded since, as JSON
SPEND_LOCK = threading.Lock()  # builder threads and the drain's loop each read the spend, and no row may count twice
# Lines that differ between two runs of one failure or say nothing of it: validate_gates' timings, land's own closing lines and the smoke banner
NOISE = (PROGRESS, "=== validate: never started", "validate: gates took", "=== validate: python smoke tests FAILED", "--- validate failed", "RESULT ")
SMOKE_SUMMARY = re.compile(r"Ran \d+ tests across \d+ modules, \d+ failed: (.+)")  # smoke_runner's line naming the failed modules
UNITTEST_HEADING = re.compile(r"^={70}\n((?:FAIL|ERROR): .+)$", re.M)  # unittest's heading over a failed or errored test, which a printed line lacks


class NotTheStorys(RuntimeError):
    """A failed validation the story did not cause, so it counts no failure and starts no restart. The message is the failing line, `key` is where the
    run's state keeps the story and `cause` is what its comment says."""

    key = cause = ""


class CommandGone(NotTheStorys):
    """A failed validation called a command that no longer exists. The fault is in the code that ran it."""

    key, cause = "gone", "validation calls a command that is gone"


class BaseFails(NotTheStorys):
    """The base branch fails validation with the story's own failing line, so the fault is in the branch or the machine."""

    key, cause = "base", "the base branch fails validation with the same failing line"


def drain_env() -> dict:
    """The environment of a process the runner starts that writes to GitHub: it names the drain's lane."""
    return {**os.environ, gh_budget.LANE_ENV: "drain"}


def validate_twice(cwd: str | Path, story: int = 0, tests=()) -> tuple[int, str]:
    """agent_loop.validate_code (of `tests` alone, when given), run once more when it runs out of time, so a busy computer costs one more run. The log says so for `story`."""
    code, tail = agent_loop.validate_code(cwd, **({'tests': tests} if tests else {}))
    if code == agent_loop.TIMED_OUT:
        if story:
            print(f"#{story}: validation ran out of time and runs again.", flush=True)
        code, tail = agent_loop.validate_code(cwd, **({'tests': tests} if tests else {}))
    return code, tail


def failing_line(tail: str) -> str:
    """The line a story's failed validation and the base's are compared by: the headings of every test unittest reports failed or errored in the whole
    output of the last run. With none, the last line that says FAIL or BLOCKED or names the failed smoke modules, since a gate that passed may print
    after the one that failed, else the last line. Timing lines are left out, and the smoke line loses its counts.
    shortcut: a failure with no heading beside named tests, such as a crashed module, is left out, upgrade when a story is held for one the base lacks."""
    runs = re.split(r"^--- validate failed", getattr(tail, "whole", tail), flags=re.M)  # land's log ends each of its runs with this marker
    if named := UNITTEST_HEADING.findall(runs[-2:][0]):
        return ", ".join(sorted(agent_loop.comparable(named)))
    lines = []
    for line in (raw.strip() for raw in tail.splitlines()):
        if not line or line.startswith(NOISE):
            continue
        if smoke := SMOKE_SUMMARY.match(line):  # a story that adds tests changes the counts and how a module is split
            line = "smoke tests FAILED: " + ", ".join(sorted({name.split("#")[0] for name in smoke[1].split(", ")}))
        lines.append(line)
    return ([line for line in lines if "FAIL" in line or "BLOCKED" in line] or lines or ["validation failed"])[-1]


def text_mark(issue: dict) -> str:
    """A digest of the story's title and body, which differs once either is edited."""
    return hashlib.sha256(f"{issue.get('title')}\n{issue.get('body')}".encode()).hexdigest()


def skip_reason(issue: dict, repo: Path | None = None) -> tuple[str, str]:
    """(kind, why) drain does not start an open story now, or ("", "") when it may. The kind is "size" for a text Size of L or XL, else "other". Only a Ready story of the repo's own people with a board Size and a
    Files area is built."""
    if not cmd_dispatch.own_people(issue):  # ahead of NO_AREA, so no model reads it to add a Files area
        return "other", cmd_dispatch.OUTSIDER
    if owner_gated(issue):
        return "other", "it is owner-gated"
    needs = [] if issue.get("status") == "Ready" else [f"Status Ready (it is {issue.get('status') or 'empty'})"]
    if not issue.get("size"):
        needs.append("a Size of XS, S or M (it has none)")
    if needs:  # every missing card field in one line, so one round of edits is enough
        return "other", f"it needs {' and '.join(needs)}; set {'both' if len(needs) > 1 else 'it'} on its card in the repo's Project"
    if (size := intake.size_of(issue)) in LARGE:  # the text's Size routes the builder, so it also decides the refusal
        return "size", f"its Size is {size}, so drain skips it until its Size is XS, S or M"
    area = intake.files_area(issue.get("body") or "")
    if not area:
        return "other", NO_AREA
    if wide := intake.folders(area, repo):
        return "other", f"its Files area names the folder {wide[0]}, which would hold every other story back; name the files instead"
    return "", ""


def past_end(io, state: dict, say=print) -> bool:
    """True once the time in the run's end-time file has passed. Each call reads the file again, so a moved time counts at the next check. A file
    that cannot be read or holds no time leaves the last time read in force, and the run says so once. A run with no end-time file never ends this way."""
    if not (path := state.get("end_file")):
        return False
    try:
        at = datetime.fromisoformat(Path(path).read_text(encoding="utf-8").strip())
        state["end"] = at.replace(tzinfo=at.tzinfo or local_config.zone()).timestamp()
    except (OSError, ValueError, OverflowError) as exc:
        if not state.get("end_unread"):
            state["end_unread"] = True
            say(f"The end time was not read from {path}: {exc}. The last time read, if any, still holds.")
    return "end" in state and io.now() >= state["end"]


def clear_leftovers(io, say=print) -> None:
    """Remove what runs leave, say what was removed, and in one line why a removal failed. A failure changes nothing else about the run."""
    try:
        problems = io.clear_leftovers()
    except Exception as exc:  # noqa: BLE001 -- a cleanup never changes a run's result
        say(f"Cleanup failed: {' '.join(f'{type(exc).__name__}: {exc}'.split())}")
        return
    say(f"Cleanup removed {'; '.join(p.removed for p in problems if p.removed) or 'nothing'}.")
    if failed := [p.text for p in problems if not p.fixed]:
        say(f"Cleanup failed: {' '.join('; '.join(failed).split())}")


def at_cap(state: dict, say=print) -> str:
    """The sentence that says the drain reached its cap, with the spend recorded since it started, else "". The first call that finds it so says
    it. A heads down run's drain holds no spend record, so only the run's cap applies to it."""
    if not (record := state.get("spend")):
        return ""
    from lib import cmd_headsdown, cmd_status  # both import this module
    with SPEND_LOCK:
        cmd_headsdown.read_spend(record, state["counted"])
        if record["spent"] >= record["cap"]:
            first = "capped" not in state
            state["capped"] = f"{cmd_headsdown.CAP_REACHED} ${record['spent']:.2f} of ${record['cap']:.2f} ({cmd_status.PRICE_NOTE})."
            if first:
                say(f"No new story starts. {state['capped']}")
    return state.get("capped", "")


def low_disk(io, state: dict, say=print) -> str:
    """The free space, such as '4.2 GB', while it is under DISK_FLOOR, else "". The first time a run finds it so, the removals run once and the space
    is read again. A read that fails counts as room."""
    free = io.free_space()
    if free is not None and free < storage.DISK_FLOOR and not state.get("disk_cleared"):
        state["disk_cleared"] = True
        clear_leftovers(io, say)
        free = io.free_space()
    return storage.readable(free) if free is not None and free < storage.DISK_FLOOR else ""


def limit_stop(state: dict) -> str:
    """The notification's sentence for a drain that stopped at a usage limit, with the reset when one was read. It promises no restart."""
    resets = f", which resets {local_config.local_time(state['reset'], '%b %-d at %-I:%M %p %Z')}" if "reset" in state else ""
    return f"Drain stopped at the Claude usage limit{resets}."


def is_epic(issue: dict) -> bool:
    names = [str(l.get("name", "") if isinstance(l, dict) else l).lower() for l in issue.get("labels") or []]
    return "epic" in names or bool(EPIC.search(issue.get("body") or ""))


def new_state() -> dict:
    return {"closed": [], "blocked": [], "sessions": 0, "tokens": 0, "skipped": {}, "why": {}}


def waiting_line(state: dict) -> str:
    """Which landed stories still wait on GitHub's write limit and until when, or "". It names no story and calls none failed."""
    held = len(state.get("waiting", {}))
    until = gh_budget.blocked_until("rest")
    if not held:
        return ""
    when = f" until about {time.strftime('%-I:%M %p', time.localtime(until))}" if until else ""
    return f" {held} of them {'waits' if held == 1 else 'wait'} on GitHub's write limit{when} and {'closes' if held == 1 else 'close'} in order after it."


def skipped_summary(skipped: dict, repo: str) -> str:
    """The run-end sentences naming how many stories the run did not start for each kind of reason and where each reason is read, or '' when it started every one it met. `skipped` maps a story number to its kind."""
    labels = {"blocker": "blocked by an open story", "owner": "owner-gated", "size": "too large to build and not split", "claimed": "already claimed", "other": "not ready to build"}
    counts = [f"{n} {labels[k]}" for k in labels if (n := sum(1 for v in skipped.values() if v == k))]
    return f" Not started: {', '.join(counts)}. `olivercode watch {repo} --until-exit` says why." if counts else ""


class Io:
    """Every outside effect of a drain. Tests replace the methods; the defaults use REST, git, the headless loop and `olivercode land`."""

    unread = ""  # why the last board read failed, empty when it did not
    reread = False  # True makes the next board read skip the shared copy, which can be ten minutes old
    hold_since, hold_cause, hold_told = None, "", ""  # when the load hold began, its cause, and the report line once it lasts HOLD_REPORT
    last_start = float("-inf")  # the monotonic clock at this run's last builder start
    base_output = ""  # the whole output of the latest failed base check

    def __init__(self, repo: Path, slug: str, agent: str = "drain", runner=None, parallel: int | None = None):
        self.repo, self.slug, self.agent, self.runner, self.parallel = repo, slug, agent, runner, parallel
        self.resumed: dict[int, str] = {}  # story number -> the resume note for a branch an earlier session left
        self.fetched: set[int] = set()  # stories whose origin fetch this run already made, so a story costs one fetch
        self.claim_start: dict[int, float] = {}  # story number -> when this run claimed it, never refreshed
        self.claimed_at: dict[int, float] = {}  # story number -> when its claim comment was last posted, so a long build refreshes it
        self.claim_lock = threading.Lock()  # the heartbeat's refresh and a builder's release both write dispatch-claims.json, so a released story is not held again
        self.said: dict[int, str] = {}  # story number -> its last comment, which is the reason a stopped row records
        self.saved: set[int] = set()  # stories whose card goes to Backlog: a stopped builder's work was committed to story/N, its rounds changed nothing, its landing was refused, or its build ended on a conflict
        self.built_at: dict[int, str] = {}  # story number -> the stamp its current builder started, which bounds the policy asks it can hit
        self.fixes: dict[int, str] = {}  # story number -> the base's failing line it carries, so that failure counts as its own

    def gh(self, args: list[str]):
        """`gh` through the runner a caller injected, else the shared one that honors the GitHub hold."""
        return (self.runner or cmd_dispatch.gh)(args)

    def api(self, args: list[str]):
        """`gh api` with `args`, the callable the log_action and intake helpers take."""
        return self.gh(["api", *args])

    def write_refusal(self) -> str:
        """Why this run may write nothing in its repo, or "" when it may."""
        return log_action.write_refusal(self.slug, self.repo, self.api)

    def write(self, args: list[str]):
        """One REST write through `gh`, recorded in the drain's share and never refused for it, since a refused comment or reopen would leave a landed
        story wrong. While REST is held nothing is sent, so nothing is recorded. A claim or release comment reserves its own write instead."""
        if not gh_budget.refusal("rest"):
            gh_budget.record_write("drain")
        return self.gh(args)

    def branch(self) -> str:
        """The repo's default branch, which every ancestry and count check reads."""
        return agent_loop.default_branch(self.repo)

    def now(self) -> float:
        """The clock a drain's end time is compared with."""
        return time.time()

    def code_head(self) -> str:
        """The commit OliverCode's own checkout is on, which is the code a drain started now would run, or "" when git cannot say."""
        ran = subprocess.run(["git", "-C", str(OC_ROOT), "rev-parse", "HEAD"], capture_output=True, text=True)
        return ran.stdout.strip() if ran.returncode == 0 else ""

    def update_checkout(self) -> bool:
        """Run `olivercode update` on the installed checkout, True when it succeeded."""
        return subprocess.run([sys.executable, str(OC_ROOT / "scripts" / "olivercode"), "update"], capture_output=True, text=True).returncode == 0

    def checkout_blocker(self) -> str:
        """Why the installed checkout cannot take a landing, or "" when it can. A clean checkout that is behind origin is updated; one with tracked edits, or off main,
        gets one owner question naming the edited files, since the drain discards nothing.
        shortcut: every tracked edit is read as the owner's, upgrade when the drain writes edits to its own checkout."""
        from lib import maintain
        behind, state = maintain.main_checkout_lag(OC_ROOT, fetch=True, branch=agent_loop.default_branch(OC_ROOT))  # the install's own branch, which is staging here and not main
        if state == "clean" and behind:
            return "" if self.update_checkout() else "`olivercode update` failed on the installed checkout"
        if state == "edited" or (behind and state != "unknown"):
            files = ", ".join(gitfiles.out(OC_ROOT, "diff", "--name-only", "HEAD").split()) or state
            why = f"the installed checkout is {state} ({files}) and cannot take a landing"
            cmd_owner.add(self.agent, f"Drain waits on you: {why}. Commit or discard the edits, then run `olivercode update`.", key="checkout-blocked")
            return why
        return ""

    def validation(self) -> list[str] | None:
        """The repo's own validation command, which a story needs before a builder starts."""
        return agent_loop.validation_command(self.repo)

    def base_failure(self, fresh: bool = False, story: int = 0) -> str:
        """The failing line of the validation's output when it fails on a worktree of origin's default branch, else "". A tree with a recorded pass is not validated again unless `fresh`, since an old pass says nothing about the machine now, and a timeout is rerun once and then read as unknown. The log says when the validation starts and how it ended, or that a recorded pass answered, and names `story` when its failed validation is what asked. A failed check saves its whole output to a file the closing line names.
        shortcut: a base that cannot be fetched or checked out counts as passing, upgrade when a drain needs to stop on an unreadable base."""
        git = ["git", "-C", str(self.repo)]
        if subprocess.run([*git, "fetch", "-q", "origin", self.branch()], capture_output=True, text=True).returncode:
            return ""
        folder = placement_config().worktrees  # under repoRoot's worktrees folder, where the temp folder's size slowed the check 12-fold
        folder.mkdir(parents=True, exist_ok=True)
        wt = Path(tempfile.mkdtemp(prefix=f"{self.repo.name}-base-", dir=folder))
        try:
            if subprocess.run([*git, "worktree", "add", "--detach", "-f", str(wt), f"origin/{self.branch()}"], capture_output=True, text=True).returncode:
                return ""
            cmd_land.prepare_worktree(wt, self.repo)
            if agent_loop.validation_command(wt) is None:
                return ""
            if not fresh and validated.is_validated(validated.working_tree(wt)):  # land recorded a full pass for this tree, so nothing is learned by running it again
                print(f"Base validation: the recorded pass for origin/{self.branch()}'s tree was used.")
                return ""
            why = f"to compare it with #{story}'s failed validation" if story else "before any new builder starts"
            print(f"Validating the base, origin/{self.branch()}, {why}.")
            began = time.monotonic()
            code, tail = validate_twice(wt)
            if code == agent_loop.TIMED_OUT:  # a slow machine is not a red staging, so build everything
                print("Base validation timed out twice, so staging is unknown and stories of every priority build (#1436).")
                return ""
            line, detail = "", ""
            if code:
                line, saved = failing_line(tail), failure_log.home() / "logs" / f"base-{self.repo.name}.log"
                self.base_output = getattr(tail, "whole", tail)
                failure_log.write_private(saved, self.base_output)
                detail = f": {line} (whole output: {saved})"
            print(f"Base validation {'failed' if code else 'passed'} in {int(time.monotonic() - began)}s{detail}")
            return line
        finally:
            subprocess.run([*git, "worktree", "remove", "--force", str(wt)], capture_output=True, text=True)
            shutil.rmtree(wt, ignore_errors=True)

    def ci_failure(self) -> str:
        """The newest completed CI run on origin's default branch, named by its address, when it and the one before it failed, else "". One flaky run is not a red staging.
        shortcut: a run that cannot be read counts as passing, upgrade when a story is seen to land on red CI after a failed read."""
        run = intake.failed_ci_run(self.slug, self.api, self.branch(), runs=2)
        return f"CI run {run.get('html_url', '')} failed" if run else ""

    def fix_story(self, line: str, issues: list[dict]) -> int | None:
        """File the story that fixes a base failing on `line`, unless an open story among `issues` carries it. Returns the new story's number,
        else None, and says why when none could be filed."""
        covering, number = intake.covering_base(line, issues), None
        if not covering:
            number, why = intake.file_base_story(self.repo, line, self.base_output, self.api,
                                                 lambda args: self.write(["api", *args]))
            if not number:
                print(f"No fix story was filed for the failing base: {why}.", flush=True)
                return None
            print(f"Filed #{number} to fix the failing base.", flush=True)
            self.send_cards()  # the next pick reads its card
            covering = [number]
        self.fixes.update(dict.fromkeys(covering, line))
        return number

    def list_open(self) -> list[dict] | None:
        """The open stories, each with its board Status and Size attached, or None when either read fails."""
        self.unread = ""
        issues = fetch_open(self.slug)
        if issues is None:
            return None
        cards = self.board_cards()
        if cards is None:
            return None
        for issue in issues:
            card = cards.get(issue["number"], {})
            issue["status"], issue["size"] = card.get("status") or "", card.get("size") or ""
        return issues

    def board_cards(self) -> dict[int, dict] | None:
        """The board's card for each story number, from the shared board copy. None when the board cannot be read, so drain stops
        rather than treat an unread story as Ready."""
        import check_board_hygiene
        self.unread = ""
        try:
            items = check_board_hygiene.load_items(backlog_config(self.repo), use_cache=not self.reread)
        except SystemExit as stop:  # the REST read could not finish, and the drain says so
            self.unread = str(stop.code or "")
            return None
        except Exception:
            return None
        return {(i.get("content") or {}).get("number"): i for i in items}

    def newly_gated(self, issues: list[dict]) -> list[int]:
        """The owner-gated stories among the open `issues` that the owner was not told about yet. The OliverCode home keeps who was told, so a restarted
        drain tells nothing twice, and a story read without the label is forgotten, so a label that returns is told again."""
        path = gh_budget.home() / "drain-owner-told.json"
        gated = sorted(i["number"] for i in issues if owner_gated(i))
        with failure_log.locked(path):  # two repos' drains share the file
            try:
                told = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                told = {}
            before = told.get(self.slug, [])
            if gated != before:
                failure_log.write_private(path, json.dumps({**told, self.slug: gated}))
        return [n for n in gated if n not in before]

    def add_files_area(self, issue: dict) -> bool:
        """Give a Ready story with no Files area one, once, just before it builds. One call to the smallest model reads the story and the repo's
        tracked files and names the files it changes. Every named file must be tracked or on a Creates line, else the story stays unchanged.
        On success the story's body gets a `Files area:` line, a comment names the files, and `issue['body']` is updated for this run.
        The call's run-log row is `story-N-files`, so it counts as drain overhead and never as a build of the story."""
        body, n = issue.get("body") or "", issue["number"]
        tracked = gitfiles.tracked_files(self.repo)
        prompt = (f"Story #{n}: {issue.get('title', '')}\n\n{body}\n\nThe repo's tracked files:\n" + "\n".join(tracked) +
                  "\n\nName the files this story changes. Reply with one line only, `Files area: ` then the paths, comma-separated. Name files, never folders. Reply `Files area:` with none when you cannot tell.")  # shortcut: the whole file list goes in the prompt, so a repo too large for it finds none; split by folder when one does
        key, smallest, began = f"story-{n}-files", agent_loop.LADDER[0], time.time()
        agent_loop.STORY_SLUG[key] = self.slug
        try:
            ran = model.run_cli(prompt, str(self.repo), allowed_tools="", max_turns=1, timeout=120, model=smallest)
        except model.ModelTimeout as exc:
            agent_loop.log_round(key, 1, smallest, agent_loop.timed_out(exc, began))
            return False
        except model.ModelError:
            return False
        agent_loop.log_round(key, 1, smallest, ran)
        named = intake.files_area(ran["text"]) if ran["code"] == 0 else []
        made = set(intake.creates(body))
        if not named or any(p not in tracked and p not in made for p in named):
            return False
        line = "Files area: " + ", ".join(named)
        done = self.write(["api", "-X", "PATCH", f"repos/{self.slug}/issues/{n}", "-f", f"body={body.rstrip()}\n\n{line}\n"])
        if done.returncode != 0:
            return False
        issue["body"] = f"{body.rstrip()}\n\n{line}\n"
        self.comment(n, f"The drain added this story's {line}")
        return True

    def blockers(self, issue: dict, still_open: set[int]) -> list[int]:
        """The numbers of the open stories that block this one, through its Blocked by line and GitHub's REST dependency link.
        `still_open` holds this repo's open numbers, so the line costs no call. A line that begins with none, or a number in another repo, holds
        nothing. The list read says how many links are open, so a story with none costs no call. A link read that fails adds nothing.
        shortcut: a Blocked by line quoted at a line's start inside a code fence holds too, skip fences when a story is held that way."""
        held = intake.named_blockers(issue.get("body") or "", self.slug) & still_open - {issue["number"]}
        if not (issue.get("issue_dependencies_summary") or {}).get("blocked_by"):
            return sorted(held)
        done = self.gh(["api", f"repos/{self.slug}/issues/{issue['number']}/dependencies/blocked_by"])
        try:
            rows = json.loads(done.stdout) if done.returncode == 0 else []
        except ValueError:
            rows = []
        return sorted(held | {r["number"] for r in rows if isinstance(r, dict) and r.get("state") == "open" and "number" in r})

    def claimed(self, issue: dict) -> str:
        """Who holds a live claim on the story, as 'claimed by NAME at TIME' or 'held by NAME', else ''."""
        n, now = issue["number"], time.time()
        rows = self.own_comments(n)[0] if issue.get("comments") else []  # every page; a failed read leaves only the local claim
        return cmd_dispatch.live_claim(self.slug, n, {"comments": rows}, now)

    def limit(self) -> int:
        """The most builders this run may hold: --parallel N, else the machine-wide limit."""
        return self.parallel or local_config.max_builders()

    def capacity(self, held: int) -> int:
        """The most builders this run may hold now that it holds `held`, never above --parallel N, else the machine limit less what other repos' runs
        are building. With none held it allows one, however busy the computer is. Otherwise it allows one more only when START_GAP seconds have passed
        since this run last started one, the 1-minute load less the CPU of OliverCode's own processes is at most the core count and memory pressure
        reads below warning. Pressure that cannot be read counts as normal."""
        free = self.parallel or max(0, self.limit() - run_lock.building_elsewhere(self.slug))
        if not held:
            return min(free, 1)
        from lib.health_checks import LOW, memory_pressure
        rest = os.getloadavg()[0] - sum(cpu for _, cpu, own in agent_loop.processes() if own) / 100
        busy = rest > (os.cpu_count() or 1)
        room = (time.monotonic() - self.last_start >= START_GAP and not busy and (memory_pressure()[0] or 0) < LOW)
        self.note_load_hold(busy, rest)
        return min(free, held + 1 if room else held)

    def note_load_hold(self, busy: bool, rest: float) -> None:
        """Say once, with its cause, that a start waits for the load, and keep the cause when the hold passes HOLD_REPORT seconds for the run report."""
        if not busy:
            self.hold_since = None
        elif self.hold_since is None:
            self.hold_since, self.hold_cause = time.monotonic(), agent_loop.busiest()
            print(f"Holding new builders: the load less OliverCode's own processes is {rest:.1f}, above the core count. Busiest: {self.hold_cause}.", flush=True)
        elif not self.hold_told and time.monotonic() - self.hold_since >= HOLD_REPORT:
            self.hold_told = f"A start was held for load for {HOLD_REPORT // 60} minutes. Busiest: {self.hold_cause}."

    def free_space(self) -> int | None:
        """The free bytes on the disk that holds the repo's worktrees, or None when it cannot be read."""
        return storage.free_bytes()

    def clear_leftovers(self) -> list:
        """Remove what runs leave on the disk, and return storage's problem lines."""
        return storage.clear_leftovers()

    def beat(self, building: list[int]) -> None:
        """Tell the repo's run lock which stories are building now."""
        run_lock.beat(self.slug, os.getpid(), time.time(), building)

    def fetch(self, n: int) -> None:
        """Fetch origin's default branch once for story n."""
        if n not in self.fetched:
            self.fetched.add(n)
            subprocess.run(["git", "-C", str(self.repo), "fetch", "-q", "origin", self.branch()], capture_output=True, text=True)

    def story_path(self, n: int) -> Path:
        """story/N's worktree path: the one a restart finds in either worktrees folder, else a new one in the current folder."""
        paths = [f / f"{self.repo.name}-{n}" for f in placement.worktree_folders(placement_config())]
        return next((p for p in paths if p.is_dir()), paths[0])

    def worktree(self, n: int) -> Path:
        """Create story/N's worktree from origin's default branch, or reuse the one a restart finds."""
        path = self.story_path(n)
        self.fetch(n)  # a base older than origin repeats landed work
        problems, self.resumed[n] = cmd_land.resume_worktree(self.repo, path, str(n), f"origin/{self.branch()}")
        if problems:
            raise RuntimeError("; ".join(problems))
        if self.resumed[n] and (finding := self.held_finding(n)):
            self.resumed[n] += HELD_NOTE.format(finding=finding)
        return path

    def own_comments(self, n: int) -> tuple[list[dict], str]:
        """(comments, error): story n's comments by the repo's own people, oldest first, from every page."""
        return cmd_dispatch.own_comments(self.gh, self.slug, n)

    def held_finding(self, n: int) -> str:
        """The finding in story n's latest held comment, or '' when it has none. Only the repo's own people are read, since the text goes into a builder's brief.
        shortcut: a failed read counts as no finding, upgrade when a resumed build is seen to miss one."""
        finding = ""
        for body in (row.get("body") or "" for row in self.own_comments(n)[0]):
            if body.startswith(HELD):
                finding = body.partition(FINDING)[2]
        return finding

    def read_waves(self, worktree: Path) -> tuple[list[str], list[str]]:
        """(reply texts, unread files) of an audit story's reader waves, which a builder cannot start. The pending files split with
        audit_ledger.py --batches, one `sonnet` reader per batch, as many at once as load_guard.py allows. Each returned batch is marked in the ledger
        minus the files its reader named unread, and a batch whose reader failed, or load_guard refused, stays pending.
        shortcut: a refused load stops the waves instead of waiting five minutes, a later drain reads the rest."""
        def tool(script: str, *args: str) -> subprocess.CompletedProcess:
            return subprocess.run([sys.executable, str(AUDIT_SCRIPTS / script), *args], capture_output=True, text=True)
        batches, cur = [], []
        for line in tool("audit_ledger.py", str(worktree), "--batches", "3000").stdout.splitlines():
            if line.startswith("# batch"):
                cur = []
                batches.append(cur)
            elif line and not line.startswith("batches:"):
                cur.append(line)
        guide = AUDIT_SCRIPTS.parent / "references"

        def read(files: list[str]) -> tuple[str, list[str]]:
            prompt = (f"You are auditing one slice of this repo, line by line. Make no edits. Your files: {', '.join(files)}. Read every line of every file in full. "
                      f"Apply the lenses in {guide / 'lenses.md'} and verify each finding against the code before you report it. "
                      "End your reply with one line, `Unread: none`, or `Unread:` and the files you did not finish, comma separated.")
            try:
                reply = model.run_cli(prompt, str(worktree), allowed_tools=agent_loop.READER_TOOLS, max_turns=60, timeout=900, session=f"audit-{worktree.name}", model="sonnet")
            except (model.ModelError, OSError, subprocess.SubprocessError):
                return "", files
            text = (reply.get("text") or "").strip()
            found = UNREAD.findall(text)
            if reply.get("code", 0) or not text or not found:
                return text, files
            named = [f.strip() for f in found[-1].split(",") if f.strip() and f.strip().lower() != "none"]
            return text, [f for f in files if f in named]

        texts, unread = [], []
        while batches:
            guard = tool("load_guard.py")
            readers = int(m.group(1)) if guard.returncode == 0 and (m := re.search(r"readers: (\d+)", guard.stdout)) else 0
            if not readers:
                unread += [f for b in batches for f in b]
                break
            wave, batches = batches[:readers], batches[readers:]
            with ThreadPoolExecutor(max_workers=len(wave)) as pool:
                results = list(pool.map(read, wave))
            for files, (text, left) in zip(wave, results):
                texts.append(text)
                unread += left
                done = [f for f in files if f not in left]
                if done:
                    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as listing:
                        listing.write("\n".join(done))
                    try:
                        tool("audit_ledger.py", str(worktree), "--mark", listing.name)
                    finally:
                        os.unlink(listing.name)
        return texts, unread

    def build(self, issue: dict, worktree: Path, note: str) -> dict:
        """One headless builder session on the story: the brief holds the code the story names and the comments of the repo's own people, and the
        model is the one the brief names. No builder starts when the comments cannot be read."""
        n, size = issue["number"], intake.size_of(issue)
        comments, unread = self.own_comments(n)
        if unread:
            reason = f"no builder started, since the story's comments could not be read: {unread}"
            print(f"#{n}: {reason}", flush=True)
            return {"done": False, "fatal": True, "reason": reason}
        extras = "".join(part + "\n" for part in (cmd_dispatch.file_excerpts(issue.get("body") or "", worktree), cmd_dispatch.comment_section(comments)) if part)
        brief = cmd_dispatch.headless_brief(n, issue, extras, note="\n".join(filter(None, (note, self.resumed.get(n, "")))))  # a restart keeps the resume note and its finding
        builder, _reader, why = intake.models(issue, f"story-{n}")
        files = intake.files_area(issue.get("body") or "")
        review = agent_loop.review_mode(size, issue.get("labels") or (), files, intake.priority_of(issue))
        self.built_at[n] = failure_log.stamp()
        agent_loop.log_stage(f"story-{n}", self.repo.name, "building")

        base, conflicts = f"origin/{self.branch()}", []  # the files the latest check found in conflict

        def check(cwd):  # raising here ends the loop before the failed round counts toward a fix round or a larger model
            conflicts[:] = self.onto_base(cwd, n)
            if conflicts:  # this work cannot land, so no validation or reader is spent on it
                return False, "\n".join([f"Not validated: the branch conflicts with {base} in these files:", *conflicts, cmd_land.MERGE_NOTE.format(base=base, n=n)])
            code, tail = validate_twice(cwd, n, cmd_land.validate_tests(cwd, base))  # the landing runs the full suite once
            if code:
                self.blame(tail, n)
            return code == 0, tail

        def gate(cwd):  # the landing's weakened-test check against the merge base, since the rebase may not have run
            if not (since := gitfiles.out(cwd, "merge-base", f"origin/{self.branch()}", "HEAD").strip()):
                return ""  # the landing still checks
            body = cmd_land.story_body(worktree, str(n))  # read as the landing reads it, so a line added during the build counts
            return cmd_land.weakening(worktree, since, issue.get("body") or "" if body is None else body)[0]

        out = agent_loop.run_loop(brief, worktree, f"story-{n}", model_name=builder, why=why, check=check, review_mode=review, repo=self.repo.name, gate=gate)
        if conflicts and (out.get("stuck") or out.get("capped")):  # a later build would meet the same conflict, so it waits in Backlog
            self.saved.add(n)
            out["reason"] = f"{CONFLICTED} {base} in: {', '.join(conflicts)}. {out['reason']}"
        return out

    def read_report(self, issue: dict, worktree: Path, report: str) -> dict:
        """A fresh reader's verdict, as agent_loop.review gives it, on whether the report of a builder that made no commit proves every scenario."""
        n = issue["number"]
        task = f"Story #{n}: {issue['title']}\n\n{issue.get('body') or ''}"
        return agent_loop.review(task, worktree, f"story-{n}", report, model_name=intake.models(issue, f"story-{n}")[1], brief=REPORT_BRIEF)

    def onto_base(self, worktree: Path, n: int) -> list[str]:
        """Rebase story/N's commits onto the freshly fetched landing branch, so the pass its validation records is for the tree its landing checks.
        A failed fetch, uncommitted changes, a detached HEAD, such as in an unfinished rebase, or a failed rebase leaves the branch and the files as they were.
        Returns the files in which the branch conflicts with the fetched base after a failed rebase, else none."""
        base = f"origin/{self.branch()}"
        if gitfiles.run(worktree, "fetch", "-q", "origin", self.branch()).returncode:
            return []
        status = gitfiles.run(worktree, "status", "--porcelain")
        if status.returncode or status.stdout.strip() or gitfiles.run(worktree, "symbolic-ref", "-q", "HEAD").returncode:
            return []
        if not gitfiles.run(worktree, "merge-base", "--is-ancestor", base, "HEAD").returncode:
            return []
        head = gitfiles.out(worktree, "rev-parse", "HEAD").strip()
        # a plain rebase drops what a merge commit resolved or changed, so a branch holding one is squashed first, as the landing does
        if gitfiles.out(worktree, "rev-list", "--merges", f"{base}..HEAD").strip() and not cmd_land.squash(worktree, str(n), sys.stdout):
            return []
        if not gitfiles.run(worktree, "rebase", base).returncode:
            return []
        gitfiles.run(worktree, "rebase", "--abort")
        gitfiles.run(worktree, "reset", "-q", "--keep", head)
        merged = gitfiles.run(worktree, "merge-tree", "--write-tree", "--name-only", "--no-messages", base, head)
        return merged.stdout.splitlines()[1:] if merged.returncode == 1 else []  # 1 means conflicts, and the first line is the tree

    def blame(self, tail: str, n: int = 0) -> None:
        """Raise when a failed validation is not the story's own: it calls a command that is gone, or the base, validated now, fails with the same
        failing line. A story that carries that line is there to fix it, so the failure is its own."""
        if gone := next((x.strip() for x in tail.splitlines() if GONE in x), ""):
            raise CommandGone(gone)
        line = failing_line(tail)
        if self.fixes.get(n) != line and self.base_failure(fresh=True, story=n) == line:
            raise BaseFails(line)

    def policy_stop(self, n: int, worktree: Path) -> dict | None:
        """The policy ask that stopped story/N's builder in this run, or None."""
        return policy_stop_in(worktree.name, self.built_at.get(n, ""))

    def queue_owner(self, n: int, stop: dict) -> None:
        """One open owner-queue line for a story a policy ask stopped, or for the cause `stop['why']` names. A story already waiting on the owner gets no second line."""
        key = f"policy-stop:{self.slug}#{n}"
        gate = stop.get("gate", "")
        why = stop.get("why") or f"{stop['rule']} stopped its builder{f' at the {gate} gate' if gate else ''}, so drain did not restart it. The story comment names the next action."
        cmd_owner.add(self.agent, f"Story #{n} waits on you: {why}", extra={"story": n}, key=key)

    def commits(self, worktree: Path, saved: bool = False) -> int:
        """How many commits worktree holds that origin's default branch lacks. It is 0 while the newest is saved partial work, since no builder added a commit
        to it, unless `saved` counts that work too."""
        done = subprocess.run(["git", "-C", str(worktree), "log", "--format=%s", f"origin/{self.branch()}..HEAD"], capture_output=True, text=True)
        subjects = done.stdout.splitlines() if done.returncode == 0 else []
        return 0 if not saved and subjects and subjects[0].startswith(cmd_land.PARTIAL) else len(subjects)

    def pending(self, n: int) -> bool:
        """True when story/N's worktree already holds commits that origin's default branch lacks, so an older commit naming the story is not its finish."""
        path = self.story_path(n)
        return path.is_dir() and self.commits(path, saved=True) > 0

    def since_claim(self, n: int) -> list[str]:
        """The git log filter that keeps only commits made after the drain claimed story n, so an older commit that names it never stands in for
        the claim's own work. A story with no claim in this run is not filtered."""
        return [f"--since={int(self.claim_start[n])}"] if n in self.claim_start else []

    def landing_sha(self, n: int) -> str:
        """The sha of the newest commit on origin's default branch, made after this claim, that names the story, or '' when there is none."""
        return placement.landing_sha(self.repo, f"origin/{self.branch()}", n, *self.since_claim(n))

    def landed(self, n: int) -> bool:
        """True when a commit made after this claim that names the story is on origin's default branch. It reads the main checkout, so a builder that landed and
        removed its worktree still counts. It shares the story's one fetch, since a land's push moves origin's ref in this repo."""
        self.fetch(n)
        return bool(self.landing_sha(n))

    def landed_lead(self, issue: dict) -> tuple[str, str] | None:
        """(sha, subject) of the newest commit on origin's default branch that names another story and changed a file in this story's Files area.
        It answers only for a story with no commit of its own, whose close was refused for want of one, so a mate left by a batched build is
        recognized and is not built again."""
        n, area = issue["number"], intake.files_area(issue.get("body") or "")
        if not area:
            return None
        branch = self.branch()
        ran = subprocess.run(["git", "-C", str(self.repo), "log", f"origin/{branch}", "-n", "400", "--name-only", "--format=COMMIT%x09%H%x09%s"],
                             capture_output=True, text=True)
        if ran.returncode != 0:
            return None
        rows: list[tuple[str, str, set[str]]] = []
        for line in ran.stdout.splitlines():
            if line.startswith("COMMIT\t"):
                _, sha, subject = line.split("\t", 2)
                rows.append((sha, subject, set()))
            elif line.strip() and rows:
                rows[-1][2].add(line.strip())
        if any(f"(#{n})" in subject for _, subject, _ in rows):
            return None
        lead = next(((sha, subject) for sha, subject, files in rows if intake.overlaps(sorted(files), area) and re.search(r"\(#\d+\)", subject)), None)
        if lead is None or not issue.get("comments"):
            return None
        bodies = (str(note.get("body") or "") for note in self.own_comments(n)[0])
        refused = any(f"no commit for (#{n})" in body for body in bodies if not body.startswith(JUDGED))
        return lead if refused else None

    def land(self, worktree: Path, n: int) -> tuple[bool, str]:
        agent_loop.log_stage(f"story-{n}", self.repo.name, "landing")
        out = subprocess.run([sys.executable, str(OC_ROOT / "scripts" / "olivercode"), "land", str(worktree), str(n)], capture_output=True, text=True, env=drain_env())
        if pending := next((line for line in out.stdout.splitlines() if line.startswith(cmd_land.PENDING)), ""):  # land queued the owner line
            print(pending, flush=True)
            notify(f"#{n} landed. A step after landing is still pending.")
        if out.returncode == 0:
            self.claim_start.pop(n, None)  # land keeps a lone older commit's committer date, so a resumed branch's commit would fail the since-claim filter
        elif refused := re.search(r"RESULT (\S+)", out.stdout):  # a refused landing shows as stopped at once, not as still landing
            word = refused.group(1)
            agent_loop.log_stage(f"story-{n}", self.repo.name, "stopped", reason=f"Landing refused: {word}")
            text = ""
            if log := re.search(r"\(log: (.+?)\)", out.stdout):
                try:  # land prints only the result, so the validation's tail and the gate's refusal are read from its log
                    text = Path(log.group(1)).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    pass
            if word == "validate-failed" and text:
                self.blame(agent_loop.gate_tail(text), n)
            if word in ("weakened-test", "rebase-conflict"):  # a retry meets the same refusal; every other result goes back to Ready
                self.saved.add(n)
                gate = [line for line in text.splitlines() if word == "weakened-test" and line.startswith("Refused:")]
                quote = "\n".join(gate) or agent_loop.gate_tail(text) or out.stdout.strip()
                return False, f"{REFUSED} {word}\n\n{quote}"
        return out.returncode == 0, (out.stdout + out.stderr).strip()[-300:]

    def declare(self, n: int, lines: list[str]) -> None:
        """Append the builder's Removes lines to story n's body, so the landing reads them. A test file they name that the Files area leaves out
        joins that line in the same edit and a comment names it; any other file stays out, since the Files area bounds what the story changes."""
        body = cmd_land.story_body(self.repo, str(n))
        if not lines or body is None:
            return
        said, area = "\n".join(lines), intake.AREA.search(body)
        named = dict.fromkeys(e.partition("::")[0] for e in intake.removed_tests(said) + intake.removed_assertions(said))
        extra = [p for p in named if area and cmd_land.TEST_FILE.search(p) and p not in intake.files_area(body)]
        if extra:
            body = body[:area.end(1)] + ", " + ", ".join(extra) + body[area.end(1):]
        done = self.write(["api", "-X", "PATCH", f"repos/{self.slug}/issues/{n}", "-f", "body=" + body.rstrip() + "\n" + said])
        if extra and done.returncode == 0:
            self.comment(n, f"The drain added {', '.join(extra)} to this story's Files area, as the builder's Removes line names it.")

    def stack(self, items: list[tuple[Path, int]]) -> bool:
        """Validate several committed stories once as a stack, so each one's land reuses the pass."""
        return cmd_land.stack([(wt, str(n)) for wt, n in items])

    def comment(self, n: int, body: str) -> bool:
        """Comment on story n over REST. While REST is held, the comment joins the GitHub write queue and the next replay sends it.
        Returns True when it was posted or queued."""
        self.said[n] = body
        post = ["api", "-X", "POST", f"repos/{self.slug}/issues/{n}/comments", "-f", f"body={body}"]
        done = self.write(post)
        if done.returncode and (gh_budget.refusal("rest") or gh_budget.is_limit(done.stderr)):
            gh_budget.enqueue(["gh", *post], cwd=str(self.repo), lane="drain")
            return True
        return not done.returncode

    def line_counts(self, sha: str) -> dict:
        """The lines commit `sha` added and removed, in test files (the landing check's pattern) and in all other files, with binary files left out.
        A renamed file counts only the lines that changed. {} when git cannot say, so the row records no size."""
        ran = gitfiles.run(self.repo, "diff-tree", "--no-commit-id", "--numstat", "-r", "-M", "-z", sha)
        if ran.returncode:
            return {}
        counts = {"test_added": 0, "test_removed": 0, "other_added": 0, "other_removed": 0}
        fields = iter(ran.stdout.split("\0"))
        for field in filter(None, fields):
            added, removed, path = field.split("\t", 2)
            if not path:  # a rename's old and new paths follow as their own fields
                next(fields)
                path = next(fields)
            if added != "-":  # git gives a binary file no line count
                kind = "test" if cmd_land.TEST_FILE.search(path) else "other"
                counts[f"{kind}_added"] += int(added)
                counts[f"{kind}_removed"] += int(removed)
        return counts

    def close_by_script(self, worktree: Path, n: int, why: str, stage: str = "landed") -> tuple[bool, str]:
        """Log the builder entry for the commit that names the story on origin's default branch, then close the story through complete_story.py
        with the landing's output as its Run output. `stage` is the run log row for the close: "landed" for a build, "closed" for a story already waiting in QA.
        With "met" there is no commit and no builder entry: `why` is the report a fresh reader passed, which is the evidence, and the row says "closed".
        Returns (closed, the refusal when the close was not made)."""
        met = stage == "met"
        sha = "" if met else self.landing_sha(n)
        if not met and not sha:
            return False, f"no commit for (#{n}) is on origin/{self.branch()}"
        config = self.repo / (LOCAL_BACKLOG_CONFIG if (self.repo / LOCAL_BACKLOG_CONFIG).is_file() else BACKLOG_CONFIG)
        scripts = OC_ROOT / "skills" / "backlog" / "scripts"
        if met:
            evidence = f"No commit: {MET}, and a fresh reader passed this report of {self.agent}'s builder.\n\n{why}"
        else:
            files = subprocess.run(["git", "-C", str(self.repo), "diff-tree", "--no-commit-id", "--name-only", "-r", sha], capture_output=True, text=True).stdout.split()
            logged = subprocess.run([sys.executable, str(scripts / "log_action.py"), "--config", str(config), "--story", str(n), "--agent", self.agent,
                                     "--role", "builder", "--commit", sha, "--files", str(len(files)), "--result", f"landed from {worktree.name}"],
                                    capture_output=True, text=True, cwd=self.repo, env=drain_env())
            if logged.returncode != 0:
                return False, (logged.stdout + logged.stderr).strip()[-500:]
            evidence = f"Landed by {self.agent} from {worktree.name} on branch story/{n}.\n\nRun output:\n{why or 'pushed'}"
        done = subprocess.run([sys.executable, str(scripts / "complete_story.py"), "--story", str(n), "--config", str(config), "--evidence", evidence, *(["--report"] if met else [])],
                              capture_output=True, text=True, cwd=self.repo, env=drain_env())
        if done.returncode == 0:
            print(done.stdout + done.stderr, end="", flush=True)  # the epic check after the close reports here
            size = self.line_counts(sha) if stage == "landed" else {}
            agent_loop.log_stage(f"story-{n}", self.repo.name, "closed" if met else stage, reason=MET if met else why if stage == "closed" else "", **size)
            return True, ""
        return False, (done.stdout + done.stderr).strip()[-500:]

    def staged(self) -> bool:
        """True when this repo is OliverCode's own and lands on the owner's engineBranch, where a story closes on staging and main is a label."""
        return bool(agent_loop.setting("engineBranch")) and agent_loop.is_engine_repo(self.repo)

    def find_bugs(self) -> None:
        """Read the stops this run wrote, and red CI, for bugs, filed in this repo, or in OliverCode's origin for a fault in its own code.
        Its writes count in the drain's share."""
        intake.bugs(self.repo, gh=partial(intake.gh_api, lane="drain"))

    def stopped(self, n: int, reason: str) -> None:
        """Append the stopped row that says why a story left the status line."""
        agent_loop.log_stage(f"story-{n}", self.repo.name, "stopped", reason=reason)

    def set_card(self, n: int, fields: dict) -> None:
        """Queue a board write of `fields` on story n's card."""
        cfg = backlog_config(self.repo)
        batch_project.with_queue(lambda q: (None, q + [{"cfg": cfg, "issues": [{"number": n, "fields": fields}]}]))

    def send_cards(self) -> None:
        """Send the queued board writes now, so a board read just after shows them. A GitHub hold leaves them queued."""
        batch_project.replay(out=sys.stdout, err=sys.stderr)

    def keep_open(self, n: int, reason: str = "") -> None:
        """After a builder that did not land: say why on the story, reopen it when something closed it, and put its card back to Ready.
        An owner-gated story's card goes to Backlog, so it never shows as Ready while it waits on the owner."""
        self.stopped(n, reason or self.said.get(n, ""))
        if reason:
            self.comment(n, f"Builder stopped without landing: {reason}")
        done = self.gh(["api", f"repos/{self.slug}/issues/{n}"])
        try:
            story = json.loads(done.stdout) if done.returncode == 0 else {}
        except ValueError:
            story = {}  # shortcut: an unread story counts as open and ungated, upgrade when a gated card is seen on Ready after a failed read
        if story.get("state") == "closed":
            self.write(["api", "-X", "PATCH", f"repos/{self.slug}/issues/{n}", "-f", "state=open"])
        status = "Backlog" if n in self.saved or owner_gated(story) else "Ready"  # saved work waits for a split, and a refused landing or a conflict for a fix, not a rebuild
        self.set_card(n, {"status": status})

    def save_work(self, worktree: Path, n: int) -> list[str]:
        """Commit and push what a stopped builder left uncommitted in its worktree to story/N, and return the files changed. A clean worktree
        makes no commit and returns []. The push is the branch only, so nothing lands until a story built from it passes validation and review.
        shortcut: --no-verify, since partial work cannot pass the commit hooks, and the landing runs validation and review before anything reaches main."""
        status = subprocess.run(["git", "-C", str(worktree), "status", "--porcelain"], capture_output=True, text=True)
        files = [line[3:].strip() for line in status.stdout.splitlines() if line.strip()] if status.returncode == 0 else []
        if not files:
            return []
        steps = (["add", "-A"], ["commit", "-q", "--no-verify", "-m", f"{cmd_land.PARTIAL} (#{n})"], ["push", "--no-verify", "origin", f"HEAD:refs/heads/story/{n}"])
        for step in steps:
            done = subprocess.run(["git", "-C", str(worktree), *step], capture_output=True, text=True)
            if done.returncode != 0:
                return []
        self.saved.add(n)
        return files

    def claim_body(self, now: float) -> str:
        """The claim comment for time `now`."""
        return log_action.build_claim(self.agent, datetime.fromtimestamp(now, timezone.utc))

    def refresh_claims(self, now: float | None = None) -> None:
        """While this run is alive, renew each claim it holds: the local claim every call, and the claim comment once a quarter of the
        claim window has passed. A run that dies stops renewing, so its claim expires."""
        now = now or time.time()
        for n, posted in list(self.claimed_at.items()):
            with self.claim_lock:
                if n not in self.claimed_at:  # released since the list was taken
                    continue
                cmd_dispatch._local_claim(self.slug, n, now, write=self.agent)
            if now - posted < log_action.CLAIM_HOURS * 900 or gh_budget.refusal("rest") or gh_budget.reserve_write(lane="drain"):
                continue
            log_action.post_comment(self.slug, n, self.claim_body(now), self.api)
            self.claimed_at[n] = now

    def release(self, n: int) -> bool:
        """Post the release comment and drop the local claim, so no outcome leaves the story held. When the comment cannot be posted,
        the local claim stays, one line says why, and the next run that takes the repo posts it. Returns True when it was posted."""
        with self.claim_lock:
            self.claimed_at.pop(n, None)
        why = gh_budget.refusal("rest") or gh_budget.reserve_write(lane="drain")
        if not why:
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            try:
                log_action.post_comment(self.slug, n, f"Claim released\n- Session: {self.agent}\n- Reason: builder finished\n- Time: {stamp}",
                                                     self.api)
            except RuntimeError as exc:
                why = str(exc)
        with self.claim_lock:
            cmd_dispatch._local_claim(self.slug, n, time.time(), write=self.agent if why else "", clear=not why, owed=bool(why))
        if why:
            print(f"#{n} keeps its claim until a later run posts Claim released: {' '.join(why.split())}", flush=True)
        return not why

    def claim(self, n: int, size: str = "") -> None:
        """Write the claim, locally and as a comment, before the builder starts. While REST is held or the drain is at its write share, no comment is posted and the card's move to In Progress is queued."""
        now = time.time()
        with self.claim_lock:
            cmd_dispatch._local_claim(self.slug, n, now, write=self.agent)
            self.claimed_at[n] = self.claim_start[n] = now
        if size:
            agent_loop.STORY_SIZE[f"story-{n}"] = size
        agent_loop.STORY_SLUG[f"story-{n}"] = self.slug
        agent_loop.SPEND[f"story-{n}"] = agent_loop.logged_spend(f"story-{n}", self.slug)  # the backstop covers what earlier drains spent
        agent_loop.log_stage(f"story-{n}", self.repo.name, "claimed")
        if gh_budget.refusal("rest") or gh_budget.reserve_write(lane="drain"):
            self.set_card(n, {"status": "In Progress"})
            return
        try:
            log_action.post_comment(self.slug, n, self.claim_body(now), self.api)
        except RuntimeError:
            pass


class CloseRefused(RuntimeError):
    """complete_story.py refused the close of a landed story. The story stays open with the gate's message on it."""


class CloseWaits(CloseRefused):
    """GitHub's write limit stopped the close of a landed story. Nothing is commented or logged: the story waits in state["waiting"] for the limit's end."""

    def __init__(self, reason: str, held: tuple):
        super().__init__(reason)
        self.held = held  # (worktree, why, stage), what the later close needs


def land_and_close(io, worktree: Path, n: int) -> tuple[bool, str]:
    """The sequence after a passing builder: land the worktree's new commits, or accept an earlier landing when the worktree has none, then close
    through complete_story.py with no model call. New commits land first, so an older commit on main that names the story never stands in for them.
    Returns (landed, why or the blocker). A refused close comments the gate's message on the story and raises CloseRefused."""
    if io.commits(worktree) > 0:
        if blocker := io.checkout_blocker():  # the checkout gained an edit since the run began, so nothing lands until the owner clears it
            return False, blocker
        ok, why = io.land(worktree, n)
        if not ok:
            return False, f"Landing failed: {why}"
        if not io.landed(n):  # the story closes only on a commit that origin's default branch holds
            return False, f"Landing reported success but no commit for (#{n}) is on the default branch: {why}"
    elif io.landed(n):
        why = "already on the default branch"
    else:
        return False, "The builder finished with no commit on the branch."
    finish(io, worktree, n, why)
    placement.remove_landed(worktree)  # the story landed, so its clean folder goes in the same step; git refuses the main checkout
    return True, why


def finish(io, worktree: Path, n: int, why: str, stage: str = "landed") -> None:
    """Close a landed story, or with stage "met" one whose report a reader passed, through complete_story.py, which accepts a commit on the engine branch as well as the default branch.
    A refused close comments the gate's message, logs its one stopped row and raises CloseRefused."""
    closed, reason = io.close_by_script(worktree, n, why, stage=stage)
    if not closed and "installed checkout" in reason and io.update_checkout():  # the checkout lacked the commit: update it and close once more
        closed, reason = io.close_by_script(worktree, n, why, stage=stage)
    if not closed and gh_budget.is_limit(reason):  # a story that landed is not a failure of the story: it closes when the limit ends
        raise CloseWaits(reason, (worktree, why, stage))
    repeat = False
    if not closed and "installed checkout" in reason and (blocker := io.checkout_blocker()):  # an update that changed nothing means an edit: ask the owner once and name the file
        reason, repeat, io.checkout_held = blocker, getattr(io, "checkout_held", False), True  # a repeat adds no second "left open" line
    if not closed:
        if not repeat:
            io.comment(n, f"Close refused by complete_story.py: {reason}")
            io.stopped(n, f"Close refused: {reason}")  # the refusal is the reason status shows, and bug intake reads its prefix
        # no notification: the gate's message stays in the comment and the stopped row
        raise CloseRefused(reason)


def close_held(io, state: dict, say=print) -> None:
    """Close the landed stories the write limit held, in the order they landed, once the limit's time has passed. The first refusal by the limit stops the pass."""
    for n, (worktree, why, stage) in list(state.get("waiting", {}).items()):
        if gh_budget.blocked_until("rest"):
            return
        try:
            finish(io, worktree, n, why, stage)
        except CloseWaits:
            return
        except CloseRefused as exc:  # finish has commented and logged the refusal
            state["blocked"].append(n)
            say(f"Left open #{n}: {exc}")
        else:
            state["closed"].append(n)
            placement.remove_landed(worktree)
        del state["waiting"][n]
        io.release(n)


def close_waiting_in_qa(io, say=print, closed: list | None = None) -> bool:
    """On an engine repo, close each open story whose card waits in QA or Ready and whose commit is on the engine branch, through the same close
    a fresh landing gets, and add each to `closed`. A QA story with no commit there stays open and is named. While the installed checkout is
    blocked nothing closes, since the close would be refused. Returns False when the board read returned nothing, so the drain tries again on its next read."""
    if not io.staged():
        return True
    issues = io.list_open()
    if issues is None:
        say("Put off closing the stories waiting in QA: the open stories were not read.")
        return False
    for issue in issues:
        n = issue["number"]
        if issue.get("status") not in ("QA", "Ready"):
            continue
        if not io.landed(n):
            if issue["status"] == "QA":
                say(f"Left open #{n}: its card is in QA and no commit for it is on the engine branch.")
            continue
        if blocker := io.checkout_blocker():  # asks the owner once; the next board read tries again
            say(f"Put off closing #{n}: {blocker}.")
            return True
        try:
            finish(io, io.repo, n, "already on the engine branch", stage="closed")
        except CloseRefused as exc:  # finish has commented and logged the refusal
            say(f"Left open #{n}: {exc}")
        else:
            if closed is not None:
                closed.append(n)
    return True


def restart_hold(io, state: dict, say) -> str:
    """The warning that a restart of the computer is required, or "" when it is not. It is read only while memory pressure is at warning or worse,
    said once and kept as the one owner line until a reading is clear (#2157)."""
    from lib import health_checks, maintain
    low = (health_checks.memory_pressure()[0] or 0) >= health_checks.LOW
    need = health_checks.restart_text(health_checks.memory_report()[0]) if low else ""
    if state.get("restart_on") is not bool(need):
        state["restart_on"] = bool(need)
        maintain.sync_restart(need)
        if need:
            say(f"No builder starts: {need}")
    return need


def work_story(io, issue: dict, state: dict, queue=None) -> tuple[bool | None, int]:
    """Drive one story to landed, restarting a crashed or timed-out builder once on the same worktree. Returns (closed, tokens used here). A story that did not land is left open on Ready, and the claim is released on every exit. Each builder takes one story, so no commit carries two stories' work.
    With `queue`, the builder's slot ends at its commit: the story is handed to the landing queue, closed comes back None and the claim stays until the queue settles it."""
    n, handed = issue["number"], False
    try:
        closed, used = _work_story(io, issue, state, queue)
        handed = closed is None
        if closed is False:
            io.keep_open(n)  # a story that did not land stays open with its card in Ready
        return closed, used
    except NotTheStorys as exc:
        put_back(io, state, n, exc)
        return False, 0
    except CloseWaits as exc:
        state.setdefault("waiting", {})[n] = exc.held
        handed = True  # the claim stays until the close settles, so no other session takes a landed story
        return False, 0
    except CloseRefused:  # a refused close leaves the story with the gate's message and its one stopped row
        return False, 0
    finally:
        if not handed and n not in state.get("again", {}) and not run_scope.stopped():  # a stopped drain has released its claims already, and the drain settles a retry's claim
            io.release(n)


def put_back(io, state: dict, n: int, exc: NotTheStorys) -> None:
    """Record a story whose failed validation it did not cause, comment the reason and the line and put the story back on Ready. No builder restarts for it, and this run does not take it again."""
    state.setdefault(exc.key, {})[n] = str(exc)
    io.comment(n, f"Drain stopped: {exc.cause}, so this story counts no failure. Line: {exc}")
    io.keep_open(n)


def held_comment(worktree: Path, finding: str, earlier: str = "") -> str:
    """The one comment a held story gets: that nothing was pushed, where the branch is kept, and the finding itself. An earlier finding
    goes ahead of FINDING, so the next build reads back only the latest."""
    before = f"\n\nEarlier finding:\n{earlier[:2000]}" if earlier else ""
    return f"{HELD}, so nothing was pushed. The branch is kept in {worktree} and the story goes back to Ready.{before}{FINDING}{finding[:2000]}"


def policy_stop_in(repo: str, start: str) -> dict | None:
    """The policy ask that answered a commit of `repo` since `start`, as {'rule', 'gate', 'finding', 'file'}, or None. The hooks log the ask
    as a policy line, and the commit-gate block that repeated most in the same window is the gate, its newest line the finding."""
    if not start:
        return None
    rows = failure_log.since(repo, start)
    asks = [reason for _, _, gate, reason in rows if gate == "policy" and reason.startswith("ask ")]
    if not asks:
        return None
    blocks = [(gate, reason) for _, _, gate, reason in rows if gate not in policy.NON_COMMIT_GATES]
    gate, finding = "", ""
    if blocks:
        gate = Counter(g for g, _ in blocks).most_common(1)[0][0]
        finding = next(reason for g, reason in reversed(blocks) if g == gate)
    named = re.search(r"[\w.-]+(?:/[\w.-]+)*\.\w+", finding)
    rule, _, command = asks[-1][len("ask "):].partition(" | ")  # the hooks log the rule, then the command that hit it
    return {"rule": rule, "command": command, "gate": gate, "finding": finding, "file": named.group(0) if named else ""}


def policy_stop_comment(stop: dict) -> str:
    """The one comment a policy-stopped story gets: the rule and gate, the last finding, the file it named and the one next action."""
    return (f"{POLICY}, so drain starts no restart: {stop['rule']} answered this builder's commit with ask, and a headless session cannot answer it.\n"
            f"- Gate: {stop['gate'] or 'none'}\n"
            f"- Last finding: {stop['finding'] or 'none'}\n"
            f"- File: {stop['file'] or 'none named'}\n"
            f"- Command: {stop.get('command') or 'none logged'}\n"
            "- Next: run the diagnosing-bugs loop on the gate's finding, then return this story to Ready.")


def policy_stopped(io, n: int, worktree: Path) -> bool:
    """True when a policy ask stopped the builder, after commenting why and queuing the owner: the ask answers a headless builder with no one to
    answer it, so a restart would hit the same ask. A builder that got past its ask and committed is not stopped by it: its commit lands,
    or its landing failure is the reason."""
    if io.commits(worktree) > 0:
        return False
    stop = io.policy_stop(n, worktree)
    if stop:
        io.comment(n, policy_stop_comment(stop))
        io.queue_owner(n, stop)
        return True
    return False


def _work_story(io, issue: dict, state: dict, queue=None) -> tuple[bool | None, int]:
    n, tokens, note = issue["number"], 0, ""
    lead = io.landed_lead(issue)
    if lead:  # the work landed under another story, so a fresh build would repeat it on main; the owner decides
        io.comment(n, f"Not built: commit {lead[0][:12]} ({lead[1]}) on the default branch changed this story's files, so its work most likely landed under that story. The owner decides whether this story closes.")
        return False, 0
    if not io.pending(n) and io.landed(n):  # its commit is on the default branch and no unlanded work waits in its worktree, so it closes through the script and no builder starts
        finish(io, io.repo, n, "already on the default branch")
        return True, 0
    if io.validation() is None:  # no builder starts in a repo that nothing can validate
        io.comment(n, f"Drain blocked: {agent_loop.NO_VALIDATION}")
        return False, 0
    try:
        worktree = io.worktree(n)
    except RuntimeError as exc:
        io.comment(n, f"Drain blocked: the worktree was not created: {exc}")
        return False, 0
    if is_audit(issue):  # the runner starts the readers a builder cannot, and the builder writes the report from what they found
        texts, unread = io.read_waves(worktree)
        note = "Reader findings from the runner's waves:\n\n" + "\n\n".join(t for t in texts if t)[:cmd_dispatch.EXCERPT_CHARS]
        note += "\n\nThe runner marked the files read in docs/AUDITED.txt, so commit that file by path with the report."
        if unread:
            io.comment(n, f"Audit readers left these files unread, so they stay pending in the ledger: {', '.join(unread)}")
            note += f"\n\nUnread, so claim no full coverage and end the report with a Deferred line naming them: {', '.join(unread)}"
    fix = state.get("fix", {}).pop(n, "")  # the drain's brief for a stopped story's one retry, which the builder's round starts from
    asked = False
    tries, fixed, note = 0, bool(fix), fix or note  # one restart, and only after a crash or a timeout, and one fix round after a refusal
    while tries < 2:
        restart, tries = tries, tries + 1
        if restart and (over := "end time" if past_end(io, state) else "spending cap" if at_cap(state) else ""):  # the work stays in the worktree, where a later run's builder finds it
            io.comment(n, f"Drain stopped: the {over} was reached, so the builder was not restarted. Last reason: {note}")
            return False, tokens
        if restart and state.get("limited"):  # another session met the usage limit, so this story counts no failure either
            state["limited"].append(n)
            io.comment(n, f"Drain stopped: {agent_loop.USAGE_LIMIT_REASON} in another session, so the builder was not restarted. Last reason: {note}")
            return False, tokens
        state["sessions"] += 1
        out = io.build(issue, worktree, note)
        tokens += out.get("tokens", 0)
        if note.startswith(WAYS_OUT):  # the one body edit of the fix round: the reply's Removes lines join the story
            io.declare(n, [ln.strip() for ln in out.get("summary", "").splitlines() if re.match(r"\s*Removes (tests|assertions):", ln)])
        if out.get("no_commit") and not io.policy_stop(n, worktree):  # the work may already be met, so a fresh reader judges the report
            report = out.get("summary", "").strip()
            verdict = io.read_report(issue, worktree, report)
            if verdict["verdict"] == "pass":
                try:
                    finish(io, worktree, n, report, stage="met")
                except CloseRefused:  # a rebuild would meet the same refusal, so it waits in Backlog
                    io.set_card(n, {"status": "Backlog"})
                    state["tokens"] += tokens
                    raise
                return True, tokens
            if verdict["verdict"] == "findings":
                if not fixed:
                    fixed, tries, note = True, restart, f"{UNPROVEN}\n\n{verdict['text'][:2000]}"
                    continue
                io.saved.add(n)
                io.comment(n, f"{IDLE} its builder left no commit on the branch, and the fresh reader did not pass the report as proof that the work is already met.\n\n"
                              f"Unproven:\n{verdict['text'][:2000]}\n\nThe builder's report:\n{report[:2000] or 'none'}")
                return False, tokens
            out = ({**verdict, "done": False, "reason": f"{agent_loop.USAGE_LIMIT_REASON}: {verdict['text']}"} if verdict.get("usage_limit")
                   else {"done": False, "reader_failed": verdict["text"]})
        if out.get("held"):  # a second findings verdict holds the story, so the builder is not restarted
            io.comment(n, held := held_comment(worktree, out["held"], out.get("earlier", "")))
            if queue is not None:  # the drain may build it once more with the finding
                state.setdefault("again", {})[n] = f"{AGAIN}\n\n{held}"
            return False, tokens
        if out.get("reader_failed"):  # no finding, so the comment never starts with HELD, and no builder restarts
            io.comment(n, f"Drain stopped: reader failed, so nothing was pushed. The branch is kept in {worktree} and the story goes back to Ready. {out['reader_failed']}")
            return False, tokens
        if out.get("refused") and not fixed:  # the first refusal goes back to the builder, which keeps the story In Progress
            fixed, tries, note = True, restart, f"{WAYS_OUT}\n\n{out['refused']}"
            continue
        if out.get("refused"):  # the landing would refuse the commit, so it parks as a refused landing does and no reader was paid
            io.saved.add(n)
            io.comment(n, f"Drain blocked: Landing failed: {REFUSED} weakened-test\n\n{out['refused']}")
            return False, tokens
        if out.get("usage_limit"):  # the story goes back to Ready unblocked, and the drain starts no new builder
            state.setdefault("limited", []).append(n)
            if "reset" in out:  # the latest reset any session named, since the run cannot carry on before it
                state["reset"] = max(out["reset"], state.get("reset", 0))
            io.comment(n, f"Drain stopped: {out['reason']}")
            notify(limit_stop(state))
            return False, tokens
        if out.get("fatal"):  # a reason a restart cannot fix blocks the story and starts no new session
            io.comment(n, f"Drain blocked: {out['reason']}")
            return False, tokens
        if out["done"]:
            if not re.search(r"^\s*Run output:", out.get("summary", ""), re.M):  # ask once, and never send a report with no run output on
                if not asked:
                    asked, tries, note = True, restart, NO_RUN_OUTPUT
                    continue
                io.saved.add(n)
                io.comment(n, f"Drain blocked: the builder's report has no line starting `Run output:` after it was asked once.\n\nThe builder's report:\n{out.get('summary', '').strip()[:2000] or 'none'}")
                return False, tokens
            if queue is not None and io.commits(worktree) > 0:  # the slot ends at the commit, and the landing queue validates and lands it
                queue(issue, worktree)
                return None, tokens
            try:
                closed, note = land_and_close(io, worktree, n)
            except CloseRefused:  # work_story ends the story and logs no second row, so the tokens are counted here
                state["tokens"] += tokens
                raise
            if closed:
                return True, tokens
        else:
            note = out["reason"]
        if out.get("idle"):  # no later drain rebuilds a story whose rounds changed nothing: the owner decides
            io.saved.add(n)
            io.comment(n, f"{IDLE} {note}\n\nThe builder's last reply:\n{out.get('summary', '').strip()[:2000] or 'none'}")
            io.queue_owner(n, {"why": "its builder's rounds changed nothing, so it waits in Backlog. The story comment holds the builder's last reply."})
            return False, tokens
        if policy_stopped(io, n, worktree):
            return False, tokens
        if out["done"]:  # a failed landing is neither a crash nor a timeout
            report = "" if io.commits(worktree) else f"\n\nThe builder's last report:\n{out.get('summary', '').strip()[:2000] or 'none'}"  # it may say why the story is unfinished
            io.comment(n, f"Drain blocked: {note}{report}")
            if queue is not None:  # with the queue, only a builder that committed nothing lands here, and the drain may build it once more
                state.setdefault("again", {})[n] = f"{AGAIN}\n\n{note}{report}"
            return False, tokens
        if out.get("stuck") or out.get("capped"):  # the loop's stuck check or backstop decided the story stops; the stopped row takes this comment as its reason
            io.comment(n, f"Drain stopped: {note}")
            return False, tokens
    saved = io.save_work(worktree, n)
    if saved:  # the one comment names where the work is, so a split starts from it
        io.comment(n, f"{SAVED} story/{n}, which no drain lands by itself.\n- Files changed: {', '.join(saved)}\n- Stop reason: {note}")
    else:
        io.comment(n, f"Drain blocked: the builder crashed or timed out again after its one restart on {worktree}. Last reason: {note}")
    return False, tokens


def land_batch(io, batch: list[tuple[dict, Path]], say=print) -> list[tuple[dict, str, str]]:
    """Validate and land the committed stories of one batch, one batch at a time. Two or more first stack and pass one quick validation, which
    each story's own land reuses. A batch that fails that validation lands each story on its own, so each is validated alone and only the failing one fails.
    One story lands as it always did. Returns (issue, "closed" | "failed" | "refused" | "blameless" | "waits", note) per story, where a
    blameless story's note is the NotTheStorys that says why and a waiting story's note is the CloseWaits held tuple (worktree, why, stage)."""
    if len(batch) > 1:
        io.stack([(wt, issue["number"]) for issue, wt in batch])
    rows = []
    for issue, wt in batch:
        n = issue["number"]
        try:
            closed, note = land_and_close(io, wt, n)
            rows.append((issue, "closed" if closed else "failed", note))
        except CloseWaits as exc:
            rows.append((issue, "waits", exc.held))
        except CloseRefused:  # the refusal is already on the story with its one stopped row
            rows.append((issue, "refused", ""))
        except NotTheStorys as exc:
            rows.append((issue, "blameless", exc))
    return rows


def stop_builders(io, running: dict, reasons: dict) -> None:
    """Put each story this run was building back on Ready and release its claim, so a stopped run strands no claim. Each effect is tried on its own."""
    for issue in running.values():
        n = issue["number"]
        attempt(lambda: io.keep_open(n, reasons.get(n, "drain was stopped before the builder landed")), lambda: io.release(n))


def _stop_on_term(signum, frame):
    """SIGTERM ends a run the same way Ctrl-C does, so the run releases its claims and lock on the way out."""
    raise KeyboardInterrupt


def _hangup_handler():
    """A SIGHUP, such as a closed terminal, ends a run the same way, because builder and validation sessions do not get the hangup themselves."""
    terminal = [name for name in ("stdout", "stderr") if getattr(sys, name).isatty()]  # read now: a closed terminal may no longer say it is one

    def stop(signum, frame):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)  # a closing terminal can hang up twice, and the second must not cut the cleanup short
        for name in terminal:  # a write to a closed terminal raises, which would skip the cleanup
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
        raise KeyboardInterrupt

    return stop


def log_queue(io, state: dict, stories: list[dict]) -> None:
    """Log a queue row when the stories this run can still start have changed, in the order it takes them. `status` and `watch` name the next Ready story
    from the latest row, so they never read the board themselves."""
    # each story as the next Ready line shows it: its priority, number and title cut to 90 characters
    ready = [[i["number"], f"{priority(i) + ' ' if priority(i) else ''}#{i.get('number')} {textwrap.shorten(str(i.get('title') or ''), 90, placeholder='...')}"]
             for i in stories[:OPEN_SHOWN]]
    if ready != state.get("ready"):
        state["ready"] = ready
        agent_loop.log_stage(f"run-{io.repo.name}", io.repo.name, "queue", slug=io.slug, ready=ready)


def drain(io, state: dict, sleep=time.sleep, say=print) -> int:
    """Run the loop until no story is left to start. Returns 0 when it ended and 1 when the run stops early: OliverCode's
    checkout is blocked, GitHub's hold is still on after its reset, or the open stories could not be read. A stop (Ctrl-C, SIGTERM or SIGHUP) releases
    the claims of the stories it was building and returns to Ready without waiting for their builders. No new story starts once OliverCode's
    checkout leaves the head the run started on, which `state['moved']` then names, once a validation called a command that is gone, once the
    end time has passed, or once the spend reached the cap. None starts while the disk is nearly full, and `state['disk']` then holds the free space."""
    if blocker := io.checkout_blocker():  # nothing builds until the checkout can take a landing
        agent_loop.log_stage(f"run-{io.repo.name}", io.repo.name, "stopped", reason=blocker)
        say(f"Drain stopped: {blocker}.")
        return 1
    running: dict = {}
    pool = ThreadPoolExecutor(max_workers=max(1, io.limit()))
    lander = ThreadPoolExecutor(max_workers=1)  # one batch validates and lands at a time, so validation load stays bounded
    waiting: deque = deque()  # committed stories the queue has not taken yet
    committed: dict = {}  # number -> issue of each story committed and not yet settled by the landing queue
    landing: dict = {}  # the one batch in flight: its future -> its stories
    waits, reported, filled, mismatched = 0, set(), set(), set()
    skipped = state["skipped"]  # story number -> the kind of reason the run did not start it
    reasons = state["why"]  # story number -> that reason in words, which the run-end row keeps
    stopped = False
    hold_waited = False
    checked, base_red, told = (None, 0), "", ""  # closed and base-held counts at the last base check, its failing line, the red lines last said
    low = ""  # the free space at the last pick, when a nearly full disk held it back
    state.setdefault("head", io.code_head())  # the code this run started on
    due = time.monotonic() + RECHECK  # when the next pick during a build or landing reads the board again
    open_now = 0  # the open stories at the last read
    globals()["last_notice"] = time.monotonic()  # this run's quiet starts now

    def halted() -> bool:
        """True once no new story may start. The first call that finds a gone command tells the owner."""
        head = io.code_head()
        if head and state["head"] and head != state["head"]:
            state["moved"] = head
        if state.get("gone") and not state.get("gone_told"):  # kept in the state, so a second pass for a queued story says nothing again
            state["gone_told"] = True
            say(f"No new story starts: validation calls a command that is gone: {next(iter(state['gone'].values()))}")
            notify("Validation calls a command that no longer exists, so no new story starts.")
        if getattr(io, "checkout_held", False):  # a close was refused for the checkout: nothing starts until it is clean, and a clean one is updated
            if io.checkout_blocker():
                return True
            io.checkout_held = False
        ended = past_end(io, state, say)
        if ended and not state.get("end_told"):
            state["end_told"] = True
            say(f"No new story starts. {END_REACHED}")
        return bool(at_cap(state, say) or ended or state.get("moved") or state.get("gone"))

    def enqueue(issue: dict, worktree: Path) -> None:
        committed[issue["number"]] = issue
        waiting.append((issue, worktree))

    def retry(issue: dict, brief: str) -> bool:
        """Start a stopped story's builder once more in this run, still claimed, with `brief` as its note. False when it had its one retry or no story may start."""
        n = issue["number"]
        if n in state.setdefault("refused", []) or halted():
            return False
        state["refused"].append(n)
        state.setdefault("fix", {})[n] = brief
        io.saved.discard(n)
        running[pool.submit(work_story, io, issue, state, enqueue)] = issue
        return True

    def settle(fut) -> None:
        batch = landing.pop(fut)
        try:
            rows = fut.result()
        except Exception as exc:  # a crashed queue blocks the stories it held and the run goes on
            say(f"The landing queue crashed: {exc!r}")
            rows = [(issue, "crashed", repr(exc)) for issue, _ in batch]
        for issue, status, note in rows:
            n = issue["number"]
            committed.pop(n, None)
            if status == "failed":  # the first landing that fails on the builder's work goes back to it with the reason
                weak = f"{REFUSED} weakened-test" in note
                stop = note.partition("\n\n")[2] if weak else note  # a weakened-test refusal's gate text follows its first line
                if (weak or re.search(r"RESULT (validate-failed|cut-grew)\b", note)) and retry(issue, f"{WAYS_OUT if weak else AGAIN}\n\n{stop}"):
                    continue
            if status == "closed":
                state["closed"].append(n)
            elif status == "waits":
                state.setdefault("waiting", {})[n] = note
            elif status == "blameless":
                attempt(lambda: put_back(io, state, n, note))
            else:
                state["blocked"].append(n)
            if status in ("failed", "crashed"):  # no builder restarts for a landing, so the story goes back to Ready with the reason
                why = note if status == "failed" else f"the landing queue crashed with {note}."
                attempt(lambda: io.comment(n, f"Drain blocked: {why}"), lambda: io.keep_open(n))
            if status != "waits":  # a landed story that waits on the limit keeps its claim until its close
                attempt(lambda: io.release(n))

    def start_batch() -> None:
        """Hand every committed story that waits to the queue, when no batch is in flight."""
        if waiting and not landing:
            batch = [waiting.popleft() for _ in range(len(waiting))]
            landing[lander.submit(land_batch, io, batch, say)] = batch

    def step() -> None:
        """Wait for a builder or the batch to finish, at most until the next recheck is due or START_GAP has passed since the last start, and take in what finished."""
        nonlocal due
        now, gap_over = time.monotonic(), io.last_start + START_GAP
        end = min(due, gap_over) if gap_over > now else due
        done, _ = wait([*running, *landing], timeout=max(0.0, end - now), return_when=FIRST_COMPLETED)
        io.reread = time.monotonic() >= due  # a deadline, so builders that finish often never put the live read off
        if io.reread:
            due = time.monotonic() + RECHECK
        reap([f for f in done if f in running])
        for fut in [f for f in done if f in landing]:
            settle(fut)
        io.beat([i["number"] for i in running.values()])
        if running and time.monotonic() - last_notice >= HEARTBEAT:
            on = ", ".join(f"#{i['number']}" for i in running.values())
            notify(f"Still running: working on {on}, {len(state['closed'])} stories landed so far, {open_now} open.")

    def reap(finished) -> None:
        for fut in finished:
            issue = running.pop(fut)
            try:
                closed, used = fut.result()
            except Exception as exc:  # one crashed worker blocks its own story and the run goes on
                closed, used = False, 0
                n = issue["number"]
                say(f"Story #{n} crashed: {exc!r}")
                attempt(lambda: io.comment(n, f"Drain blocked: the worker crashed with {exc!r}."), lambda: io.keep_open(n))  # work_story's finally has released the claim already
            state["tokens"] += used
            if closed is None:  # committed: its slot is free and the landing queue has the story
                continue
            if brief := state.get("again", {}).pop(issue["number"], ""):  # work_story kept the claim for this retry
                if retry(issue, brief):
                    continue
                attempt(lambda: io.release(issue["number"]))
            if closed:
                state["closed"].append(issue["number"])
            elif not any(issue["number"] in state.get(k, ()) for k in ("limited", "gone", "base", "waiting")):  # none of these is a failed round
                state["blocked"].append(issue["number"])
        io.beat([i["number"] for i in running.values()])

    try:
        while True:
            start_batch()  # before any hold or read failure ends the loop, so a committed story is never left waiting
            if halted():  # the stories in flight finish, then the run ends
                if running or landing:
                    step()
                    continue
                break
            until = gh_budget.blocked_until()
            if until and until - time.time() <= HOLD_WAIT_MAX:  # a hold that ends within the hour is waited out, once
                if running or landing:  # builders and the batch in flight finish first, and their board writes are already queued by the hold
                    step()
                    continue
                reset = time.strftime("%H:%M", time.localtime(until))
                if hold_waited:
                    state["held"] = f"GitHub's rate-limit hold was still on after the reset it named, about {reset}"
                    agent_loop.log_stage(f"run-{io.repo.name}", io.repo.name, "stopped", reason=state["held"])
                    say(f"Drain stopped: {state['held']}.")
                    notify("Stopped at GitHub's limit, which is still on. Start it again later.")
                    return 1
                hold_waited = True
                notify(f"Paused for GitHub's limit. Back at about {time.strftime('%-I:%M', time.localtime(until))}.")
                agent_loop.log_stage(f"run-{io.repo.name}", io.repo.name, "waiting", reason=f"GitHub's rate-limit hold lasts until about {reset}")
                say(f"Waiting for GitHub's rate-limit reset at about {reset}.{waiting_line(state)}")
                sleep(max(0.0, until - time.time()) + 1)
                gh_budget.replay()  # the writes queued during the hold go first
                continue
            hold_waited = False
            close_held(io, state, say)
            close_waiting_in_qa(io, say, state["closed"])  # every read, so a close the checkout refused is retried
            issues = io.list_open()
            if issues is None:
                if running or landing:  # builders and the batch in flight settle first, so no committed story is left claimed
                    step()
                    continue
                if unread := getattr(io, "unread", ""):
                    agent_loop.log_stage(f"run-{io.repo.name}", io.repo.name, "stopped", reason=unread)
                    say(f"Drain stopped: {unread}.")
                    return 1
                say("Drain stopped: the open stories were not read.")
                return 1
            titles = {i["number"]: i["title"] for i in issues}
            open_now = len(issues)
            for n in io.newly_gated([i for i in issues if not is_epic(i)]):  # every open story, so a label added to a story this run holds is told too
                notify(titles[n])  # the title is the thing to do
            for issue in issues:  # a story edited since an earlier drain of this run stopped it is built again
                if (n := issue["number"]) in state.get("carried", {}) and state["carried"][n] != text_mark(issue):
                    del state["carried"][n]
                    state["blocked"].remove(n)
            skip = set(state["closed"]) | set(state["blocked"]) | set(state.get("base", ())) | set(state.get("waiting", ())) | {i["number"] for i in running.values()} | set(committed)
            todo, still_open = [], {i["number"] for i in issues}
            for issue in sorted((i for i in issues if i["number"] not in skip and not is_epic(i)), key=rank):
                kind, why = skip_reason(issue, io.repo)
                if why == NO_AREA and issue["number"] not in filled:  # a Ready story gets its Files area once per drain, just before it builds
                    filled.add(issue["number"])
                    if io.add_files_area(issue):
                        kind, why = skip_reason(issue, io.repo)
                    else:
                        why += " and none could be found"
                if why:  # each skipped story is named once per drain, with the reason
                    skipped[issue["number"]] = "owner" if owner_gated(issue) else kind
                    reasons[issue["number"]] = why
                    if issue["number"] not in reported:
                        reported.add(issue["number"])
                        say(f"Skipped #{issue['number']}: {why}.")
                    continue
                if intake.SIZE_LINE.search(issue.get("body") or "") and (text_size := intake.size_of(issue)) != str(issue["size"]).strip().upper() and issue["number"] not in mismatched:
                    mismatched.add(issue["number"])
                    say(f"#{issue['number']}: its card says Size {issue['size']} but its text says {text_size}; the card is set to {text_size} (#1342, #1348).")
                    io.set_card(issue["number"], {"size": text_size})
                if held := io.blockers(issue, still_open):  # a story waits until every blocker is closed, and the skip names the blocker
                    skipped[issue["number"]] = "blocker"
                    reasons[issue["number"]] = f"it is blocked by open {', '.join(f'#{b}' for b in held)}"
                    if (issue["number"], tuple(held)) not in reported:
                        reported.add((issue["number"], tuple(held)))
                        say(f"Skipped #{issue['number']}: {reasons[issue['number']]}.")
                    continue
                if skipped.get(issue["number"]) != "claimed":  # a claim is read again below, and only its end clears that reason
                    skipped.pop(issue["number"], None)
                    reasons.pop(issue["number"], None)
                todo.append(issue)
            state.pop("red", None)  # set again below while a red staging holds a routine story, so the run-end row can say so
            state.pop("disk", None)  # and this one while a nearly full disk holds the picks
            held_since = len(state.get("base", ())) > checked[1]  # a held story leaves `todo`, and its base still needs the check and a fix story
            if (todo or held_since) and (free := low_disk(io, state, say)):
                state["disk"] = free
                if not low:
                    say(f"No builder starts: the disk that holds the worktrees has {free} free, under {storage.readable(storage.DISK_FLOOR)}.")
            low = state.get("disk", "")
            if (todo or held_since) and not low:  # a base check writes a worktree, so a nearly full disk gets none
                counts = len(state["closed"]), len(state.get("base", ()))
                if checked != counts:  # the base is checked once per run and again after each landing or story it held, then afresh
                    base_red = io.base_failure(fresh=counts[1] > checked[1])
                    checked = counts
                    try:
                        filed = base_red and io.fix_story(base_red, [i for i in issues if not is_epic(i)])
                    except Exception as exc:  # noqa: BLE001 -- a filing that breaks never ends the drain
                        say(f"No fix story was filed for the failing base: {type(exc).__name__}: {exc}.")
                        filed = None
                    if filed:
                        io.reread = True  # the new card is read live, so this pick can take the story
                        continue
                red = "; ".join(filter(None, (base_red, io.ci_failure())))  # CI ends on its own time, so each batch of picks reads it
                if red and red != told:
                    say(f"Staging fails validation: {red}. Only P0 stories build until it passes.")
                    if not told:
                        notify(f"Staging fails validation ({red}). Routine stories wait until staging passes.")
                told = red
                if red:
                    if any(intake.priority_of(i) != "P0" for i in todo):
                        state["red"] = red
                    todo = [i for i in todo if intake.priority_of(i) == "P0"]
            busy = [intake.files_area(i.get("body") or "") for i in [*running.values(), *committed.values()]]  # a story building, validating or landing holds its files; one overlap rule, shared with the planner
            stopped_for_restart = restart_hold(io, state, say)  # none starts while a restart of the computer is required
            started, taken = False, set()  # `taken`: the stories another session claims, which this run cannot start
            for issue in todo:
                if low or stopped_for_restart or state.get("limited") or (state.get("waiting") and gh_budget.blocked_until("rest")) or halted() or len(running) >= io.capacity(len(running)):  # no builder starts on a nearly full disk, once one has hit the usage limit, while a landed story waits on the write limit or once the run is halted
                    break
                areas = intake.files_area(issue.get("body") or "")
                if any(intake.overlaps(areas, b) for b in busy):
                    continue
                if claim := io.claimed(issue):
                    taken.add(issue["number"])
                    skipped[issue["number"]], reasons[issue["number"]] = "claimed", f"it is {claim}"
                    if (issue["number"], "claimed") not in reported:  # once per drain, though a renewed claim changes its time
                        reported.add((issue["number"], "claimed"))
                        say(f"Skipped #{issue['number']}: it is {claim}.")
                    continue
                skipped.pop(issue["number"], None)  # a story that starts was not skipped at the run's end
                reasons.pop(issue["number"], None)
                io.claim(issue["number"], issue.get("size") or "")
                state.setdefault("texts", {})[issue["number"]] = text_mark(issue)  # the text its builder was given
                running[pool.submit(work_story, io, issue, state, enqueue)] = issue
                io.last_start = time.monotonic()
                busy.append(areas)
                started = True
            log_queue(io, state, [i for i in todo if i["number"] not in taken | {r["number"] for r in running.values()}])
            start_batch()
            io.beat([i["number"] for i in running.values()])
            if not running and not landing:
                if todo and not started and (waits < FULL_WAITS or base_red) and io.capacity(0) == 0 and not low and not stopped_for_restart and not state.get("limited"):
                    if not waits:  # said once, since `waits` never resets
                        why = ("for a builder held by another repo's run, checking every 5 minutes until the failing base is fixed (the base-fix story starts first)" if base_red
                               else f"for a builder held by another repo's run, checking every 5 minutes for at most {FULL_WAITS * 5} minutes")
                        agent_loop.log_stage(f"run-{io.repo.name}", io.repo.name, "waiting", reason=why)
                        say(f"Waiting {why}.")
                    waits += 1
                    sleep(300)
                    continue
                break
            step()
    except BaseException:  # Ctrl-C, SIGTERM or SIGHUP: the stories in flight go back to Ready and their claims go, then the stop goes on
        stopped = True
        unfinished = {i["number"]: i for i in [*running.values(), *committed.values()]}
        reasons = {}
        for fut, batch in landing.items():  # the batch in flight is waited for, so a story it lands is not put back on Ready
            try:
                rows = fut.result()
            except BaseException:
                rows = [(issue, "crashed", "") for issue, _ in batch]
            for issue, status, _ in rows:
                if status == "refused":
                    reasons[issue["number"]] = "its landing was refused"
                if status == "closed":
                    state["closed"].append(issue["number"])
                    unfinished.pop(issue["number"], None)
                    attempt(lambda: io.release(issue["number"]))
        stop_builders(io, unfinished, reasons)
        say(f"Drain stopped: {len(unfinished)} building stories released to Ready. Their builders are not waited for.")
        raise
    finally:
        pool.shutdown(wait=not stopped)
        lander.shutdown(wait=not stopped)
    if state.get("limited"):
        say(f"Drain stopped for the usage limit: {agent_loop.USAGE_LIMIT_REASON}, so no new builder started.")
    say(f"Drain done: {len(state['closed'])} stories closed, {len(state['blocked'])} blocked, {state['sessions']} sessions, {state['tokens']:,} tokens.")
    return 0


def resolve_repo(name: str) -> Path | None:
    """A path, or a repo folder under repoRoot, its worktree folders or beside OliverCode, with a readable backlog config."""
    cfg = placement_config()
    for path in (Path(name).expanduser(), cfg.root / name, *(f / name for f in placement.worktree_folders(cfg)), OC_ROOT.parent / name):
        if has_backlog_config(path):
            return path.resolve()
    return None


def attempt(*effects) -> None:
    """Run each best-effort effect in order, so one that fails never stops the next."""
    for effect in effects:
        try:
            effect()
        except Exception:
            pass


def local_claims(slug: str) -> list[int]:
    """The story numbers of `slug` that hold a runner's local claim, so when a run takes the repo's lock, each is a claim a runner's process left
    behind, or one whose release comment is still to be posted. Any other claim under another agent is a chat session's, which
    only ages out."""
    claims = gh_budget.read_claims()
    prefix = f"{slug}#"
    return sorted(int(key[len(prefix):]) for key, mine in claims.items()
                  if key.startswith(prefix) and key[len(prefix):].isdigit() and (mine.get("agent") == "drain" or mine.get("release")))


def take_run(io, slug: str, who: str, say=print) -> bool | None:
    """Take the repo's run lock, or join the run that holds it. True when this process now holds the run. When another run is live, the holder is
    named and nothing starts. A dead holder's lock is taken over, its claims are released and the queue resumes from the board.
    None when OliverCode may write nothing in the repo: one line says why, no lock is taken and no claim is released."""
    if why := io.write_refusal():
        say(f"Refused: no run starts for {slug}: {why}.")
        return None
    now = time.time()
    held, taken, why = run_lock.acquire(slug, who, now)
    if held:
        say(f"No second run starts for {slug}: {run_lock.describe(held, now)} It reads the board each pass, so every open story joins its queue in priority order.")
        return False
    if taken:
        say(f"Took over the run lock for {slug} from {taken.get('who')}, because {why}. The queue resumes from the board.")
    stale = sorted(set(taken.get("building") or []) | set(local_claims(slug)))  # no live run holds the repo, so every claim a runner left is stale
    if released := [n for n in stale if io.release(n) is not False]:  # a release that cannot be posted says so itself
        say(f"Released the claims no run holds: {', '.join(f'#{n}' for n in released)}.")
    return True


def slug_of(repo: Path) -> str:
    cfg = backlog_config(repo)
    return cmd_dispatch.origin_slug(repo, f"{cfg['repoOwner']}/{cfg['repoName']}")  # a fork reads its own origin


def detach(argv: list[str], repo: Path, spawn=subprocess.Popen, env: dict | None = None) -> int:
    """Start this drain again as its own session with its output in a log, so it outlives the chat or terminal that started it.
    Python runs unbuffered, so a line is in the log as soon as the drain says it."""
    log = failure_log.home() / "logs"
    log.mkdir(mode=0o700, exist_ok=True)
    agent_loop.roll(log / f"drain-{repo.name}.log")
    with open(log / f"drain-{repo.name}.log", "a", encoding="utf-8") as out:
        spawn([sys.executable, "-u", str(OC_ROOT / "scripts" / "olivercode"), "drain", *argv, "--foreground"], stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True, env=env)
    print(f"Drain started for {repo.name} in its own process. Log: {out.name}. Follow it with `olivercode watch {repo.name}`.")
    return 0


def parse_args(argv: list[str]) -> dict | None:
    """The options of a `drain` command, or None when it would print its use: a plain drain of one repo, a heads down run of one or more repos with
    `--hours`, or `--stop` alone. `repos` holds the repos in the order named, and each option given sits under its name without the dashes."""
    if argv == ["--stop"]:
        return {"repos": [], "stop": True}
    args, options = list(argv), {"repos": []}
    while args:
        arg = args.pop(0)
        if not arg.startswith("-"):
            options["repos"].append(arg)
        elif arg == "--foreground":
            options["foreground"] = True
        elif arg not in ("--parallel", "--hours", "--cap", "--goal") or not args or args[0].startswith("--"):
            return None
        elif arg == "--goal":
            options["goal"] = args.pop(0)
        else:
            try:
                number = (int if arg == "--parallel" else float)(args.pop(0))
            except ValueError:
                return None
            if not 0 < number <= MOST:  # also refuses nan
                return None
            options[arg[2:]] = number
    if "hours" in options:
        fits = options["repos"] and not options.keys() & {"parallel", "foreground"}
    else:
        fits = len(options["repos"]) == 1 and "goal" not in options
    return options if fits else None


def command_drain(argv: list[str], io_factory=Io, sleep=time.sleep, exit_now=os._exit, spawn=subprocess.Popen) -> int:
    """`drain REPO` works the repo's open stories with headless builders, or hands several repos to a heads down run with `--hours`."""
    if (options := parse_args(argv)) is None:
        print(f"Usage: {cli.usage_line('drain')}")
        return 2
    from lib import cmd_headsdown  # it imports this module, so the import waits until a drain command runs
    if "stop" in options or "hours" in options:
        run = cmd_headsdown.Io()
        run.spawn = spawn
        if "stop" in options:
            return cmd_headsdown.stop(run)
        return cmd_headsdown.start(options["repos"], options["hours"], options.get("cap", cmd_headsdown.CAP), options.get("goal", ""), io=run)
    name = options["repos"][0]
    repo = resolve_repo(name)
    if repo is None:
        print(f"Refused: {name} is not a repo with docs/backlog-config.json.")
        return 1
    if cmd_dispatch.is_engine(repo):
        print(cmd_dispatch.ENGINE_REFUSAL)
        return 1
    by_run = os.environ.get(END_ENV) == str(cmd_headsdown.end_path())  # the heads down run started this drain
    config = repo / BACKLOG_CONFIG
    # shortcut: a repo with a local config is not checked, check the two merged when placeholders are seen to get past one.
    if not by_run and config.is_file() and not (repo / LOCAL_BACKLOG_CONFIG).is_file():
        try:
            unset = backlog_setup.load_config(config) is None
        except backlog_setup.SetupError as error:
            print(f"Refused: {error}")
            return 1
        if unset:
            print(f"Refused: {name} has no board yet, because {BACKLOG_CONFIG} still holds the example's placeholders. "
                  f"Run `olivercode backlog-setup {shlex.quote(str(repo))} --apply`, then drain it again.")
            return 1
    slug = slug_of(repo)
    if not by_run and any(r["slug"] == slug for r in cmd_headsdown.active(time.time()).get("repos", [])):
        print(f"Refused: the heads down run in progress names {slug} and starts that repo's drains itself. Stop the run with `olivercode drain --stop`.")
        return 1
    if "foreground" not in options:
        return detach(argv, repo, spawn)
    io, pid = io_factory(repo, slug, parallel=options.get("parallel")), os.getpid()
    on_main = threading.current_thread() is threading.main_thread()  # signal handlers can only be set on the main thread
    previous = {signal.SIGTERM: signal.signal(signal.SIGTERM, _stop_on_term)} if on_main else {}
    if on_main and signal.getsignal(signal.SIGHUP) == signal.SIG_DFL:  # nohup's ignore stays
        previous[signal.SIGHUP] = signal.signal(signal.SIGHUP, _hangup_handler())
    code, state, ran, restart = 0, new_state(), False, False
    state["end_file"] = os.environ.pop(END_ENV, "")  # taken out, so no builder or validation this run starts inherits it
    state["carried"] = {int(n): mark for n, mark in json.loads(os.environ.pop(STOPPED_ENV, "{}")).items()}
    state["blocked"], state["texts"] = list(state["carried"]), dict(state["carried"])
    carried = json.loads(os.environ.pop(SPEND_ENV, "{}"))
    if not by_run:
        state["spend"] = {"repos": [{"slug": slug}], "start": carried.get("start", time.time()), "spent": 0.0, "partial": False,
                          "cap": options.get("cap", cmd_headsdown.CAP)}
        state["counted"] = set()
        cmd_headsdown.read_spend(state["spend"], state["counted"])
        state["spend"]["spent"] = max(state["spend"]["spent"], carried.get("spent", 0.0))  # a row the run log rolled away stays counted
    try:
        if not (taken := take_run(io, slug, f"drain {repo.name}")):
            return 1 if taken is None else 0
        ran = True
        with run_lock.Heartbeat(slug, pid, also=getattr(io, "refresh_claims", None)):
            code = drain(io, state, sleep=sleep)
            while code == 0 and run_lock.release(slug, pid):  # a story another thread queued as this run ended is worked before the lock goes
                code = drain(io, state, sleep=sleep)
            restart = code == 0 and bool(state.get("moved")) and not state.get("limited") and not past_end(io, state) and not at_cap(state)  # a new run would only meet the usage limit again, or start nothing
    except KeyboardInterrupt:  # drain has released its claims and said so; the lock goes in the finally below
        code = 130
    finally:
        run_lock.release(slug, pid)
        if ran:
            if restart:  # before the run-end row, where `watch` stops reading
                agent_loop.log_stage(f"run-{repo.name}", repo.name, "restarting",
                                     reason=f"OliverCode moved from {state['head'][:8]} to {state['moved'][:8]}, so the drain starts again on the new code.")
            why = (f"The run stopped for the usage limit: {agent_loop.USAGE_LIMIT_REASON}." if state.get("limited")
                   else f"The run stopped: {state['held']}." if state.get("held")
                   else "The run stopped: validation calls a command that is gone." if state.get("gone")
                   else "The run was interrupted." if code == 130
                   else "The run crashed." if sys.exc_info()[0]
                   else f"The run stopped: {getattr(io, 'unread', '') or 'the open stories were not read'}." if code
                   else f"The run stopped: the disk is nearly full, with {state['disk']} free." if state.get("disk")
                   else f"Routine stories wait because staging fails validation: {state['red']}." if state.get("red")
                   else f"Stories wait because the base branch fails validation: {next(iter(state['base'].values()))}." if state.get("base")
                   else "")  # `watch --until-exit` prints it
            if getattr(io, "hold_told", ""):
                why = f"{why} {io.hold_told}".lstrip()
            if past_end(io, state):  # beside any other reason, so the next step never says to start the drain again
                why = f"{why} {END_REACHED}".lstrip()
            if at_cap(state):  # first, since the run log cuts a long reason
                why = f"{state['capped']} {why}".rstrip()
            left = {n: text for n, text in state["why"].items() if n not in state["closed"]}
            limit = {"usage_limit": True, **({"reset": state["reset"]} if "reset" in state else {})} if state.get("limited") else {}
            agent_loop.log_stage(f"run-{repo.name}", repo.name, "run-end", slug=slug, landed=len(state["closed"]), stopped=len(state["blocked"]),
                                **({"waiting": len(state["waiting"])} if state.get("waiting") else {}),
                                **({"reason": why} if why else {}), **({"skipped": left} if left else {}), **limit,
                                **({"carried": len(state["carried"])} if state["carried"] else {}))
            if not restart:  # the new drain claims at once, and the drain that ends without a restart runs both
                try:
                    io.find_bugs()
                except Exception as exc:  # noqa: BLE001 -- bug intake never hides the run's end
                    print(f"drain: bug intake failed open: {type(exc).__name__}: {exc}", file=sys.stderr)
                if code != 130 and not sys.exc_info()[0]:  # a stopped or crashed run leaves it to the daily job
                    clear_leftovers(io)
            landed, retry = len(state["closed"]) + len(state.get("waiting", ())), len(state["blocked"]) + len(state.get("base", ()))
            count = f"{landed} {'story' if landed == 1 else 'stories'} landed.{waiting_line(state)}"
            stops = " ".join(filter(None, (limit_stop(state) if state.get("limited") else "", state.get("capped"))))
            ended = f"{stops} {count}" if stops else f"Done: {count} {retry} will try again."
            if state.get("disk"):
                ended += f" The disk is nearly full: {state['disk']} free."
            notify(f"{ended}{skipped_summary({n: k for n, k in state['skipped'].items() if n not in state['closed']}, repo.name)}")
        if code == 130:
            run_scope.stop_all()  # the exit below runs no finally block, so a builder's processes and temp folder end here
        for sig, handler in previous.items():  # put back after stop_all, so a second hangup cannot end the process while it works
            signal.signal(sig, handler)
    if code == 130:  # builder threads would hold the exit until their sessions end, so a stopped run ends the process here
        sys.stdout.flush()
        sys.stderr.flush()
        exit_now(130)
    if restart:  # the lock is gone, so the new process can take it
        ends = {END_ENV: state["end_file"]} if state["end_file"] else {}
        stopped = {n: state["texts"][n] for key in ("blocked", "base", "gone") for n in state.get(key, ())}
        spent = {SPEND_ENV: json.dumps({k: state["spend"][k] for k in ("start", "spent")})} if "spend" in state else {}
        return detach([a for a in argv if a != "--foreground"], repo, spawn, env={**os.environ, **ends, **spent, STOPPED_ENV: json.dumps(stopped)})
    return code
