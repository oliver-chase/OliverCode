"""The drain's outside effects: `Io`, the failures a story did not cause, and the text and checks its comments and logs share."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from lib import (agent_loop, board_api, brief, claims, failure_log, figures,
                 gh_budget, gitfiles, intake, land_gate, land_steps, limits, local_config, maintain_state, owner_queue,
                 model, policy, repo_state, run_lock, saved_state, spend_record, standard, storage, validated)
from lib.open_issues import BODY_PRIORITY, fetch as fetch_open, owner_gated
from lib.story_state import Stop, Story, move
from lib.validate_gates import PROGRESS
from lib.local_config import BACKLOG_CONFIG, LOCAL_BACKLOG_CONFIG, OC_ROOT, backlog_config, has_backlog_config
from lib import placement
from lib.placement import config as placement_config

import batch_project  # noqa: E402  claims puts the backlog skill's scripts on the path
import log_action  # noqa: E402

HELD_NOTE = " The fresh reader held this story. Fix its latest finding on this branch, unless a later commit already did:\n{finding}\n"
START_GAP = 120  # seconds from a drain's last builder start before it adds another to the ones it holds
HOLD_REPORT = 600  # seconds a load hold lasts before the run report states it
DROUGHT, REPEAT = 1800, 7200  # seconds: no landing before it is said, and a refusal counts again
NOTICE_CHARS = 200  # the banner's length: macOS cuts a longer one by itself
last_notice = time.monotonic()  # the monotonic clock at the last notification, which the heartbeat waits out
announcer = None  # the running drain's banner builder, set by `drain` and cleared when the command ends
titles: dict = {}  # story number -> title, kept by the running drain so a notification names a story by words


def announce(lead: str) -> None:
    """Tell the owner LEAD with where the run stands, in the running drain's banner. With no drain running it is sent as it is."""
    (announcer or notify)(lead)


def story_words(n: int) -> str:
    return figures.short_title(titles.get(n, "a story"))


def notify(text: str) -> None:
    """One macOS notification for the owner, unless the owner saved notifications as false, when the run goes on but sends nothing (#3343).
    A missing osascript, or the suite's guard standing in for it, also sends nothing and the run goes on."""
    global last_notice
    last_notice = time.monotonic()
    if not local_config.notifications():
        return
    text = text if len(text) <= NOTICE_CHARS else text[:NOTICE_CHARS - 1] + "…"  # the state leads the text, so a cut banner still shows it
    script = f'display notification "{text.replace(chr(92), "").replace(chr(34), chr(39))}" with title "OliverCode heads down"'
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


AUDIT_SCRIPTS = OC_ROOT / "skills" / "audit" / "scripts"
FOUND_LINE = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?Found:", re.I | re.M)  # a reader's findings line: each finding, or `Found: none`
UNREAD = re.compile(r"^Unread:\s*(.*)$", re.I | re.M)  # the last line of a reader's reply: `Unread: none` or the files it did not finish
HELD = "Held by the fresh reader"  # how a held comment starts, and FINDING what its finding follows, so the next build can read it back
FINDING = "\n\nFinding:\n"
REFUSED = "Landing refused, so this story waits in Backlog:"  # a landing no retry can pass, followed by the gate's text from the land log
CALL_CAP, CAP_WAIT = "gh calls in the last minute, the cap", 60  # the per-minute read cap's text, and the seconds a comment read waits for it once
JUDGED = "Judged by a second reviewer"  # how a judgement comment starts: it quotes a reviewer, so no drain reads a cause from it
REFUSAL = re.compile(r"Landing refused(?:, so this story waits in Backlog)?: ([\w-]+)")
CONFLICTED = "The branch still conflicts with"  # opens the reason of a build that ended on a conflict
GONE = "is not a valid command"  # what `olivercode` prints for a command it no longer has
MET = "the work was already met"  # the run log's reason for a story closed on its builder's report
REPORT_BRIEF = ("You are a fresh reader. A builder made no commit and says the story's work is already met. The story may close on its report below only when "
                "the report holds, for every scenario of the story, a line starting `Run output:` followed by output of a run that proves that scenario. Read or "
                "search the worktree to check what the report claims. Answer PASS on the first line when every scenario is proven. Otherwise name each unproven "
                "scenario on its own line and say why. " + agent_loop.VERDICT_FIRST + "\n\nThe story:\n{task}\n\nThe builder's report:\n{tail}")
# Lines that differ between two runs of one failure or say nothing of it: validate_gates' timings, land's own closing lines and the smoke banner
NOISE = (PROGRESS, "=== validate: never started", "validate: gates took", "=== validate: python smoke tests FAILED", "--- validate failed", "RESULT ")
SMOKE_SUMMARY = re.compile(r"Ran \d+ tests across \d+ modules, \d+ failed: (.+)")  # smoke_runner's line naming the failed modules


class ReaderFailed(RuntimeError):
    """A reader that gave no verdict, or met a usage limit; `verdict` is agent_loop.review's reply."""

    def __init__(self, text: str, verdict: dict):
        super().__init__(text)
        self.verdict = verdict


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


def validate_twice(cwd: str | Path, story: int = 0, tests=(), fresh=False) -> tuple[int, str]:
    """agent_loop.validate_code (of `tests` alone, when given), run once more when it runs out of time, so a busy computer costs one more run, unless it went quiet, which a rerun would repeat. The log says so for `story`."""
    with agent_loop.holding("drain", fresh):
        agent_loop.WENT_QUIET.discard(str(cwd))
        code, tail = agent_loop.validate_code(cwd, **({'tests': tests} if tests else {}))
        if code == agent_loop.TIMED_OUT and str(cwd) not in agent_loop.WENT_QUIET:
            if story:
                print(f"#{story}: validation ran out of time and runs again.", flush=True)
            code, tail = agent_loop.validate_code(cwd, **({'tests': tests} if tests else {}))
    return code, tail


def failing_line(tail: str) -> str:
    """The line a story's failed validation and the base's are compared by: the name of every test that the last run's whole output marks failed (unittest, pytest, TAP or node --test; unittest keeps its FAIL: or ERROR: prefix), else the last line that says FAIL or BLOCKED or names the failed smoke modules, else the last line; timing lines and smoke counts are left out.
    shortcut: a failure with no heading beside named tests, such as a crashed module, is left out, upgrade when a story is held for one the base lacks."""
    runs = re.split(r"^--- validate failed", getattr(tail, "whole", tail), flags=re.M)  # land's log ends each of its runs with this marker
    if named := [first.strip() if first.startswith(("FAIL: ", "ERROR: ")) else "".join(agent_loop.FAILED_TEST.match(first).groups("")) for first, *_ in agent_loop.failed_blocks(runs[-2:][0])]:
        return ", ".join(sorted(agent_loop.comparable(named)))
    lines = []
    for line in (raw.strip() for raw in tail.splitlines()):
        if not line.strip("=- ") or line.startswith(NOISE):  # a bare rule names no check
            continue
        if smoke := SMOKE_SUMMARY.match(line):  # a story that adds tests changes the counts and how a module is split
            line = "smoke tests FAILED: " + ", ".join(sorted({name.split("#")[0] for name in smoke[1].split(", ")}))
        lines.append(line)
    named = [line for line in lines if "FAIL" in line or "BLOCKED" in line] or lines or ["validation failed"]
    if named[-1] in ("FAIL", "FAILED") and (before := [line for line in lines[:lines.index(named[-1])] if line not in ("FAIL", "FAILED")]):
        return before[-1]  # a step that prints its cause and then a bare FAIL
    return named[-1]


NO_AREA = "it names no Files area"


def skip_reason(issue: dict, repo: Path | None = None) -> tuple[str, str]:
    """(kind, why) drain does not start an open story now, or ("", "") when it may. Only a Ready story of the repo's own people with a board Size and a
    Files area is built."""
    if not claims.own_people(issue):  # ahead of NO_AREA, so no model reads it to add a Files area
        return "other", claims.OUTSIDER
    if owner_gated(issue):
        return "other", "it is owner-gated"
    needs = [] if issue.get("status") == "Ready" else [f"Status Ready (it is {issue.get('status') or 'empty'})"]
    if not issue.get("size"):
        needs.append("a Size (it has none)")
    if needs:  # every missing card field in one line, so one round of edits is enough
        return "other", f"it needs {' and '.join(needs)}; set {'both' if len(needs) > 1 else 'it'} on its card in the repo's Project"
    area = intake.files_area(issue.get("body") or "")
    if not area:
        return "other", NO_AREA
    if wide := intake.folders(area, repo):
        return "other", f"its Files area names the folder {wide[0]}, which would hold every other story back; name the files instead"
    return "", ""


def resolve_repo(name: str) -> Path | None:
    """A path, or a repo folder under repoRoot, its worktree folders or beside OliverCode, with a readable backlog config."""
    cfg = placement_config()
    for path in (Path(name).expanduser(), cfg.root / name, *(f / name for f in placement.worktree_folders(cfg)), OC_ROOT.parent / name):
        if has_backlog_config(path):
            return path.resolve()
    return None


class Io:
    """Every outside effect of a drain. Tests replace the methods; the defaults use REST, git, the headless loop and `olivercode land`."""

    unread = ""  # why the last board read failed, empty when it did not
    reread = False  # True makes the next board read skip the shared copy, which can be ten minutes old
    hold_since, hold_cause, load_told = None, "", ""  # when the load hold began, its cause, and the report line once it lasts HOLD_REPORT
    slot_since, slot_total, slot_who = None, 0.0, ""  # when every builder slot went to other repos' runs, the seconds that took in all, and whose runs
    calm = None  # agent_loop._tune state, carried across capacity() calls
    last_start = float("-inf")  # the monotonic clock at this run's last builder start
    base_output = ""  # the whole output of the latest failed base check
    base_red = ""  # the failing line of the base's latest check, cleared once it passes
    ready, dry = (), time.monotonic()  # the latest pick's Ready numbers, and the last drought said
    closed_dry = time.monotonic()  # the clock at the last sweep for an open, already-landed story

    def __init__(self, repo: Path, slug: str, agent: str = "drain", runner=None, parallel: int | None = None):
        self.repo, self.slug, self.agent, self.runner, self.parallel = repo, slug, agent, runner, parallel
        self.swept: set[int] = set()  # stories the idle sweep met once, so a refused close or a failing test is commented once and never retried
        self.resumed: dict[int, str] = {}  # story number -> the resume note for a branch an earlier session left
        self.base_failed: dict[str, tuple[str, bool]] = {}  # origin commit -> (the failing line of its base check this run, whether the load was above the core count when it ran), so one broken base costs one validation
        self.base_held: dict[int, str] = {}  # story number -> the base's failing line that held it, for the run report
        self.began = failure_log.stamp()  # the run log's validation rows from now on are this run's
        self.fetched: set[int] = set()  # stories whose origin fetch this run already made, so a story costs one fetch
        self.claim_start: dict[int, float] = {}  # story number -> when this run claimed it, never refreshed
        self.noted: dict[str, set[int]] = {"Claim": set(), "Claim released": set()}  # kind -> stories whose note this run posted, so a retry adds none
        self.finished = False  # set when the drain loop returns, until the next one starts
        self.claimed_at: dict[int, float] = {}  # story number -> when its claim comment was last posted, so a long build refreshes it
        self.claim_lock = threading.Lock()  # the heartbeat's refresh and a builder's release both write dispatch-claims.json, so a released story is not held again
        self.halts: dict[int, threading.Event] = {}  # story number -> the event that ends its builder, set when the board shows the story closed or moved
        self.marks: dict[int, str] = {}  # story number -> the digest of the text its latest builder was given, which its stopped row carries
        self.rounds: dict[int, int] = {}  # story number -> the rounds of its latest build, which its stopped row carries
        self.stop_rows: dict[int, Stop] = {}  # the stories this run stopped, each with its Stop, which the drain's state shares
        self.waiting: dict[int, tuple] = {}  # story number -> (worktree, why, stage) of each landed story the write limit holds, which the drain's state shares
        self.saved: set[int] = set()  # stories whose card goes to Backlog: a stopped builder's work was committed to story/N, its rounds changed nothing, its landing was refused, or its build ended on a conflict
        self.built_at: dict[int, str] = {}  # story number -> the stamp its current builder started, which bounds the policy asks it can hit
        self.fixes: dict[int, str] = {}  # story number -> the base's failing line it carries, so that failure counts as its own

    def gh(self, args: list[str]):
        """`gh` through the runner a caller injected, else the shared one that honors the GitHub hold."""
        return (self.runner or claims.gh)(args)

    def api(self, args: list[str]):
        """`gh api` with `args`, the callable the log_action and intake helpers take."""
        return self.gh(["api", *args])

    def write_refusal(self) -> str:
        """Why this run may write nothing in its repo, or "" when it may."""
        return log_action.write_refusal(self.slug, self.repo, self.api)

    def write(self, args: list[str]):
        """One REST write through `gh`, recorded in the drain's share and never refused for it, since a refused comment or reopen would leave a landed story wrong.
        While REST is held nothing is sent and nothing is recorded, and a write the per-minute call cap alone refused joins the GitHub write queue for the next replay."""
        held = gh_budget.refusal("rest")
        if not held:
            gh_budget.record_write("drain")
        done = self.gh(args)
        if done.returncode and not held and "POST" not in args and gh_budget.is_limit(done.stderr):  # a POST's response is needed, so it is no queued success
            gh_budget.enqueue(["gh", *args], cwd=str(self.repo), lane="drain")
            return subprocess.CompletedProcess(args, 0, done.stdout, done.stderr)
        return done

    def branch(self) -> str:
        """The repo's default branch, which every ancestry and count check reads."""
        return agent_loop.default_branch(self.repo)

    def now(self) -> float:
        """The clock a drain's end time is compared with."""
        return time.time()

    def code_head(self) -> str:
        """The last commit that changed the engine's files (scripts, core, the builder rules) in OliverCode's own checkout, which is the code a drain
        started now would run, or "" when git cannot say. A commit of documents or tests leaves it as it was."""
        return gitfiles.out(OC_ROOT, "log", "-1", "--format=%H", "--", "scripts", "core", "docs/BUILDER-RULES.md").strip()

    def update_checkout(self) -> bool:
        """Run `olivercode update` on the installed checkout, True when it succeeded."""
        return subprocess.run([sys.executable, str(OC_ROOT / "scripts" / "olivercode"), "update"], capture_output=True, text=True).returncode == 0

    def checkout_blocker(self) -> str:
        """Why the installed checkout cannot take a landing, or "" when it can; a clean checkout behind origin is updated, and one with tracked edits or off main gets one owner question naming the edited files, since the drain discards nothing.
        shortcut: every tracked edit is read as the owner's, upgrade when the drain writes edits to its own checkout."""
        if not agent_loop.is_engine_repo(self.repo):
            return ""
        behind, state = repo_state.main_checkout_lag(OC_ROOT, fetch=True, branch=agent_loop.default_branch(OC_ROOT))  # the install's own branch, which is staging here and not main
        if state == "unknown":
            return ""  # git could not read the checkout, so the condition is not shown cleared and an open line stays
        if state == "clean" and behind:
            if not self.update_checkout():
                return "`olivercode update` failed on the installed checkout"
        elif state == "edited" or behind:
            files = ", ".join(gitfiles.out(OC_ROOT, "diff", "--name-only", "HEAD").split()) or state
            why = f"the installed checkout is {state} ({files}) and cannot take a landing"
            owner_queue.add(self.agent, f"Drain waits on you: {why}. Ask Claude in chat to commit or discard the edits to {files}, then update OliverCode.", key="checkout-blocked",
                            decision="deleting" if state == "edited" else None)
            return why
        owner_queue.close_key("checkout-blocked", "the installed checkout can take a landing again")  # the check passes, so the owner's line on it closes (#2589)
        return ""

    def validation(self) -> list[str] | None:
        """The repo's own validation command, which a story needs before a builder starts."""
        return agent_loop.validation_command(self.repo)

    def base_passes(self, wt: Path, fresh: bool = False) -> bool:
        """True when the base worktree `wt` needs no validation, which the run log then says. A fresh check accepts only a base check's pass under an hour old."""
        ref = f"origin/{self.branch()}"
        tree = validated.working_tree(wt)
        if fresh:
            if not validated.recorded_pass(tree, validated.BASE_PASS_AGE, base=True):
                return False
            said = f"a base pass of {ref}'s tree under an hour old was used"
        # a recorded full pass for this tree means running it again learns nothing
        elif validated.is_validated(tree):
            said = f"the recorded pass for {ref}'s tree was used"
        elif validated.only_drain_landings(self.repo, ref, self.slug, self.gh):
            said = f"the last passing base was kept, since {ref} moved only by drain landings"
        else:
            return False
        print(f"Base validation: {said}.")
        self.base_held.clear()
        self.base_red = ""
        return True

    def base_failure(self, fresh: bool = False, story: int = 0) -> str:
        """The failing line of the validation's output when it fails on a worktree of origin's default branch, else "". A tree with a recorded pass is not validated again unless `fresh`, since an old pass says nothing about the machine now, and a timeout is rerun once and then read as unknown. The log says when the validation starts and how it ended, or that a recorded pass or an earlier failure of the same commit answered, unless it ran under a load above the core count and the load is now below it, which validates again. It names `story` when its failed validation is what asked. A failed check saves its whole output to a file the closing line names.
        shortcut: a base that cannot be fetched or checked out counts as passing, upgrade when a drain needs to stop on an unreadable base."""
        if gitfiles.run(self.repo, "fetch", "-q", "origin", self.branch()).returncode:
            return ""
        commit = gitfiles.out(self.repo, "rev-parse", f"origin/{self.branch()}").strip()
        if commit in self.base_failed:
            line, loaded = self.base_failed[commit]
            if not (loaded and os.getloadavg()[0] <= (os.cpu_count() or 1)):
                print(f"Base validation: the recorded base failure for origin/{self.branch()} at {commit[:8]} answered.")
                return line
            print(f"Base validation: the recorded base failure for origin/{self.branch()} at {commit[:8]} ran under load, so it is validated again.")
        folder = placement_config().worktrees  # under repoRoot's worktrees folder, where the temp folder's size slowed the check 12-fold
        folder.mkdir(parents=True, exist_ok=True)
        wt = Path(tempfile.mkdtemp(prefix=f"{self.repo.name}-base-", dir=folder))
        with gitfiles.temp_worktree(self.repo, f"origin/{self.branch()}", wt) as made:
            if not made:
                return ""
            land_steps.prepare_worktree(wt, self.repo)
            if agent_loop.validation_command(wt) is None:
                return ""
            if not (fresh and commit in self.base_failed) and self.base_passes(wt, fresh):  # a failure recorded for this commit is never answered by an older pass
                return ""
            why = f"to compare it with #{story}'s failed validation" if story else "before any new builder starts"
            print(f"Validating the base, origin/{self.branch()}, {why}.")
            began = time.monotonic()
            code, tail = validate_twice(wt, fresh=fresh)
            if code == agent_loop.TIMED_OUT:  # a slow machine is not a red staging, so build everything
                print("Base validation timed out, so staging is unknown and stories of every priority build.")
                return ""
            line, detail = "", ""
            if code:
                line, saved = failing_line(tail), saved_state.path(f"logs/base-{self.repo.name}.log")
                self.base_output = getattr(tail, "whole", tail)
                failure_log.write_private(saved, self.base_output)
                detail = f": {line} (whole output: {saved})"
                self.base_failed[commit], self.base_red = (line, os.getloadavg()[0] > (os.cpu_count() or 1)), line
            else:
                validated.record(wt, base=True)
                self.base_held.clear()  # a base that passes holds nothing, so a recovered run reports no base hold
                self.base_red = ""
            print(f"Base validation {'failed' if code else 'passed'} in {int(time.monotonic() - began)}s{detail}")
            return line

    def fence_failure(self) -> str:
        """The full reason the drain must stop, else "": up to three short model calls, once per run, ending at the first that wrote the probe file and ref (#2928).
        A failed call naming a usage limit or an expired sign-in stops at once, and so does a call that exited 0 with nothing written; a call with no verdict is tried again, and three of them print why and pass.
        shortcut: a worktree that cannot be made or a call that cannot start counts as passing, upgrade when a drain is seen to build with no fence."""
        folder = placement_config().worktrees
        folder.mkdir(parents=True, exist_ok=True)
        wt = Path(tempfile.mkdtemp(prefix=f"{self.repo.name}-fence-", dir=folder))
        with gitfiles.temp_worktree(self.repo, f"origin/{self.branch()}", wt) as made:
            if not made:
                return ""
            # the same writes a commit makes, with no hook to refuse the probe: a file, the worktree's index, a blob in the main repo's objects, a ref
            ask = ("Run exactly this one shell command and report its stderr if it fails: "
                   "echo probe > fence-probe && git add fence-probe && git update-ref refs/fence-probe HEAD")
            why = ""
            for _ in range(3):
                try:
                    said = model.run_cli(ask, str(wt), allowed_tools="Bash", max_turns=4, timeout=180, model="haiku")
                except model.ModelError as error:
                    why = f"the call failed: {error}"
                    continue
                wrote = gitfiles.out(wt, "ls-files", "fence-probe") and gitfiles.out(wt, "rev-parse", "--verify", "-q", "refs/fence-probe")
                gitfiles.run(wt, "update-ref", "-d", "refs/fence-probe")
                if wrote:
                    return ""
                reply = (said["text"] or said["stderr"] or "the probe wrote nothing").strip()[:300]
                if said["code"] and agent_loop.usage_limit(said):
                    return f"the usage limit is reached: {reply}"
                if said["code"] and re.search(r"failed to authenticate", f"{said['text']} {said['stderr']}", re.I):
                    return f"the sign-in has expired: {reply}"
                if not said["code"] and said.get("stop") != "max_turns":
                    return f"a builder cannot write and commit in its fence: {reply}"
                why = reply
            print(f"The fence probe gave no verdict in three tries, so the run goes on: {why}")
            return ""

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
            out = self.base_output  # from its first failure, past any warning above it
            starts = [out.find(word) for word in ("FAIL", "ERROR", "Traceback")]
            out = out[min((i for i in starts if i >= 0), default=0):]
            named = next((t for w in re.findall(r"[\w./-]+", f"{line}\n{out}")
                          for p in [w.rstrip(".").split("/")]  # a copy's absolute path ends in one
                          for t in (["/".join(p[i:]) for i in range(1, len(p))] if not p[0]
                                    else ["/".join(p)]) if (self.repo / t).is_file()), "")
            number, why = intake.file_base_story(self.repo, line, self.base_output, self.api,
                                                 lambda args: self.write(["api", *args]), named)
            if not number:
                print(f"No fix story was filed for the failing base: {why}.", flush=True)
                return None
            print(f"Filed #{number} to fix the failing base.", flush=True)
            if not named:
                print(f"The failing output names no repo file, so a reader names #{number}'s "
                      "Files area.", flush=True)
            self.send_cards()  # the next pick reads its card
            covering = [number]
        self.fixes.update(dict.fromkeys(covering, line))
        return number

    def list_open(self) -> list[dict] | None:
        """The open stories, each with its board Status, Size and Priority attached, or None when either read fails."""
        self.unread = ""
        issues = fetch_open(self.slug)
        if issues is None:
            return None
        cards = self.board_cards()
        if cards is None:
            return None
        self.restore_cards([i for i in issues if i["number"] not in cards])
        for issue in issues:
            card = cards.get(issue["number"], {})
            issue["on_board"] = issue["number"] in cards
            issue["status"], issue["size"], issue["priority"] = (card.get(k) or "" for k in ("status", "size", "priority"))
            fill = {k: v for k, v in (("status", "Ready"), ("size", intake.size_of(issue)))
                    if not issue[k]}  # a card field lost at filing is set from the story's text
            if fill and intake.SIZE_LINE.search(issue.get("body") or ""):
                issue.update(fill)
                self.set_card(issue["number"], fill)
                print(f"#{issue['number']}: its card had no {' or '.join(fill)}, "
                      "so it is set from its text.")
            if (stated := BODY_PRIORITY.search(issue.get("body") or "")) and stated.group(1).upper() != issue["priority"]:
                issue["priority"] = stated.group(1).upper()
                self.set_card(issue["number"], {"priority": issue["priority"]})
                print(f"#{issue['number']}: its card had no priority, so it is set from its text.")
        return issues

    def restore_cards(self, issues: list[dict]) -> None:
        """Unarchive the card of each open story among `issues` whose only card is archived (a reopened story's card was archived when it closed),
        so its fields can be set. A read or write that fails leaves the card archived, and the next pass tries again."""
        if not issues:
            return
        cfg = backlog_config(self.repo)
        try:
            found, archived, _, _ = batch_project.discovery(cfg, issues, self.gh)
            for n in sorted(archived):
                batch_project.request(self.gh, "mutation{unarchiveProjectV2Item(input:{projectId:\"%s\",itemId:\"%s\"}){item{id}}}"
                                      % (cfg["projectId"], found[n]))
        except (batch_project.Held, RuntimeError, KeyError, ValueError):
            return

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
            told = saved_state.read(path)
            before = told.get(self.slug, [])
            if gated != before:
                saved_state.write(path, {**told, self.slug: gated})
        return [n for n in gated if n not in before]

    def add_files_area(self, issue: dict) -> bool:
        """Give a Ready story with no Files area one, once, just before it builds: one call to the smallest model names the files it changes, and every named file must be tracked or on a Creates line, else the story stays unchanged.
        On success the body gets a `Files area:` line and a comment names the files; the call's run-log row is `story-N-files`, so it counts as drain overhead and never as a build."""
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
        """The numbers of the open stories that block this one, through its Blocked by line and GitHub's REST dependency link; `still_open` holds this repo's open numbers, so the line costs no call, and a failed link read adds nothing.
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
        return claims.live(self.slug, n, {"comments": rows}, now)

    def limit(self) -> int:
        """The most builders this run may ever hold, which sizes its pool: --parallel N, else the
        highest the machine limit may rise to. capacity() holds the count below it."""
        return self.parallel or agent_loop.ceiling("maxBuilders")

    def earlier_waits(self) -> bool:
        """Whether a live run waits in a repo the heads down run in progress names before this one. Drains no such run names have no order."""
        order = [repo["slug"] for repo in spend_record.active(time.time()).get("repos", [])]
        return self.slug in order and any(run_lock.active(slug).get("waiting") for slug in order[:order.index(self.slug)])

    def capacity(self, held: int) -> int:
        """The most builders this run may hold now that it holds `held`, never above --parallel N, else the machine limit less what other repos' runs are building.
        With none held it allows one unless a run in another repo, or one the heads down run names earlier, waits for one (then 0); otherwise one more only after START_GAP seconds, with load less OliverCode's own CPU at most the core count and memory pressure below warning (unreadable counts as normal)."""
        elsewhere = run_lock.building_elsewhere(self.slug)
        self.calm = agent_loop._tune(self.calm)
        elsewhere += len(run_lock.finisher(self.slug).get("building") or [])  # a handing run
        free = self.parallel or max(0, agent_loop.builders() - elsewhere)
        queued = bool(saved_state.read(run_lock.path(self.slug)).get("waiting"))
        yielded = not held and free >= 1 and (self.earlier_waits() or not queued and run_lock.waiting_elsewhere(self.slug))  # a freed builder goes to the run already waiting, and of waiting runs to the repo the heads down run names first; this one queues
        run_lock.wait(self.slug, os.getpid(), not held and (free < 1 or yielded or queued))  # the mark stays until a builder starts
        if not held:
            self.note_slot_hold(free < 1 or yielded)
            return 0 if yielded else min(free, 1)
        if run_lock.waiting_elsewhere(self.slug):  # a free builder goes to the run that holds none
            return min(free, held)
        from lib.health_machine import LOW, memory_pressure
        rest = agent_loop.outside_load(agent_loop.processes())
        busy = rest > (os.cpu_count() or 1)
        room = (time.monotonic() - self.last_start >= START_GAP and not busy and (memory_pressure()[0] or 0) < LOW)
        self.note_load_hold(busy, rest)
        return min(free, held + 1 if room else held)

    def note_slot_hold(self, held: bool) -> None:
        """Add the time every builder slot goes to other repos' runs to slot_total, and keep whose runs they are."""
        now = time.monotonic()
        if held and self.slot_since is None:
            self.slot_since = now
            self.slot_who = ", ".join(sorted({str(rec.get("who")) for f in run_lock.path(self.slug).parent.glob("*.json")
                                              if f.name != run_lock.path(self.slug).name and (rec := saved_state.read(f)).get("building")}))
        elif not held and self.slot_since is not None:
            self.slot_total, self.slot_since = self.slot_total + now - self.slot_since, None

    @property
    def hold_told(self) -> str:
        """What the run report says held this run for more than HOLD_REPORT seconds: the load, a failing base, the builder slots and the validation turns."""
        slot = self.slot_total + (time.monotonic() - self.slot_since if self.slot_since is not None else 0)
        turns = [row["waited"] for row in agent_loop.run_log_rows() if row.get("check") == "validation" and row.get("slug") == self.slug  # one story's own wait, never added to another's
                 and row.get("at", "") >= self.began and row.get("waited", 0) >= HOLD_REPORT]
        base = (f"Stories {', '.join(f'#{n}' for n in self.base_held)} are held because the base branch fails validation: {list(self.base_held.values())[-1]}. "
                f"{'Story ' + ', '.join(f'#{n}' for n in self.fixes) + ' fixes it' if self.fixes else 'A fix to the base clears it'}, and the held stories build once the base passes.") if self.base_held else ""
        return " ".join(filter(None, (self.load_told, base,
                                      f"Every builder slot was held by {self.slot_who or 'other runs'} for {int(slot // 60)} minutes." if slot >= HOLD_REPORT else "",
                                      f"{len(turns)} built {'story' if len(turns) == 1 else 'stories'} waited over {HOLD_REPORT // 60} minutes for a validation turn, the longest {int(max(turns) // 60)} minutes, behind other validations." if turns else "")))

    def note_load_hold(self, busy: bool, rest: float) -> None:
        """Say once, with its cause, that a start waits for the load, and keep the cause when the hold passes HOLD_REPORT seconds for the run report."""
        if not busy:
            self.hold_since = None
        elif self.hold_since is None:
            self.hold_since, self.hold_cause = time.monotonic(), agent_loop.busiest()
            print(f"Holding new builders: the load less OliverCode's own processes is {rest:.1f}, above the core count. Busiest: {self.hold_cause}.", flush=True)
        elif not self.load_told and time.monotonic() - self.hold_since >= HOLD_REPORT:
            self.load_told = f"A start was held for load for {HOLD_REPORT // 60} minutes. Busiest: {self.hold_cause}."

    def free_space(self) -> int | None:
        """The free bytes on the disk that holds the repo's worktrees, or None when it cannot be read."""
        return storage.free_bytes()

    def clear_leftovers(self) -> list:
        """Remove what runs leave on the disk, and return storage's problem lines."""
        return maintain_state.clear_leftovers()

    def beat(self, building: list[int]) -> None:
        """Tell the repo's run lock which stories build now, sweep every DROUGHT seconds for an
        unclaimed open story whose commit already landed, and say what holds a drought."""
        run_lock.beat(self.slug, os.getpid(), time.time(), building)
        if time.monotonic() - self.closed_dry >= DROUGHT:
            self.closed_dry = time.monotonic()
            for issue in self.list_open() or []:
                if ((n := issue["number"]) in building or n in self.swept or issue.get("state_reason") == "reopened" or owner_gated(issue)
                        or self.claimed(issue) or not self.landed(n)):
                    continue
                self.swept.add(n)
                if not (result := self.rerun(n))[0]:
                    self.comment(n, f"The commit's tests still fail: {failing_line(result[1])}")
                    continue
                if refusal := move(Story(self, n, "open"), "closed", "the drain", held=(self.repo, result[1] or "no test changed", "closed")):
                    self.comment(n, f"The sweep could not close it: {refusal}")
        if (not self.ready or time.monotonic() - self.dry < DROUGHT
                or "landed" in set().union(*(held := self.holds(DROUGHT)).values())):
            return
        self.dry = time.monotonic()
        top = next((f"{p} {c:.0f}%" for p, c, own in agent_loop.processes() if not own), "unknown")
        idle = (f"a load hold, busiest outside process {top}" if self.hold_since
                else f"the drain waits on a builder held by {self.slot_who or 'other runs'}" if self.slot_since
                else f"staging fails validation: {self.base_red}" if self.base_red
                else "no hold found")
        told = "; ".join(f"#{n} {', '.join(sorted(held.get(n, {''}) - {''})) or idle}"
                         for n in sorted({*self.ready, *building, *held}))
        print(f"No story has landed for 30 minutes while Ready stories wait: {told}.", flush=True)

    def rerun(self, n: int) -> tuple[bool, str]:
        """(passed, output) of rerunning, on a fresh worktree of origin's default branch, the
        test files story n's landed commit changed: only those named test_*.py through smoke_runner, else the repo's full validation. (True, "") when it changed none."""
        if not (tests := [p for p in gitfiles.out(self.repo, "diff-tree", "--no-commit-id",
                "--name-only", "-r", self.landing_sha(n)).split() if limits.TEST_FILE.search(p)]):
            return True, ""
        (folder := placement_config().worktrees).mkdir(parents=True, exist_ok=True)
        wt = Path(tempfile.mkdtemp(prefix=f"{self.repo.name}-closed-", dir=folder))
        with gitfiles.temp_worktree(self.repo, f"origin/{self.branch()}", wt) as made:
            if not made:
                return False, "the worktree for origin's default branch could not be made"
            land_steps.prepare_worktree(wt, self.repo)
            code, tail = validate_twice(wt, tests=tests if all(re.search(r"(^|/)test_[^/]*\.py$", p) for p in tests) else ())
            return code == 0, tail

    def holds(self, seconds: int) -> dict[int, set]:
        """{story: what held or landed it} in this repo's run-log rows of the last `seconds`."""
        held, since = {}, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds))
        for row in agent_loop.run_log_rows():
            story = re.fullmatch(r"story-(\d+)(-review)?", str(row.get("story")))
            if story and row.get("at", "") >= since and row.get("slug") == self.slug:
                kind = ("landed" if row.get("stage") in ("landed", "closed")
                        else f"refused for {r[1]}" if (r := REFUSAL.search(row.get("reason", "")))
                        else "a validation wait" if row.get("waited")
                        else "a review round" if story[2] else "")
                held.setdefault(int(story[1]), set()).add(kind)
        return held

    def fetch(self, n: int) -> None:
        """Fetch origin's default branch once for story n."""
        if n not in self.fetched:
            self.fetched.add(n)
            gitfiles.run(self.repo, "fetch", "-q", "origin", self.branch())

    def story_path(self, n: int) -> Path:
        """story/N's worktree path: where git holds the branch, whatever the folder's name, else a new one in the current worktrees folder."""
        listing = gitfiles.run(self.repo, "worktree", "list", "--porcelain").stdout
        for block in listing.split("\n\n"):
            lines = block.splitlines()
            if f"branch refs/heads/story/{n}" in lines and lines[0].startswith("worktree "):
                return Path(lines[0].removeprefix("worktree "))
        return placement_config().worktrees / f"{self.repo.name}-{n}"

    def worktree(self, n: int) -> Path:
        """Create story/N's worktree from origin's default branch, or reuse the one a restart finds."""
        path = self.story_path(n)
        self.fetch(n)  # a base older than origin repeats landed work
        problems, self.resumed[n] = land_steps.resume_worktree(self.repo, path, str(n), f"origin/{self.branch()}")
        if problems:
            raise RuntimeError("; ".join(problems))
        if self.resumed[n] and (finding := self.held_finding(n)):
            self.resumed[n] += HELD_NOTE.format(finding=finding)
        return path

    def own_comments(self, n: int) -> tuple[list[dict], str]:
        """(comments, error): story n's comments by the repo's own people, oldest first, from every page."""
        return claims.own_comments(self.gh, self.slug, n)

    def held_finding(self, n: int) -> str:
        """The finding in story n's latest held comment, or '' when it has none. Only the repo's own people are read, since the text goes into a builder's brief.
        shortcut: a failed read counts as no finding, upgrade when a resumed build is seen to miss one."""
        finding = ""
        for body in (row.get("body") or "" for row in self.own_comments(n)[0]):
            if body.startswith(HELD):
                finding = body.partition(FINDING)[2]
        return finding

    def read_waves(self, worktree: Path, keep=lambda text: None) -> tuple[list[str], list[str]]:
        """(reply texts, unread files) of an audit story's reader waves, which a builder cannot start: the pending files split with audit_ledger.py --batches, one `sonnet` reader per batch, as many at once as load_guard.py allows.
        `keep(text)` saves a reply's findings before its files are marked read; a reply with no `Found:` line, or a `keep` that raises, leaves them pending.
        shortcut: a refused load stops the waves instead of waiting five minutes, a later drain reads the rest."""
        def tool(script: str, *args: str) -> subprocess.CompletedProcess:  # run in the story's worktree, so the ledger is written there and the checkout the drain started from stays clean
            return subprocess.run([sys.executable, str(AUDIT_SCRIPTS / script), *args], capture_output=True, text=True, cwd=worktree)
        batches, cur = [], []
        listed = tool("audit_ledger.py", str(worktree), "--batches", "3000")
        if listed.returncode:
            raise RuntimeError(f"audit_ledger.py --batches failed: {(listed.stdout + listed.stderr).strip()[-500:]}")
        for line in listed.stdout.splitlines():
            if line.startswith("# batch"):
                cur = []
                batches.append(cur)
            elif line and not line.startswith("batches:"):
                cur.append(line)
        guide = AUDIT_SCRIPTS.parent / "references"

        def read(files: list[str]) -> tuple[str, list[str]]:
            prompt = (f"You are auditing one slice of this repo, line by line. Make no edits. Your files: {', '.join(files)}. Read every line of every file in full. "
                      f"Apply the lenses in {guide / 'lenses.md'} and verify each finding against the code before you report it.\n\n{standard.text('audit')}\n\n"
                      "End your reply with one `Found:` line per finding, or `Found: none`, then one line, `Unread: none`, or `Unread:` and the files you did not finish, comma separated.")
            try:
                reply = model.run_cli(prompt, str(worktree), allowed_tools=agent_loop.READER_TOOLS, max_turns=60, timeout=900, model="sonnet")
            except (model.ModelError, OSError, subprocess.SubprocessError):
                return "", files
            text = (reply.get("text") or "").strip()
            found = UNREAD.findall(text)
            if reply.get("code", 0) or not text or not found or not FOUND_LINE.search(text):
                return text, files
            named = [f.strip() for f in found[-1].split(",") if f.strip() and f.strip().lower() != "none"]
            if any(f not in files for f in named):  # a file named in another form cannot be matched, so the whole batch stays unread
                return text, files
            left = [f for f in files if f in named]
            try:
                keep(text)
            except Exception:  # noqa: BLE001 -- the keep has logged why, and a later run reads these files again
                return text, files
            return text, left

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
        if unread and CALL_CAP in unread:  # the per-minute call cap frees within a minute
            time.sleep(CAP_WAIT)
            comments, unread = self.own_comments(n)
        if unread:
            reason = f"no builder started, since the story's comments could not be read: {unread}"
            print(f"#{n}: {reason}", flush=True)
            return {"done": False, "fatal": True, "reason": reason}
        extras = "".join(part + "\n" for part in (brief.file_excerpts(issue.get("body") or "", worktree), claims.comment_section(comments)) if part)
        from lib import settle_stopped  # it imports this module
        self.marks[n] = settle_stopped.text_mark(issue)
        rows = settle_stopped.unedited(settle_stopped.stopped_stories({"slug": self.slug, "name": self.repo.name}, 0).get(n, []), self.marks[n])
        task = brief.headless_brief(n, issue, extras, stops=rows if settle_stopped.stalls(rows) else (), note="\n".join(filter(None, (note, self.resumed.get(n, "")))), repo=worktree)  # a restart keeps the resume note and its finding
        builder, _reader, why = intake.models(issue, f"story-{n}")
        files = intake.files_area(issue.get("body") or "")
        rewrite = intake.is_rewrite(issue.get("body"))  # the body only, so a comment in the brief starts no rewrite
        review = agent_loop.review_mode(size, issue.get("labels") or (), files, intake.priority_of(issue), rewrite)
        self.built_at[n] = failure_log.stamp()
        agent_loop.log_stage(f"story-{n}", self.repo.name, "building")

        base, conflicts = f"origin/{self.branch()}", []  # the files the latest check found in conflict

        def check(cwd):
            conflicts[:] = self.onto_base(cwd, n)
            if conflicts:  # this work cannot land, so no validation or reader is spent on it
                return False, "\n".join([f"Not validated: the branch conflicts with {base} in these files:", *conflicts, land_steps.MERGE_NOTE.format(base=base, n=n)])
            short = [] if land_steps.changed_other_code(cwd, base) else land_steps.validate_tests(cwd, base)  # page code needs the whole validation
            code, tail = validate_twice(cwd, n, short)  # the landing runs the full suite once
            if code:
                self.blame(tail, n)
            return code == 0, tail

        def gate(cwd):  # the landing's checks, in its order, against the merge base, since the rebase may not have run. Returns "word\n\nrefusal" or ""
            if not (since := gitfiles.out(cwd, "merge-base", f"origin/{self.branch()}", "HEAD").strip()):
                return ""  # the landing still checks
            body = land_steps.story_body(worktree, str(n))  # read as the landing reads it, so a line added during the build counts
            body = issue.get("body") or "" if body is None else body
            area = intake.files_area(body)
            def grew():  # no commit adds and removes nothing, which the landing reads as no shrink
                text = gitfiles.out(worktree, "rev-list", f"{since}..HEAD").strip() and land_steps.grew(worktree, self.branch(), issue["title"], body)
                counts = re.search(r"add (\d+) .* remove (\d+)", text or "")
                return text and f"{text} The build is {int(counts[1]) - int(counts[2])} lines over: remove that many more than you add."

            for word, refusal in (
                    ("grew", grew),
                    ("weakened-test", lambda: land_gate.weakening(worktree, since, n) or land_steps.rewrote_expected(worktree, since, area)),
                    ("unplanned-file", lambda: area and land_steps.unplanned(worktree, since, body))):
                if text := refusal():
                    return f"{word}\n\n{text}"
            return ""

        out = agent_loop.run_loop(task, worktree, f"story-{n}", model_name=builder, why=why, check=check, review_mode=review, repo=self.repo.name, gate=gate, rewrite=rewrite,
                                  post=lambda text: self.comment(n, text), stop=self.halts.get(n),
                                  warn=lambda: announce(f"Running long: {story_words(n)} has timed out twice. It stops at the next timeout."))
        self.rounds[n] = out.get("rounds", 0)
        if conflicts and (out.get("stuck") or out.get("capped")):  # a later build would meet the same conflict, so it waits in Backlog
            self.saved.add(n)
            out["reason"] = f"{CONFLICTED} {base} in: {', '.join(conflicts)}. {out['reason']}"
        return out

    def _review(self, issue: dict, worktree: Path, report: str, **kw) -> dict:
        n = issue["number"]
        task = f"Story #{n}: {issue['title']}\n\n{issue.get('body') or ''}"
        return agent_loop.review(task, worktree, f"story-{n}", report, model_name=intake.models(issue, f"story-{n}")[1], **kw)

    def read_report(self, issue: dict, worktree: Path, report: str) -> dict:
        """A fresh reader's verdict, as agent_loop.review gives it, on whether the report of a builder that made no commit proves every scenario."""
        return self._review(issue, worktree, report, brief=REPORT_BRIEF)

    def unmet(self, issue: dict, worktree: Path, lines=()) -> str:
        """"" when a fresh reader passes the commit, else its findings. `lines` are the builder's "Not done:" lines, which the reader sees and which
        void an earlier pass of the same diff. A reader that gives no verdict raises ReaderFailed. The landing validates in full before it pushes."""
        verdict = self._review(issue, worktree, "", undone="\n".join(f"Not done: {u}" for u in lines))
        if verdict["verdict"] == "none":
            raise ReaderFailed(str(verdict.get("text") or "The reader gave no verdict."), verdict)
        return "" if verdict["verdict"] == "pass" else str(verdict.get("text") or verdict["verdict"])

    def checked(self, issue: dict, worktree: Path) -> bool:
        try:
            return not self.unmet(issue, worktree)
        except ReaderFailed:
            return False

    def onto_base(self, worktree: Path, n: int) -> list[str]:
        """Rebase story/N's commits onto the freshly fetched landing branch, so the pass its validation records is for the tree its landing checks.
        A failed fetch, uncommitted changes, a detached HEAD or a failed rebase leaves the branch and files as they were, and it returns the conflicting files, else none."""
        base = f"origin/{self.branch()}"
        # fetched from the main checkout, unsealed, since the worktree is sealed and a fetch needs the owner's own sign-in (#3686)
        if gitfiles.run(self.repo, "fetch", "-q", "origin", self.branch()).returncode:
            return []
        status = gitfiles.run(worktree, "status", "--porcelain")
        if status.returncode or status.stdout.strip() or gitfiles.run(worktree, "symbolic-ref", "-q", "HEAD").returncode:
            return []
        if not gitfiles.run(worktree, "merge-base", "--is-ancestor", base, "HEAD").returncode:
            return []
        head = gitfiles.out(worktree, "rev-parse", "HEAD").strip()
        # a plain rebase drops what a merge commit resolved or changed, so a branch holding one is squashed first, as the landing does
        if gitfiles.out(worktree, "rev-list", "--merges", f"{base}..HEAD").strip() and not land_steps.squash(worktree, str(n), sys.stdout):
            return []
        if not gitfiles.rebase(worktree, base).returncode:
            return []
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
            if n:
                self.base_held[n] = line
            raise BaseFails(line)

    def policy_stop(self, n: int, worktree: Path) -> dict | None:
        """The policy ask that stopped story/N's builder in this run, or None."""
        return policy_stop_in(worktree.name, self.built_at.get(n, ""))

    def queue_owner(self, n: int, stop: dict) -> None:
        """One open owner-queue line for a story a policy ask stopped, or for the cause `stop['why']` names. A story already waiting on the owner gets no second line."""
        gate = stop.get("gate", "")
        why = stop.get("why") or f"{stop['rule']} stopped its builder{f' at the {gate} gate' if gate else ''}, so drain did not restart it. The story comment names the next action."
        move(Story(self, n, "stopped"), "owner-waits", "the drain", line={"kind": "policy-stop", "n": n, "step": f"Story #{n} waits on you: {why}", "decision": "permission"})

    def commits(self, worktree: Path, saved: bool = False) -> int:
        """How many commits worktree holds that origin's default branch lacks. It is 0 while the newest is saved partial work, since no builder added a commit
        to it, unless `saved` counts that work too."""
        subjects = gitfiles.out(worktree, "log", "--format=%s", f"origin/{self.branch()}..HEAD").splitlines()
        return 0 if not saved and subjects and subjects[0].startswith(land_steps.PARTIAL) else len(subjects)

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
        It answers only for a story with no commit of its own whose close was refused for want of one, so a mate left by a batched build is not built again."""
        n, area = issue["number"], intake.files_area(issue.get("body") or "")
        if not area:
            return None
        branch = self.branch()
        ran = gitfiles.run(self.repo, "log", f"origin/{branch}", "-n", "400", "--name-only", "--format=COMMIT%x09%H%x09%s")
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
        if pending := next((line for line in out.stdout.splitlines() if line.startswith(land_steps.PENDING)), ""):  # land queued the owner line
            print(pending, flush=True)
            announce(f"Landed: {story_words(n)}. A step after landing is still pending.")
        if out.returncode == 0:
            self.claim_start.pop(n, None)  # land keeps a lone older commit's committer date, so a resumed branch's commit would fail the since-claim filter
        elif refused := re.search(r"RESULT (\S+)", out.stdout):  # a refused landing shows as stopped at once, not as still landing
            word = refused.group(1)
            if word == "pushed":  # the push landed and only its deploy check failed: no refusal, no rebuild, and the story stays open
                self.claim_start.pop(n, None)
                return False, next((line for line in out.stdout.splitlines() if line.startswith("Deploy check failed")), "Deploy check failed")[:300]
            parked = ("weakened-test", "rebase-conflict", "unplanned-file", "grew")
            text = ""
            if log := re.search(r"\(log: (.+?)\)", out.stdout):
                try:  # land prints only the result, so the validation's tail and the gate's refusal are read from its log
                    text = Path(log.group(1)).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    pass
            if word == "validate-failed" and text:
                self.blame(agent_loop.gate_tail(text), n)  # raises before the stopped row, so a blameless failure logs no refusal
                self.stopped(n, Stop("refused-landing", "builder", f"Landing refused: {word}"))
                return False, f"RESULT {word}: {failing_line(agent_loop.gate_tail(text))[:300]}"
            self.stopped(n, Stop("refused-landing", "reader" if word in parked else "builder", f"Landing refused: {word}"))
            if word in parked:  # a rebuild meets these again, so after one fix round: Backlog
                self.saved.add(n)
                gate = [line for line in text.splitlines() if line.startswith("Refused:")]
                quote = "\n".join(gate) or agent_loop.gate_tail(text) or out.stdout.strip()
                return False, f"{REFUSED} {word}\n\n{quote}"
        return out.returncode == 0, (out.stdout + out.stderr).strip()[-300:]

    def stack(self, items: list[tuple[Path, int]]) -> bool:
        """Validate several committed stories once as a stack, so each one's land reuses the pass."""
        return land_steps.stack([(wt, str(n)) for wt, n in items])

    def comment(self, n: int, body: str) -> bool:
        """Comment on story n over REST. While REST is held, the comment joins the GitHub write queue and the next replay sends it.
        Returns True when it was posted or queued."""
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
                kind = "test" if limits.TEST_FILE.search(path) else "other"
                counts[f"{kind}_added"] += int(added)
                counts[f"{kind}_removed"] += int(removed)
        return counts

    def close_by_script(self, worktree: Path, n: int, why: str, stage: str = "landed") -> tuple[bool, str]:
        """Log the builder entry for the commit that names the story on origin's default branch, then close the story through complete_story.py with the landing's output as its Run output; `stage` is "landed" for a build, "closed" for a story already in QA.
        With "met" there is no commit and no builder entry: `why` is the report a fresh reader passed, and it returns (closed, the refusal when the close was not made)."""
        met = stage == "met"
        sha = "" if met else self.landing_sha(n)
        if not met and not sha:
            return False, f"no commit for (#{n}) is on origin/{self.branch()}"
        config = self.repo / (LOCAL_BACKLOG_CONFIG if (self.repo / LOCAL_BACKLOG_CONFIG).is_file() else BACKLOG_CONFIG)
        scripts = OC_ROOT / "skills" / "backlog" / "scripts"
        if met:
            evidence = f"No commit: {MET}, and a fresh reader passed this report of {self.agent}'s builder.\n\n{why}"
        else:
            files = gitfiles.out(self.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", sha).split()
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
        return local_config.is_maintainer() and agent_loop.is_engine_repo(self.repo)

    def stopped(self, n: int, stop: Stop) -> None:
        """Append a story's stopped row, and file one P0 for a landing refusal that stops two."""
        reason = stop.text
        head = gitfiles.out(self.repo, "rev-parse", "--verify", "-q", f"story/{n}").strip()  # what a later stop is compared with for new progress
        files = gitfiles.out(self.repo, "diff", "--name-only", f"origin/{self.branch()}...story/{n}").split() if head else []
        agent_loop.log_stage(f"story-{n}", self.repo.name, "stopped", reason=reason, code=stop.reason, next=stop.next,
                             head=head, files=files[:50], rounds=self.rounds.get(n, 0), text=self.marks.get(n, ""))
        found = "".join(REFUSAL.findall(reason))  # empty, so nothing below matches, with no refusal
        word = "" if found == "validate-failed" else found  # the story's own result, so it files no P0
        others = [s for s, k in self.holds(REPEAT).items() if s != n and f"refused for {word}" in k]
        named = re.compile(rf"RESULT {re.escape(word)}\b")  # the form this story's body and title carry, so an open story that only uses the word does not count
        if not word or not others or (issues := fetch_open(self.slug)) is None or any(
                named.search(f"{i.get('title')} {i.get('body')}")
                for i in issues if claims.own_people(i)):
            return
        told = f"RESULT {word} refused #{others[-1]} and #{n} at landing within 2 hours"
        epic = backlog_config(self.repo).get("errorEpic")
        refused = {i["number"]: i for i in issues if i.get("number") in (others[-1], n)}
        area = list(dict.fromkeys(f for s in refused.values() for f in intake.files_area(s.get("body") or ""))) or ["scripts/lib/cmd_land.py", "tests/test_land.py"]  # neither story named one, so the landing code itself is named
        body = "\n".join([
            told, "",
            f"**As the owner**, I want the landing refusal RESULT {word} fixed, so that the stories it holds can land.", "",
            "```gherkin", f"Feature: Landing without RESULT {word}", "  Scenario: A story that was refused lands",
            f"    Given stories #{others[-1]} and #{n} were refused at landing with RESULT {word}",
            "    When a story with the same change is landed", f"    Then the landing does not refuse it with RESULT {word}", "```", "",
            "Priority: P0. Size: S. Work type: Story.", f"Files area: {', '.join(area)}", *([f"Epic: #{epic}"] if epic else [])])
        if number := board_api.file_story(
                self.slug, self.repo, f"Fix the repeated landing refusal: RESULT {word}", body,
                lambda args: self.write(["api", *args]), fields={"priority": "P0", "size": "S"}):
            self.send_cards()  # the next pick reads its card
            for story in (others[-1], n):
                self.comment(story, f"{told}: filed #{number} to fix it.")

    def file_remainder(self, n: int, lines: str) -> int | None:
        """File one P0 owner-action story with the exact LINES a builder could not apply to story n, which landed without them. Returns its number, or None when it is not filed.
        shortcut: a rebuilt story files it again, since no check reads the open stories; add one when a duplicate is seen."""
        epic = backlog_config(self.repo).get("errorEpic")
        body = "\n".join([
            f"Story #{n} landed without this part, which only the owner can apply:", "", lines, "",
            f"**As the owner**, I want the blocked part of #{n} applied, so that its change is whole.", "",
            "```gherkin", f"Feature: Finishing #{n}", "  Scenario: The blocked part is applied",
            f"    Given #{n} landed without the part above", "    When the owner applies it", f"    Then the change of #{n} is whole", "```", "",
            "Priority: P0. Size: S. Work type: Story.", *([f"Epic: #{epic}"] if epic else [])])
        if number := board_api.file_story(self.slug, self.repo, f"Apply the blocked part of story #{n}", body, lambda args: self.write(["api", *args]), fields={"priority": "P0", "size": "S"}):
            self.send_cards()
            self.comment(n, f"Landed without a blocked part: filed #{number} for the owner to apply.")
        return number

    def set_card(self, n: int, fields: dict) -> None:
        """Queue a board write of `fields` on story n's card."""
        cfg = backlog_config(self.repo)
        batch_project.with_queue(lambda q: (None, q + [{"cfg": cfg, "issues": [{"number": n, "fields": fields}]}]))

    def send_cards(self) -> None:
        """Send the queued board writes now, so a board read just after shows them. A GitHub hold leaves them queued."""
        batch_project.replay(out=sys.stdout, err=sys.stderr)

    def keep_open(self, n: int, reason: str, next: str, text: str, owner: dict | None = None, note: str = "") -> bool:
        """After a builder that did not land: reopen the story when something closed it and no commit naming it is on the default branch (a landed story stays closed and nothing more is done), then stop it through move for REASON with NEXT acting, which puts its card on Backlog and never on Ready. An owner-gated story acts next as the owner. Returns False, the story's closed value."""
        done = self.gh(["api", f"repos/{self.slug}/issues/{n}"])
        try:
            story = json.loads(done.stdout) if done.returncode == 0 else {}
        except ValueError:
            story = {}  # shortcut: an unread story counts as open and ungated, upgrade when a gated card is seen on Ready after a failed read
        if story.get("state") == "closed":
            self.fetch(n)
            if placement.landing_sha(self.repo, f"origin/{self.branch()}", n):  # any commit naming it, even one older than this claim
                return False  # it stays closed and is not rebuilt
            self.write(["api", "-X", "PATCH", f"repos/{self.slug}/issues/{n}", "-f", "state=open"])
        return move(Story(self, n, "building"), "stopped", "the drain", reason, "owner" if owner_gated(story) else next, text, note, owner)

    def save_work(self, worktree: Path, n: int) -> list[str]:
        """Commit what a stopped builder left uncommitted in its worktree to the local branch story/N, and return the files changed; a clean worktree makes no commit and nothing is pushed.
        shortcut: --no-verify, since partial work cannot pass the commit hooks, and the landing runs validation and review before anything reaches main."""
        entries, files = iter(gitfiles.out(worktree, "status", "--porcelain", "-z").split("\0")), []
        for entry in entries:
            if entry:
                files.append(entry[3:])
                if "R" in entry[:2] or "C" in entry[:2]:
                    next(entries, None)  # a rename or copy is followed by its old path, which is not a file changed
        if not files:
            return []
        steps = (["add", "-A"], ["commit", "-q", "--no-verify", "-m", f"{land_steps.PARTIAL} (#{n})"])
        for step in steps:
            if gitfiles.run(worktree, *step).returncode != 0:
                return []
        return files

    def claim_body(self, now: float) -> str:
        """The claim comment for time `now`."""
        return log_action.build_claim(self.agent, datetime.fromtimestamp(now, timezone.utc))

    def refresh_claims(self, now: float | None = None) -> None:
        """While this run is alive, renew each claim it holds: the local claim every call, and the claim comment once a quarter of the
        claim window has passed. A run that dies stops renewing, so its claim expires."""
        now = now or time.time()
        for n, posted in [] if self.finished else list(self.claimed_at.items()):  # a finished run renews nothing, so no claim outlives its drain
            with self.claim_lock:
                if n not in self.claimed_at:  # released since the list was taken
                    continue
                claims.write(self.slug, n, now, self.agent)
            if now - posted < log_action.CLAIM_HOURS * 900 or gh_budget.refusal("rest") or gh_budget.reserve_write(lane="drain"):
                continue
            log_action.post_comment(self.slug, n, self.claim_body(now), self.api)
            self.claimed_at[n] = now

    def release(self, n: int, to: str = "open") -> bool:
        """End the claim on a story that went back to `to`, `open` or `closed`, so no outcome leaves the story held. Returns True when the release comment was posted."""
        return move(Story(self, n, "landing" if to == "closed" else "building"), to, self.agent)

    def claim(self, n: int, size: str = "") -> None:
        """Move the story to claimed before the builder starts."""
        if size:
            agent_loop.STORY_SIZE[f"story-{n}"] = size
        agent_loop.STORY_SLUG[f"story-{n}"] = self.slug
        agent_loop.SPEND[f"story-{n}"] = agent_loop.logged_spend(f"story-{n}", self.slug)  # the backstop covers what earlier drains spent
        agent_loop.log_stage(f"story-{n}", self.repo.name, "claimed", title=titles.get(n, ""))
        move(Story(self, n, "open"), "claimed", self.agent)


def queue(io, kind: str, n: int, step: str, decision: str | None = None, **extra) -> None:
    """One open owner-queue line for story n under the key of `kind`, when `decision` names an owner decision, and a log line when it names none. A step the queue refuses as a secret, such as story numbers that pass
    the card check, points at the story instead, so the question is never lost."""
    key = f"{kind}:{io.slug}#{n}"
    extra = {"story": n, "repo": io.repo.name, **extra}  # the repo groups the Needs me list (scripts/lib/cmd_status.py needs_list)
    try:
        owner_queue.add(io.agent, step, extra=extra, key=key, decision=decision)
    except ValueError:
        owner_queue.add(io.agent, f"Story #{n} waits on you: read it in the story", extra=extra, key=key, decision=decision)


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
