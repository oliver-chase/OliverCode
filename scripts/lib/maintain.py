"""`olivercode maintain`: check this machine's harness and repair what is safe to repair.

Each step returns the problems it found and, with --fix, repairs the ones that cannot lose work: it re-points
a dangling activation link, prunes a worktree whose folder is gone, deletes merged local branches, downloads git files that iCloud evicted
from disk, moves .git out of a synced folder, and clears numbered sync-conflict copies (hygiene.py). It also keeps the OliverCode home to what is live: a lock no process holds, the output of a removed job and a log over its size limit are removed or cut, and the run folders a crashed run left in the temp folder are removed (#1617). A problem that is not safe to change on its own (hooks
that drifted, a repo inside a synced folder, a checkout outside repoRoot, a doc that trails its code, a failing health check) is reported, written to the failure log, and left alone.
With --fix the daily run keeps one run-log row with each health failure and warning (#1732). On a maintainer's install (one whose settings name an engineBranch) it also tests a fresh clone of OliverCode's HEAD with scripts/run-tests.sh, records the commit, exit code and test count for `olivercode health`, and adds them to that row.
`--schedule` installs a daily launchd job that runs `maintain --fix`, and `olivercode install` loads it too.
It warns of an issue or comment by an outside account in the last 7 days, without its text or links, and of a comment limit that ends within 30 days (#1634).
It gives one owner line to each open pull request of a backlog repo and merges or closes none (#1805).
It reports low memory and a process that holds too much as health does, and after fixes made under memory pressure, the pressure and swap before and after (#1637).
It reports health's temp folder warning without counting it as a failure, and with --fix removes this user's test leftovers and run folders with no process number
that no process holds and where nothing changed for 3 days (#1638).
Each problem that needs a decision gets one owner queue line, and a run with --fix closes the line once no problem carries its text (#1723).
With --fix it removes old land logs and left-behind base worktrees and runs the cleanup of each tool cache the user chose, and it reports the size of the
other large folders without counting that as a failure (storage, #1671).
Each adopted repo is fetched, whether the setting below is on or off.
The daily job fast-forwards and commits in adopted repos, files their repair stories, closes epics and runs bug intake only when dailyRepoChanges is true in
olivercode.local.json, which is off by default. Without it the report names what was held back and the setting, and counts that as no failure (#1832).
With it on:
With --fix each adopted repo is fast-forwarded when it is clean on its default branch, and it gets one repair story for its setup gaps under its errorEpic (repo_repair, #1643).
With --fix its managed files, permission policy and ignore rules are repaired in a local commit that cites that story, and no owner queue line asks about those gaps, health failures included (#1644).
With --fix each finished epic closes, in every repo with a backlog config that bug intake covers and every adopted private repo (check_epics, #1713).
On Mondays, with dailyRepoChanges on, each adopted repo with no open test audit story gets one under its errorEpic, asking for the audit's overlapping tests (check_test_audit, #2037).
"""

from __future__ import annotations

import contextlib
import fcntl
import getpass
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from lib.cli import MIN_PYTHON, newer_python
from lib import agent_loop, failure_log, hygiene, intake, launchd, open_issues, placement, repo_gates, repo_repair, repo_state, run_scope
from lib import local_config, policy
from lib.local_config import OC_ROOT, claude_dir
from lib import gitfiles

LABEL = "com.olivercode.maintain"
DOWNLOAD_SECONDS = 60
TEMP_STEP = "temp"  # health's temp folder warning: reported, and neither the exit code nor the failure log counts it (#1638)
STORAGE_STEP = "storage"  # every line of storage's that gives a size, or why no cache was cleared: counted as no failure, like TEMP_STEP (#1671)
HELD_STEP = "held"  # what dailyRepoChanges being off held back: counted as no failure, like TEMP_STEP (#1832)
TURN_ON = "To turn this on, set dailyRepoChanges to true in olivercode.local.json"
IN_USE_STEP = "in use"  # worktrees kept while something uses them: named in the report, never asked about or counted as failures (#1840)
UNCOUNTED = {TEMP_STEP, STORAGE_STEP, HELD_STEP, IN_USE_STEP}
TEST_AUDIT_STEP = "test audit"  # the Monday story per repo that asks for the audit's overlapping tests (#2037)
REPORT_ONLY = {"blocker", "memory", "repair", TEST_AUDIT_STEP, *UNCOUNTED}  # problem steps the report names and no owner queue line asks about; repair is repo_repair's (#1643)
# The steps whose owner lines a run with --fix may close, besides suite and health, which count when they ran (#1723).
STEPS = ("links", "worktrees", "branches", "icloud", "copies", "gitsync", "run folders", "hookspath", "retiredjob", "jobpython", "tidy", "synced",
         "placement", "docs", "hooks", "backups")
MACHINE_STEPS = ("checkout", "outsiders", "pull requests", "queues", "gaps", "state", "temp sweep")  # run only on this machine's own config
PASSING = re.compile(r"(?<=last commit )[^)]*? ago|(?<=has run )\d+ day\(s\)|(?<=last ran )[\d.]+ days ago")  # what a day alone changes in a problem's text
GONE_REASON = "the daily job no longer reports it"
TWICE_REASON = "the hooks step queues the same worktree"


@dataclass
class Problem:
    step: str
    text: str
    fixable: bool = False
    fixed: bool = False
    removed: str = ""  # what the step ended or removed, also when that fixed only part of the problem (#1637)
    unread: bool = False  # the step could not read what it judges, so no owner line of it is closed (#1723)


def _repos(cfg: placement.Config) -> list[Path]:
    if not cfg.root.is_dir():
        return []
    return [p for p in sorted(cfg.root.iterdir())
            if not p.name.startswith("_") and ((p / ".git").is_dir() or (p / hygiene.NOSYNC).is_dir())
            and not repo_state.skipped(p.name, p)]


def _gone(paths: list[Path], what: str) -> str:
    """"N what: names" for the `paths` that no longer exist, or "" when all of them do."""
    gone = [p for p in paths if not os.path.lexists(p)]
    return f"{len(gone)} {what}: {_names(gone)}" if gone else ""


def dataless_files(repo: Path) -> list[Path]:
    """Files in the repo's .git that iCloud evicted: they read as empty until downloaded, and git hangs on them."""
    ran = subprocess.run(["find", str((repo / ".git").resolve()), "-type", "f", "-flags", "+dataless"], capture_output=True, text=True)
    return [Path(line) for line in ran.stdout.splitlines() if line]


def check_links(fix: bool, install=None) -> list[Problem]:
    """A dangling CLAUDE.md, VOICE.md or skill link loads no rules. `install` re-points them."""
    names = ("CLAUDE.md", "VOICE.md", "DESIGN.md")
    broken = [p for p in [*(claude_dir() / n for n in names), *sorted((claude_dir() / "skills").glob("*"))] if p.is_symlink() and not p.exists()]
    if not broken:
        return []
    problem = Problem("links", f"{len(broken)} dangling link(s) in ~/.claude: " + ", ".join(p.name for p in broken[:5]), fixable=True)
    if fix:
        if install is None:
            from lib.cmd_install import command_install
            install = lambda: command_install(OC_ROOT)  # noqa: E731
        with contextlib.redirect_stdout(io.StringIO()):
            install()
        problem.fixed = not any(p.is_symlink() and not p.exists() for p in broken)
        problem.removed = _gone(broken, "dangling link(s)")
    return [problem]


def check_worktrees(cfg: placement.Config, fix: bool) -> list[Problem]:
    """A worktree whose folder is gone leaves metadata that git keeps listing. `git worktree prune` drops only that."""
    found = []
    for repo in _repos(cfg):
        gone = [l[9:] for l in gitfiles.run(repo, "worktree", "list", "--porcelain", timeout=60).stdout.splitlines() if l.startswith("worktree ") and not Path(l[9:]).exists()]
        if not gone:
            continue
        problem = Problem("worktrees", f"{repo.name}: {len(gone)} worktree(s) with no folder: {', '.join(gone[:3])}", fixable=True)
        if fix:
            gitfiles.run(repo, "worktree", "prune", timeout=60)
            after = gitfiles.run(repo, "worktree", "list", "--porcelain", timeout=60).stdout
            left = [l for l in after.splitlines() if l.startswith("worktree ") and not Path(l[9:]).exists()]
            problem.fixed = not left
            if len(gone) > len(left):
                problem.removed = f"{repo.name}: {len(gone) - len(left)} record(s) of worktrees with no folder"
        found.append(problem)
    return found


STALE_BRANCH_HOURS = 24
PROTECTED_BRANCHES = {"main", "master", "develop"}


def _base_ref(repo: Path) -> str | None:
    """The ref branches are merged into: origin's main or master, else the local one."""
    for ref in ("origin/main", "origin/master", "main", "master"):
        if gitfiles.run(repo, "rev-parse", "--verify", "--quiet", ref, timeout=60).returncode == 0:
            return ref
    return None


def _checked_out(repo: Path) -> set[str]:
    """Branches a worktree of the repo has checked out. The worktree's session may be live, so these are never touched."""
    return {l[len("branch refs/heads/"):] for l in gitfiles.run(repo, "worktree", "list", "--porcelain", timeout=60).stdout.splitlines() if l.startswith("branch refs/heads/")}


PARKED_BRANCH_DAYS = 14
STORY_BRANCH = re.compile(r"story/(\d+)")


def _open_story_numbers(repo: Path) -> set[int] | None:
    """Numbers of the repo's open stories, or None when it has no backlog config or GitHub could not be read."""
    try:
        board = local_config.backlog_config(repo)
        return set(intake.open_stories(f"{board['repoOwner']}/{board['repoName']}"))
    except (OSError, ValueError, KeyError, RuntimeError):
        return None


def check_branches(cfg: placement.Config, fix: bool, now: float | None = None) -> list[Problem]:
    """Merged local branches are clutter, and with --fix only those are deleted (`git branch -d` refuses an unmerged one).
    An unmerged branch older than 24 hours that no worktree has checked out has no live session, so it is reported and left."""
    now = time.time() if now is None else now
    found = []
    for repo in _repos(cfg):
        if (base := _base_ref(repo)) is None:
            continue
        busy = _checked_out(repo) | PROTECTED_BRANCHES
        merged = set(gitfiles.run(repo, "branch", "--merged", base, "--format=%(refname:short)", timeout=60).stdout.split())
        mergeable = sorted(merged - busy)
        remote = sorted(b for b in gitfiles.run(repo, "branch", "-r", "--merged", base, "--format=%(refname:short)", timeout=60).stdout.split()
                        if "/HEAD" not in b and b.split("/", 1)[-1] not in PROTECTED_BRANCHES and b != "origin")
        if mergeable or remote:
            text = f"{repo.name}: {len(mergeable)} merged local branch(es)" + (f" ({', '.join(mergeable[:4])})" if mergeable else "")
            text += f" and {len(remote)} merged remote branch(es) on origin, deleted only when deleteMergedRemoteBranches is true in olivercode.local.json" if remote else ""
            problem = Problem("branches", text, fixable=bool(mergeable))
            if fix and mergeable:
                for name in mergeable:
                    gitfiles.run(repo, "branch", "-d", name, timeout=60)
                after = set(gitfiles.run(repo, "branch", "--format=%(refname:short)", timeout=60).stdout.split())
                problem.fixed = not (set(mergeable) & after)
                if deleted := [name for name in mergeable if name not in after]:
                    problem.removed = f"{repo.name}: {len(deleted)} merged local branch(es): {', '.join(deleted[:4])}"
            found.append(problem)
        stale = []
        for line in gitfiles.run(repo, "for-each-ref", "--format=%(refname:short) %(committerdate:unix)", "refs/heads", timeout=60).stdout.splitlines():
            name, _, stamp = line.rpartition(" ")
            if name not in merged and name not in busy and stamp.isdigit() and now - int(stamp) > STALE_BRANCH_HOURS * 3600:
                stale.append(name)
        rule = policy.standing(OC_ROOT, "maintain-branches")
        open_now = _open_story_numbers(repo) if any(STORY_BRANCH.fullmatch(n) for n in stale) else None  # None: not read, so nothing is judged closed
        waiting = sorted(n for n in stale if open_now is not None and (m := STORY_BRANCH.fullmatch(n)) and int(m[1]) in open_now)
        if waiting:  # open work is asked about once per repo and never removed (#2003)
            found.append(Problem("branches", f"{repo.name}: {len(waiting)} branch(es) hold commits not on main for a story still open ({', '.join(waiting[:4])}): land when validation passes"))
            stale = [n for n in stale if n not in waiting]
        if stale and fix and rule and rule["action"] == "discard-after-snapshot" and open_now is not None:
            for name in sorted(stale):  # a recoverable ref first, then the branch (#2008)
                if not STORY_BRANCH.fullmatch(name) or now - int(gitfiles.run(repo, "log", "-1", "--format=%ct", name, timeout=60).stdout.strip() or 0) < PARKED_BRANCH_DAYS * 86400:
                    continue  # only a branch of a closed story, parked 14 days, is the rule's
                tip = gitfiles.run(repo, "rev-parse", name, timeout=60).stdout.strip()
                if gitfiles.run(repo, "update-ref", f"refs/olivercode/snapshots/{name}", tip, timeout=60).returncode == 0 \
                        and gitfiles.run(repo, "branch", "-D", name, timeout=60).returncode == 0:
                    agent_loop.append_run_log({"check": "standing-rule", "at": failure_log.stamp(), "repo": repo.name, "branch": name,
                                               "rule": f"{rule['kind']} {rule['action']} {rule['date']}"})
                    stale.remove(name)
        if stale:
            found.append(Problem("branches", f"{repo.name}: {len(stale)} unmerged branch(es) older than {STALE_BRANCH_HOURS} hours with no worktree: {', '.join(sorted(stale)[:4])}"))
    return found


def check_icloud(cfg: placement.Config, fix: bool) -> list[Problem]:
    """Evicted .git files make git hang. Reading them downloads them."""
    found = []
    for repo in _repos(cfg):
        if not (files := dataless_files(repo)):
            continue
        found.append(problem := Problem("icloud", f"{repo.name}: {len(files)} git file(s) evicted by iCloud", fixable=True))
        if fix:
            hygiene.download(files, DOWNLOAD_SECONDS)
            problem.fixed = not dataless_files(repo)
    return found


def check_hooks_path(cfg: placement.Config, fix: bool) -> list[Problem]:
    """An absolute core.hooksPath in a repo that ships .githooks breaks worktree commits, and resetting it to `.githooks` loses nothing."""
    found = []
    for repo in _repos(cfg):
        if not (configured := repo_gates.hooks_path(repo)) or not Path(configured).expanduser().is_absolute() or not repo_gates.has_gates(repo):
            continue
        found.append(problem := Problem("hookspath", f"{repo.name}: core.hooksPath is the absolute path {configured}", fixable=True))
        if fix:
            gitfiles.run(repo, "config", "core.hooksPath", ".githooks", timeout=60)
            problem.fixed = repo_gates.hooks_path(repo) == ".githooks"
    return found


def check_worktree_hooks(cfg: placement.Config) -> list[Problem]:
    """Each linked worktree whose commit hooks predate origin/main, named once. Left alone: a rebase is the owner's call."""
    from lib.health_checks import stale_hook_text, stale_worktree_hooks
    try:
        stale = stale_worktree_hooks(placement.worktrees(cfg))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return [Problem("hooks", f"the worktree commit hooks could not be read: {error}", unread=True)]
    return [Problem("hooks", stale_hook_text(path, why)) for path, why in stale]


def check_placement(cfg: placement.Config) -> list[Problem]:
    """A checkout outside repoRoot is the owner's to move, so it is reported with the command that moves it."""
    return [Problem("placement", f"{f.kind} out of place: {f.path}. {f.fix}") for f in placement.findings(cfg)]


def check_copies(cfg: placement.Config, fix: bool) -> list[Problem]:
    """Numbered sync-conflict copies: identical ones are deleted, older ones archived, newer ones left for the owner."""
    found = []
    for repo in _repos(cfg):
        if not (copies := hygiene.stray_copies(repo, fetch=hygiene.download if fix else None)):
            continue
        keep = [c for c in copies if c.verdict == "newer"]
        found.append(problem := Problem("copies", f"{repo.name}: {len(copies)} numbered sync copy(ies), {len(keep)} newer than the original", fixable=not keep))
        if fix:
            hygiene.clear_copies(repo, cfg.archive, copies)
            problem.fixed = not keep and not hygiene.stray_copies(repo)
            cleared = [c.verdict for c in copies if c.verdict != "newer" and not c.path.exists()]
            if cleared:
                problem.removed = (f"{repo.name}: {cleared.count('identical')} identical sync copy(ies) deleted and "
                                   f"{cleared.count('older')} older one(s) moved to the archive")
    return found


def check_git_sync(cfg: placement.Config, fix: bool) -> list[Problem]:
    """Under a synced repoRoot, a plain .git folder can be evicted, duplicated or half-synced. Moving it out of the sync is safe."""
    found, marker = [], placement.synced_place(cfg.root)
    for repo in _repos(cfg) if marker else []:
        if hygiene.git_protected(repo):
            continue
        found.append(problem := Problem("gitsync", f"{repo.name}: .git is inside {marker}", fixable=True))
        if fix:
            copies = list(repo.glob(".git [0-9]*"))
            problem.fixed = not (why := hygiene.protect_git(repo, cfg.archive))
            problem.removed = _gone(copies, f"sync copy(ies) of .git in {repo.name}")
            problem.text += f" ({why})" if why else ""
    return found


def check_synced(cfg: placement.Config, fleet: list[Path] | None = None, home: Path | None = None) -> list[Problem]:
    """A repo inside a synced folder loses working files whenever the sync service evicts them, so it is reported with the move."""
    if fleet is None:
        from lib.local_config import private_repos
        fleet = list(private_repos().values())
    found = []
    place = placement.synced_place(cfg.root, home)
    if place:
        found.append(Problem("synced", f"repoRoot {cfg.root} is inside {place}, which can evict its files. "
                                       f"Clone each repo into a folder outside synced places (for example {placement.SAFE_ROOT}), copy over its untracked files and set repoRoot to it"))
    for repo in fleet:
        if place and placement.inside(repo, cfg.root):
            continue
        where = placement.synced_place(repo, home) if repo.exists() else ""
        if where:
            found.append(Problem("synced", f"{repo.name}: {repo} is inside {where}, which can evict its files. "
                                           f"Clone it into a folder outside synced places (for example {placement.SAFE_ROOT}/{repo.name}) and copy over its untracked files"))
    return found


def check_docs(cfg: placement.Config) -> list[Problem]:
    """A document that trails the code it names is advisory: only the owner knows which side is right."""
    return [Problem("docs", f"{repo.name}: {line}") for repo in _repos(cfg) for line in hygiene.stale_docs(repo)]


MONTHLY_DAY = 1  # shortcut: a machine off on this day asks next month, when to upgrade: a last-asked stamp


def check_dead_weight(cfg: placement.Config, fix: bool, now: datetime | None = None) -> list[Problem]:
    """On the monthly day of a --fix run, one owner question per repo that names its blank CSV columns, unread files and replaced v1 twins with a
    recommendation each. Nothing is removed (#2006)."""
    now = now or datetime.now()
    if not fix or now.day != MONTHLY_DAY:
        return []
    found = []
    for repo in _repos(cfg):
        if lines := hygiene.dead_weight(repo, now.timestamp()):
            found.append(Problem("dead weight", f"{repo.name}: keep, archive or delete? " + "; ".join(lines), fixable=False))
    return found


def main_checkout_lag(root: Path, fetch: bool = False, branch: str = "main") -> tuple[int, str]:
    """(commits the checkout trails origin/main by, its state): 'clean' when it is on main with no edits and no local commits, so
    a fast-forward is safe, else 'edited', 'diverged' or 'off main'. Fetches first when asked."""
    if fetch:
        gitfiles.run(root, "fetch", "-q", "origin", timeout=60)
    behind = gitfiles.run(root, "rev-list", "--count", f"HEAD..origin/{branch}", timeout=60)
    if behind.returncode:
        return 0, "unknown"
    if gitfiles.run(root, "rev-parse", "--abbrev-ref", "HEAD", timeout=60).stdout.strip() != branch:
        state = "off main"
    elif gitfiles.run(root, "status", "--porcelain", "--untracked-files=no", timeout=60).stdout.strip():
        state = "edited"
    elif gitfiles.run(root, "rev-list", "--count", f"origin/{branch}..HEAD", timeout=60).stdout.strip() != "0":
        state = "diverged"
    else:
        state = "clean"
    return int(behind.stdout.strip() or 0), state


def fast_forward(root: Path, fetch: bool = False, branch: str = "main") -> tuple[int, str, bool]:
    """Fast-forward the checkout to origin/main when it is clean. Returns (commits behind before, state, whether it moved);
    an edited, diverged or off-main checkout is left alone."""
    behind, state = main_checkout_lag(root, fetch=fetch, branch=branch)
    moved = bool(behind) and state == "clean" and gitfiles.run(root, "merge", "-q", "--ff-only", f"origin/{branch}", timeout=60).returncode == 0
    return behind, state, moved


def check_main_checkout(fix: bool, root: Path | None = None) -> list[Problem]:
    """The OliverCode checkout that runs the hooks fast-forwards to origin/main when it is clean, and reports its lag when it has
    local edits or its own commits, because the hooks and gates it runs are then older than main's."""
    root = root or OC_ROOT
    fetched = gitfiles.run(root, "fetch", "-q", "origin", timeout=60)
    failed = [Problem("checkout", f"{root}: git fetch failed: {fetched.stderr.strip()[:200]}", fixable=True, unread=True)] if fetched.returncode else []
    behind, state = main_checkout_lag(root)
    from lib import main_checkout
    drifted = failed + [Problem("checkout", line) for line in main_checkout.drift(root)]
    if not behind:
        return drifted
    problem = Problem("checkout", f"{root} is {behind} commit(s) behind origin/main and {state}" + ("" if state == "clean" else ", so it was not updated"),
                      fixable=state == "clean")
    if fix:
        problem.fixed = fast_forward(root)[2]
    return [problem, *drifted]


def check_health(daily: dict | None = None) -> list[Problem]:
    """Anything `olivercode health` fails on that the steps above did not repair, and its temp folder warning (#1638). `daily` is given each failure
    and warning health printed (#1607)."""
    from lib.cmd_health import command_health
    from lib.health_checks import TEMP_LINE
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = command_health()
    printed = [l.strip() for l in out.getvalue().splitlines()]
    lines, warnings = ([l[7:] for l in printed if l.startswith(tag)] for tag in ("[FAIL]", "[WARN]"))
    if daily is not None:
        daily.update(health_failures=lines, health_warnings=warnings)
    failed = []
    if code:
        hooks = [l for l in lines if l.split(": ", 2)[1:2] == ["hooks"]]
        failed = [Problem(repo_repair.STEP if repo_repair.handles(l) else "health", l) for l in lines if l not in hooks]
        if hooks:  # every repo whose hooks fail is one owner question, naming each with its fix (#1841)
            failed.append(Problem("health", _hooks_question(hooks)))
    return failed + [Problem(TEMP_STEP, l) for l in warnings if l.startswith(TEMP_LINE)]


def _hooks_question(lines: list[str]) -> str:
    """One line naming each repo whose health check fails on hooks with its fix command, so the owner answers once (#1841)."""
    repos = [f"{l.split(': ', 1)[0]} (`{l.rsplit('. Fix: ', 1)[-1]}`)" for l in lines]
    return f"{len(repos)} repo(s) fail the hooks requirement, each fixed with its command: {'; '.join(repos)}"


STRAY_COMMANDS = {"claude", "ffmpeg", "python", "python3", "Python"}
ONE_TIME_DATE = re.compile(r"-(\d{4}-\d{2}-\d{2})$")


def _stray_processes(ps_text: str, own_pid: int, user: str | None = None) -> list[str]:
    """One line per claude, ffmpeg or python process of this user that has run for a day or more, from `ps -axo pid=,etime=,user=,comm=` text.
    Another account's processes are not this user's to report."""
    user = user or getpass.getuser()
    out = []
    for line in ps_text.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4 or "-" not in parts[1] or parts[0] == str(own_pid) or parts[2] != user:
            continue
        if Path(parts[3]).name in STRAY_COMMANDS:
            out.append(f"process {parts[0]} ({Path(parts[3]).name}) owned by {parts[2]} has run {parts[1].split('-')[0]} day(s)")
    return out


def check_tidy(cfg: placement.Config, fix: bool, ps_text: str | None = None, tasks_dir: Path | None = None, today: str | None = None) -> list[Problem]:
    """The daily tidy: with --fix, remove merged and clean worktrees (the `olivercode clean --apply` step). List, and delete none of, the
    worktrees that stay and why, branches with commits not on the default branch, claude, ffmpeg and python processes older than a day,
    and one-time scheduled tasks whose dated name has passed."""
    found: list[Problem] = []
    removed, kept = [], []
    trees = placement.worktrees(cfg)
    from lib import storage  # noqa: PLC0415 -- storage imports this module
    sizes = {str(wt.path): storage.measure(wt.path) for wt in trees if fix and wt.merged and not wt.dirty}  # read before the removal, for the space freed
    if fix:
        lines = placement.clean(cfg, apply=True, remote=local_config.delete_merged_remote_branches())  # deleting on origin is the owner's call
        removed = [l for l in lines if l.startswith("REMOVE")]
        found += [Problem("tidy", l, fixable=True) for l in lines if l.startswith("FAILED")]
    gone = {l.split(" ", 1)[1] for l in removed}
    busy = []  # kept while in use: the report names them, the owner is never asked (#1840)
    for wt in trees:
        if str(wt.path) in gone:
            continue
        if placement._runs_olivercode(wt.path):  # the running checkout is never named: the daily tidy asks nothing about it
            continue
        if wt.dirty:
            why, owner = "uncommitted changes", True
        elif not wt.merged:
            why, owner = f"commits not on the default branch ({wt.branch or 'detached'})", True
        else:
            why, owner = placement.held_reason(wt), False
        if why:
            age = gitfiles.run(wt.path, "log", "-1", "--format=%cr", timeout=60).stdout.strip() or "no commits"
            (kept if owner else busy).append(f"{wt.path} ({why}; last commit {age})")
    if removed:
        freed = sum(sizes.get(l.split(" ", 1)[1], 0) or 0 for l in removed)
        what = f"{len(removed)} merged or landed and clean worktree(s), {storage.readable(freed)} freed"
        found.append(Problem("tidy", f"removed {what}", fixable=True, fixed=True, removed=what))
    if kept:
        found.append(Problem("tidy", f"{len(kept)} worktree(s) stay for the owner's decision:\n    " + "\n    ".join(kept)))
    if busy:
        found.append(Problem(IN_USE_STEP, f"{len(busy)} worktree(s) stay while in use:\n    " + "\n    ".join(busy)))
    if ps_text is None:
        ps_text = subprocess.run(["ps", "-axo", "pid=,etime=,user=,comm="], capture_output=True, text=True, timeout=20).stdout
    stray = _stray_processes(ps_text, os.getpid())
    if stray:
        found.append(Problem("tidy", f"{len(stray)} long-running process(es), none stopped:\n    " + "\n    ".join(stray)))
    today = today or datetime.now().strftime("%Y-%m-%d")
    tasks_dir = tasks_dir or claude_dir() / "scheduled-tasks"
    spent = [p.parent.name for p in sorted(tasks_dir.glob("*/SKILL.md")) if (m := ONE_TIME_DATE.search(p.parent.name)) and m.group(1) < today] if tasks_dir.is_dir() else []
    if spent:
        found.append(Problem("tidy", f"{len(spent)} one-time scheduled task(s) are past their date, none deleted: {', '.join(spent)}"))
    return found


def check_retired_jobs(fix: bool, agents: Path | None = None) -> list[Problem]:
    """A launchd job whose command no longer exists fails every run, and removing its plist loses nothing."""
    from lib.cmd_install import REMOVED_JOBS
    agents = agents or launchd.agents_dir()
    found = []
    for label in REMOVED_JOBS:
        plist = agents / f"{label}.plist"
        if not plist.exists():
            continue
        problem = Problem("retiredjob", f"{label} is still installed and its command is gone", fixable=True)
        if fix:
            subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"], capture_output=True)
            plist.unlink(missing_ok=True)
            problem.fixed = not plist.exists()
            problem.removed = f"the job {label}" if problem.fixed else ""
        found.append(problem)
    return found


def check_memory(before: tuple | None = None, steps: list[Problem] | None = None) -> list[Problem]:
    """Health's memory warnings. With `before`, the pressure read before the fixes, at warning or worse, also what `steps` ended or removed
    and the pressure and swap before and after them (#1637)."""
    from lib import health_checks
    after = health_checks.memory_pressure() if before else None  # read first, so it is the closest to the steps
    found = [Problem("memory", text) for text in health_checks.memory_report()[0]]
    if before and (before[0] or 0) >= health_checks.LOW:
        gone = "; ".join(f"{p.step}: {p.removed}" for p in steps or [] if p.removed)
        found.append(Problem("memory", f"before this run's steps: {health_checks.pressure_text(*before[:2])}. After them: "
                                       f"{health_checks.pressure_text(*after[:2])}. The steps ended or removed: {gone or 'nothing'}. "
                                       "Other work changes these figures too"))
    return found


def check_job_python(agents: Path | None = None) -> list[Problem]:
    """The installed daily job must run a python3 at the minimum; the plist names the one it runs."""
    plist_file = (agents or launchd.agents_dir()) / f"{LABEL}.plist"
    args = launchd.job_arguments(plist_file)
    if not args:
        return []
    exe = args[0]
    from lib.cli import python_version
    found = python_version(exe)
    if found is not None and found >= MIN_PYTHON:
        return []
    return [Problem("jobpython", f"the daily job runs {exe} ({'.'.join(map(str, found)) if found else 'unknown version'}), below {'.'.join(map(str, MIN_PYTHON))}: run `olivercode maintain --schedule` to reinstall it with {job_python()}")]


def check_queues(fix: bool) -> list[Problem]:
    """Closes each denied-step owner line whose check now passes, once `maintain --fix` runs. It creates no issue."""
    if not fix:
        return []
    from lib import denials
    try:
        denials.close_resolved()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return [Problem("queues", f"the owner queue was not processed: {error}", fixable=False, unread=True)]
    return []


def check_outsiders(fix: bool) -> list[Problem]:
    """Queues each issue or pull request by an author outside `allowedAuthors` for the owner once. Each warning of `outsiders.warn` is a
    fixable problem, so the report lists it and queues no owner line (#1634)."""
    from lib import cmd_sweep, outsiders
    try:
        cfgs = [json.loads(p.read_text()) for _, p in cmd_sweep.boards()] if fix else []
        found = [(c["repoName"], f"{c['repoOwner']}/{c['repoName']}") for c in cfgs]
        outsiders.check(found)
        return [Problem("outsiders", line, fixable=True, unread=" did not run for " in line or " was not checked: " in line) for line in outsiders.warn(found)]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return [Problem("outsiders", f"the outsider check did not run: {error}", fixable=False, unread=True)]


def check_pull_requests(cfg: placement.Config) -> list[Problem]:
    """Each open pull request of each repo with a backlog config that names the checkout's origin, one problem each. It only reads: nothing is
    merged or closed, and a pull request whose outsider line is already queued stays with that line (#1805)."""
    from lib import cmd_owner, outsiders
    maintainer = bool(local_config.setting("engineBranch"))
    queued = [i["step"] for i in cmd_owner.items()]
    checked: set[str] = set()
    found: list[Problem] = []
    for repo in [OC_ROOT, *_repos(cfg), *repo_repair.adopted(cfg)]:
        if not local_config.has_backlog_config(repo) or (not maintainer and intake.engine_checkout(repo)):
            continue
        try:
            board = local_config.backlog_config(repo)
            slug = f"{board['repoOwner']}/{board['repoName']}".lower()
        except (OSError, ValueError, KeyError) as error:
            found.append(Problem("pull requests", f"the open pull requests of {repo.name} were not checked: {error}", unread=True))
            continue
        if slug in checked or slug != agent_loop.origin_of(repo):
            continue
        checked.add(slug)
        pulls = outsiders._rows(f"repos/{slug}/pulls?state=open&per_page=100")
        if pulls is None:
            found.append(Problem("pull requests", f"the open pull requests of {slug} were not checked: GitHub is held or the read failed", unread=True))
        for pr in pulls or []:
            ref = f"{slug}#{pr['number']}"
            if any(f"outsider {ref} " in step for step in queued):
                continue
            who = (pr.get("user") or {}).get("login") or "unknown"
            found.append(Problem("pull requests", f"{ref} is an open pull request by {who}: {pr.get('html_url')}"))
    return found


def check_repos(cfg: placement.Config, fix: bool) -> list[Problem]:
    """The daily repair of adopted repos. Without dailyRepoChanges it writes nothing, and each of its lines is a held one that names the setting."""
    if local_config.daily_repo_changes():
        return repo_repair.check(cfg, fix)
    return [Problem(HELD_STEP, f"{p.text.removesuffix(' (run with --fix)')}. {TURN_ON}") for p in repo_repair.check(cfg, False)]


def check_epics(cfg: placement.Config, fix: bool) -> list[Problem]:
    """With --fix and dailyRepoChanges, close each finished epic (complete_story.close_epics, #1713) of each repo with a backlog config that bug intake covers and
    each adopted private repo, only where the config names the checkout's origin. A user's install leaves its OliverCode checkout out. It
    returns no problem, since each close and failed check prints its own line and the next run tries again."""
    if not fix or not local_config.daily_repo_changes():
        return []
    import complete_story  # intake puts the backlog skill's scripts on the path
    maintainer = bool(local_config.setting("engineBranch"))
    checked: set[str] = set()
    for repo in [OC_ROOT, *_repos(cfg), *repo_repair.adopted(cfg)]:
        if not local_config.has_backlog_config(repo) or (not maintainer and intake.engine_checkout(repo)):
            continue
        try:
            board = local_config.backlog_config(repo)
            slug = f"{board['repoOwner']}/{board['repoName']}".lower()
            if slug not in checked and slug == agent_loop.origin_of(repo):
                checked.add(slug)
                complete_story.close_epics(board, repo)
        except Exception as exc:  # noqa: BLE001 -- one repo's epic check never stops the daily repair
            print(f"maintain: the epic check for {repo.name} failed open: {type(exc).__name__}: {exc}", file=sys.stderr)
    return []


AUDIT_WEEKDAY = 0  # Monday, the one day the daily run files each repo's test audit story (#2037)
AUDIT_TITLE = "Audit the tests of {name}"
AUDIT_BODY = """Weekly maintenance files this audit because {name} may keep tests that repeat a covered test.

Run the audit's test-necessity lens (skills/audit/references/lenses.md) on {name}, and remove each test it names as overlapping, naming each one FILE::test in the commit message. Each behavior keeps one test that asserts it.

```gherkin
Feature: The overlapping tests of {name} are removed
  Scenario: Each overlapping test named as FILE::test is removed
    Given the audit's overlapping tests named as FILE::test
    When the builder removes each one
    Then every behavior it covered still has a test
```

Existing coverage checked: the weekly job found no open test audit story for {name}.

Fit: removes tests that repeat a covered test, so the suite runs each behavior once; adds no file.

Repeatable: yes, once a week while the audit names overlapping tests.

Left out: the audit's other lenses and any test whose behavior no other test covers.

Epic: #{epic}
Blocked by: none.
Priority: P2. Size: S. Work type: Story.
"""


def check_test_audit(cfg: placement.Config, fix: bool) -> list[Problem]:
    """On Mondays with dailyRepoChanges on, file one test audit story in each repo with a backlog config that has none open, under its errorEpic
    (#2037). The repos are each adopted repo and, on a maintainer's install, OliverCode's own checkout. A check-only run names each story it would file.
    shortcut: a machine asleep on Monday files that week's stories on its next Monday run, upgrade to a stored last-filed date."""
    if not local_config.daily_repo_changes() or datetime.now().weekday() != AUDIT_WEEKDAY:
        return []
    maintainer = bool(local_config.setting("engineBranch"))
    problems = []
    for repo in [local_config.OC_ROOT, *repo_repair.adopted(cfg)]:
        if (repo == local_config.OC_ROOT and not maintainer) or not intake.has_backlog_config(repo):
            continue
        name = repo.name
        asked: dict = {}
        found = intake.epic_of(repo, local_config.OC_ROOT, asked=asked)
        if found and found[2] == "refused":
            problems.append(Problem(TEST_AUDIT_STEP, f"{name}: no test audit story is filed: {asked[found[0], repo]}"))
            continue
        if not found or found[2] not in ("open", "closed"):
            problems.append(Problem(TEST_AUDIT_STEP, f"{name}: no errorEpic to file a test audit story under: set the errorEpic key to an epic's issue number"))
            continue
        slug, epic, _ = found
        opened = open_issues.fetch(slug)
        title = AUDIT_TITLE.format(name=name)
        if opened is None:
            problems.append(Problem(TEST_AUDIT_STEP, f"{name}: the open issues of {slug} could not be read, so no test audit story was filed", fixable=True))
        elif any(str(issue.get("title", "")).startswith(title) for issue in opened):
            continue
        elif not fix:
            problems.append(Problem(TEST_AUDIT_STEP, f"{name}: a test audit story would be filed in Ready (run with --fix)", fixable=True))
        else:
            number = intake.file_story(slug, repo, title, AUDIT_BODY.format(name=name, epic=epic), intake.gh_api, status="Ready")
            problems.append(Problem(TEST_AUDIT_STEP, f"{name}: filed test audit story #{number} in Ready" if number
                                    else f"{name}: the test audit story could not be filed", fixable=True, fixed=bool(number)))
    return problems


def suite_record(code: int, out: str) -> dict:
    """The record of one clean-clone run: the commit it tested, its exit code, its test count and the modules that failed.
    The count is the summary line smoke_runner prints last, since a failed module's own `Ran` line comes first."""
    commit = re.search(r"on commit (\w+)", out)
    ran = re.findall(r"Ran (\d+) tests across", out)
    return {"commit": commit.group(1) if commit else "", "exit": code, "tests": int(ran[-1]) if ran else 0,
            "failed": re.findall(r"^--- (.+) ---$", out, re.M), "at": datetime.now(timezone.utc).timestamp()}


def run_clean_clone_suite(root: Path) -> dict:
    """Runs scripts/run-tests.sh on root, which tests a fresh clone of its HEAD, so uncommitted edits and this machine's branch names cannot pass it."""
    done = subprocess.run(["bash", str(root / "scripts" / "run-tests.sh"), str(root)], capture_output=True, text=True)
    return suite_record(done.returncode, done.stdout + done.stderr)


def check_suite(fix: bool, root: Path | None = None, record: Path | None = None, daily: dict | None = None) -> list[Problem]:
    """A maintainer's daily job runs the clean-clone suite once and writes its record for `olivercode health`. A failing run is a problem that
    names its modules. A user's install, whose settings name no engineBranch, runs none of OliverCode's tests (#1596). `daily` is given the tested
    commit, the exit code and the test count (#1607)."""
    if not fix or not local_config.setting("engineBranch"):
        return []
    from lib.health_checks import suite_record_path
    result = run_clean_clone_suite(root or OC_ROOT)
    if daily is not None:
        daily.update(suite_exit=result["exit"], tests=result["tests"])
        if result["commit"]:  # a clone that failed names none, so the row keeps the checkout's own
            daily["commit"] = result["commit"]
    record = record or suite_record_path()
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps(result))
    if not result["exit"]:
        return []
    return [Problem("suite", f"the clean-clone suite failed on commit {result['commit'] or 'unknown'}: {', '.join(result['failed']) or 'no module was named'}")]


def failure_gaps() -> list[tuple[str, str, str]]:
    """(repo, title, body) for each failing check the nightly run can name a repo for: a worktree whose commit hooks predate
    origin/main is filed under its own origin."""
    from lib import placement
    from lib.health_checks import stale_hook
    gaps = []
    for wt in placement.worktrees():
        path = Path(wt.path)
        why = stale_hook(path)
        slug = (repo_state.origin(path, timeout=60) or "") if why else ""
        if slug:
            gaps.append((slug, f"Rebase {path.name} onto origin/main to refresh its commit hooks",
                         f"The nightly maintenance job finds the commit hooks in {path} older than origin/main ({why}).\n\n"
                         f"Fix: `git -C \"{path}\" rebase origin/main`, then `olivercode worktree fix \"{path}\"`.\n"))
    return gaps


def check_failure_gaps(fix: bool) -> list[Problem]:
    """The daily run reports each failing check as a problem that names its repo and fix. It files no story and writes no list.
    A gate blocked 3 or more times is reported with its reason and latest time. A check that cannot read its inputs is reported."""
    if not fix:
        return []
    try:
        gaps = failure_gaps()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return [Problem("gaps", f"the failing checks could not be read: {error}", fixable=False, unread=True)]
    return [Problem("gaps", f"{repo}: {title}. {body.strip().splitlines()[-1]}", fixable=False) for repo, title, body in gaps] + \
           [Problem("blocker", line, fixable=False) for line in intake.repeated_blockers()]


STATE_STEP = "state"
RUN_STEP = "run folders"
TEMP_SWEEP_STEP = "temp sweep"
OLD_SECONDS = 3 * 86400  # nothing under a temp entry changed for this long before a sweep removes it
LEFTOVER_NAME = re.compile(r"olivercode-(?:[a-z]+-)+[a-z0-9_]{8}")  # 8 characters as tempfile draws them
BARE_RUN_NAME = re.compile(rf"{run_scope.RUN_PREFIX}[a-z0-9_]{{8}}")
OUTPUT_SUFFIXES = (".out", ".log", ".txt")
UNREAD_STATE = ("owner-shown-*",)  # root-level markers from before status_hint moved them to marks/ (#1726), which an old install may still hold
MARK_DAYS = 30
PREFIX = "com.olivercode."
LOG_QUIET_SECONDS = 3600  # a log written more recently than this may have a live writer, so it waits for a quieter run


def _removed_outputs() -> set[str]:
    """The file names a removed job wrote: its name with each output suffix."""
    from lib.cmd_install import REMOVED_JOBS
    return {label[len(PREFIX):] + suffix for label in REMOVED_JOBS for suffix in OUTPUT_SUFFIXES}


def _free_lock(path: Path, remove: bool) -> bool:
    """True when no process holds the flock on this lock file, so the process that made it is gone. With remove, the free file is
    deleted while its lock is still held. A file another process holds, or one that cannot be read, is left alone."""
    try:
        with path.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if remove:
                path.unlink(missing_ok=True)
            return True
    except OSError:
        return False


def _size_mtime(path: Path) -> tuple[int, float]:
    """The size and mtime of a log, or an empty log written now when it was deleted since the listing."""
    try:
        info = path.stat()
    except OSError:
        return 0, time.time()
    return info.st_size, info.st_mtime


def _cut_log(path: Path, cap: int) -> None:
    """Keep the newest whole lines of a log within `cap` bytes. The file is rewritten in place, so a process that holds it open keeps its handle. The failure
    log's cut lines are saved in its backups folder first (#1622), and a cut that cannot save them leaves the log whole."""
    data = path.read_bytes()
    start = max(len(data) - cap, 0)
    if start and data[start - 1:start] != b"\n":  # the window starts mid-line, so that line is cut too
        newline = data.find(b"\n", start)
        start = len(data) if newline < 0 else newline + 1
    if path.name == "failures.log":
        try:
            failure_log.cut(path, data[start:], data[:start])
        except OSError:
            pass  # the log stays whole, so the problem check_state reports stays unfixed
        return
    path.write_bytes(data[start:])


def _names(paths: list[Path]) -> str:
    return ", ".join(p.name for p in paths[:4]) + (" and more" if len(paths) > 4 else "")


def check_state(fix: bool, home: Path | None = None, limits: dict | None = None) -> list[Problem]:
    """The OliverCode home keeps only what is live. It reports each lock file no process holds, each output file of a removed job and
    each log over `stateLogBytes` in docs/LIMITS.json, with its count. With --fix it removes the locks and outputs and cuts the logs. A lock a live
    process holds is never touched. A run that passes no `home`, which is the real daily run, also sweeps the temp folders (#1638), prunes what runs
    leave, clears the chosen tool caches and reports folder sizes (#1671)."""
    from lib.health_checks import state_limits
    real = home is None
    home = home or failure_log.home()
    cap = (state_limits() if limits is None else limits)["stateLogBytes"]
    found = []
    locks = [p for p in sorted(home.glob("*.lock")) if _free_lock(p, remove=fix)]
    if locks:
        found.append(Problem(STATE_STEP, f"{len(locks)} lock file(s) that no process holds: {_names(locks)}", fixable=True,
                             fixed=fix and not any(p.exists() for p in locks), removed=_gone(locks, "lock file(s)")))
    dead = [home / name for name in sorted(_removed_outputs()) if (home / name).is_file()]
    if dead:
        if fix:
            for path in dead:
                path.unlink(missing_ok=True)
        found.append(Problem(STATE_STEP, f"{len(dead)} output file(s) of removed jobs: {_names(dead)}", fixable=True,
                             fixed=fix and not any(p.exists() for p in dead), removed=_gone(dead, "output file(s) of removed jobs")))
    unread = sorted({q for pattern in UNREAD_STATE for q in home.glob(pattern)})
    if unread:
        if fix:
            for path in unread:
                shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink(missing_ok=True)
        found.append(Problem(STATE_STEP, f"{len(unread)} file(s) no code reads: {', '.join(p.name for p in unread)}", fixable=True,
                             fixed=fix and not any(p.exists() for p in unread), removed=_gone(unread, "file(s) no code reads")))
    old = [p for p in (home / "marks").glob("*") if time.time() - p.stat().st_mtime > MARK_DAYS * 86400]  # status_hint's markers, one per chat and handed-back item
    if old:
        if fix:
            for path in old:
                path.unlink(missing_ok=True)
        found.append(Problem(STATE_STEP, f"{len(old)} marker(s) in marks older than {MARK_DAYS} days", fixable=True,
                             fixed=fix and not any(p.exists() for p in old), removed=_gone(old, "old marker(s)")))
    logs = sorted(p for p in home.iterdir() if p.suffix in (".log", ".out") and p.is_file()) if home.is_dir() else []
    quiet = [p for p in logs if time.time() - _size_mtime(p)[1] >= LOG_QUIET_SECONDS]  # a log still being written is cut by a later run
    big = [p for p in quiet if cap and _size_mtime(p)[0] > cap and p not in dead]
    if big:
        if fix:
            for path in big:
                _cut_log(path, cap)
        cut = [p for p in big if _size_mtime(p)[0] <= cap]
        found.append(Problem(STATE_STEP, f"{len(big)} log(s) over {cap} bytes: {_names(big)}", fixable=True, fixed=fix and cut == big,
                             removed=f"the oldest lines of {len(cut)} log(s): {_names(cut)}" if cut else ""))
    if real:
        found += [*sweep_test_leftovers(fix, [run_scope.user_temp(), run_scope.BASE]), *sweep_bare_run_folders(fix, [run_scope.BASE])]
        from lib import storage  # here, because storage imports this module
        cfg = placement.config()
        found += [*storage.prune(fix, home / "land", cfg.worktrees), *storage.clear_tool_caches(fix), *storage.sizes(cfg.root, fix)]  # sizes last, after what was cleared
    return found


def check_run_folders(fix: bool, base: str | None = None) -> list[Problem]:
    """A run folder whose runner is gone was left by a crash, and no process holds it. With --fix each is removed and counted. A folder whose
    runner is alive is never touched, and this step removes nothing else (#1617)."""
    dead = run_scope.leftovers(base)
    if not dead:
        return []
    if not fix:
        return [Problem(RUN_STEP, f"{len(dead)} run folder(s) left by a crashed run: {_names(dead)}", fixable=True)]
    for path in dead:
        run_scope.remove(path)
    left = [p for p in dead if os.path.lexists(p)]
    removed = _gone(dead, "run folder(s) left by a crashed run")
    if not left:
        return [Problem(RUN_STEP, f"{len(dead)} run folder(s) left by a crashed run removed: {_names(dead)}", fixable=True, fixed=True, removed=removed)]
    return [Problem(RUN_STEP, f"{len(left)} run folder(s) left by a crashed run could not be removed: {_names(left)}", fixable=True, removed=removed)]


def unchanged_since(path: Path, cutoff: float) -> bool:
    """True when `path` and everything under it last changed before `cutoff`. No link is followed, and a part that cannot be read counts as changed."""
    parts = [str(path)]
    try:
        while parts:
            part = parts.pop()
            info = os.lstat(part)
            if max(info.st_mtime, info.st_ctime) > cutoff:  # ctime too: a copy or an unpack keeps an old mtime on a new file
                return False
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(part) as entries:
                    parts += [entry.path for entry in entries]
    except OSError:
        return False
    return True


def _is_old(path: Path, name: re.Pattern, folders_only: bool) -> bool:
    """True when `path` has the whole `name` form, belongs to this user, is no link (and is a folder when `folders_only`) and is unchanged for OLD_SECONDS."""
    try:
        info = path.lstat()
    except OSError:
        return False
    kind = stat.S_ISDIR(info.st_mode) if folders_only else not stat.S_ISLNK(info.st_mode)
    return bool(name.fullmatch(path.name)) and kind and info.st_uid == os.getuid() and unchanged_since(path, time.time() - OLD_SECONDS)


def sweep(fix: bool, folders: list, what: str, ours: Callable[[Path], bool], remove: Callable[[Path], None], step: str,
          size: Callable[[list[Path]], str] = lambda paths: "") -> list[Problem]:
    """The entries in `folders` that `ours` accepts and no process holds. With `fix` each is judged again just before `remove` takes it. When the holder
    check fails, nothing more is removed and the problem says why. `size` adds the entries' size to the line that names them without `fix`."""
    found: set[Path] = set()
    for folder in folders:
        with contextlib.suppress(OSError):
            found.update(Path(os.path.realpath(folder)).iterdir())
    old = sorted(p for p in found if ours(p))
    if not old:
        return []
    tried: list[Path] = []
    why = ""
    try:
        busy = run_scope.held(old)
        old = [p for p in old if p not in busy]
        for path in old if fix else []:
            if run_scope.held([path]) or not ours(path):
                continue
            tried.append(path)
            with contextlib.suppress(OSError):  # an entry that stays is named below
                remove(path)
    except OSError as exc:
        why = f"{len(old) - len(tried)} {what} kept, because the check for processes that hold an entry failed: {exc}"
    if not fix:
        text = why or (f"{len(old)} {what}{size(old)}: {_names(old)}" if old else "")
        return [Problem(step, text, fixable=True)] if text else []
    left = [p for p in tried if os.path.lexists(p)]
    gone = [p for p in tried if p not in left]
    removed = f"{len(gone)} {what}: {_names(gone)}" if gone else ""
    problems = [Problem(step, f"{len(gone)} {what} removed: {_names(gone)}", fixable=True, fixed=True, removed=removed)] if gone else []
    if left:
        problems.append(Problem(step, f"{len(left)} {what} could not be removed: {_names(left)}", fixable=True))
    if why:
        problems.append(Problem(step, why, fixable=True))
    return problems


def _remove_temp(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        run_scope.remove(path)
    else:
        path.unlink()


def _sweep_old(fix: bool, folders: list[str], what: str, name: re.Pattern, folders_only: bool) -> list[Problem]:
    """`sweep` for the old temp entries of one name form."""
    return sweep(fix, folders, what, lambda path: _is_old(path, name, folders_only), _remove_temp, TEMP_SWEEP_STEP)


def sweep_test_leftovers(fix: bool, folders: list[str]) -> list[Problem]:
    """Each file or folder in `folders` that a test of OliverCode left: this user's, named olivercode-, words and 8 random characters, unchanged
    for 3 days and held by no process. With --fix each is removed and counted (#1638)."""
    return _sweep_old(fix, folders, "old test leftover(s)", LEFTOVER_NAME, folders_only=False)


def sweep_bare_run_folders(fix: bool, folders: list[str]) -> list[Problem]:
    """Each run folder in `folders` whose name carries no process number, so `check_run_folders` cannot tell whether its runner lives: this user's,
    unchanged for 3 days and held by no process. With --fix each is removed and counted (#1638)."""
    return _sweep_old(fix, folders, "old run folder(s) with no process number", BARE_RUN_NAME, folders_only=True)


def run(fix: bool, cfg: placement.Config | None = None, health: bool = True) -> list[Problem]:
    fleet = None if cfg is None else []  # a caller's own config checks only its repoRoot, never this machine's private repos
    cfg = cfg or placement.config()
    daily: dict = {}  # what the suite and health found, filled for the daily run-log row
    from lib import health_checks
    before = health_checks.memory_pressure() if fix and fleet is None else None
    problems = [*check_links(fix), *check_worktrees(cfg, fix), *check_branches(cfg, fix), *check_icloud(cfg, fix), *check_copies(cfg, fix),
                *check_git_sync(cfg, fix), *(check_repos(cfg, fix) if fleet is None else []), *(check_main_checkout(fix) if fleet is None else []), *(check_epics(cfg, fix) if fleet is None else []), *(check_test_audit(cfg, fix) if fleet is None else []), *(check_outsiders(fix) if fleet is None else []), *(check_pull_requests(cfg) if fleet is None else []), *(check_queues(fix) if fleet is None else []), *(check_suite(fix, daily=daily) if fleet is None else []), *(check_failure_gaps(fix) if fleet is None else []), *(check_state(fix) if fleet is None else []), *check_run_folders(fix), *check_hooks_path(cfg, fix), *check_retired_jobs(fix), *check_job_python(),*check_tidy(cfg, fix), *check_synced(cfg, fleet), *check_placement(cfg), *check_docs(cfg), *check_dead_weight(cfg, fix), *check_worktree_hooks(cfg)]
    problems += check_memory(before, problems) if fleet is None else []
    if health:  # health names what the steps above already named only once
        seen = {p.text for p in problems}
        problems += [p for p in check_health(daily) if p.text not in seen]
        if fix:  # the row carries suite fields only where the suite ran, which is a maintainer's install (#1596, #1732)
            agent_loop.append_run_log({"check": "daily", "at": failure_log.stamp(), **daily})
    if fix:
        ran = {*STEPS, *(MACHINE_STEPS if fleet is None else ()), *(("health",) if health else ()), *(("suite",) if "suite_exit" in daily else ())}
        _close_gone(cfg, ran, problems)
    return problems


def _same(step: str) -> str:
    """An owner line's text without each commit age and count of days running, so a day alone makes it no new line."""
    return PASSING.sub("", step)


def _owner_step(p: Problem) -> str:
    """The owner line that asks about a problem: its lines joined into one step, or its first line alone when the queue refuses that text."""
    from lib import cmd_owner
    first, *rest = (line.strip() for line in p.text.splitlines())
    head = f"maintain {p.step}: {first}"
    joined = f"{head} {'; '.join(rest)}" if rest else head
    return head if cmd_owner.holds_secret(joined) else joined


def _hooks_queues_it(p: Problem) -> bool:
    """True for a stale worktree the gaps step reports, since the hooks step queues the same worktree."""
    return p.step == "gaps" and not p.unread


def _hooks_step(problems: list[Problem]) -> str:
    """The one owner line for every worktree whose commit hooks predate origin/main, naming each and the fix, so the owner answers once (#1798).
    "" when none differs or the read failed."""
    places = [p.text.partition(" runs commit hooks")[0] for p in problems if p.step == "hooks" and not p.unread]
    if not places:
        return ""
    return (f"maintain hooks: {len(places)} worktree(s) run commit hooks older than origin/main: {', '.join(places)}. "
            "Rebase each with `git -C \"<path>\" rebase origin/main`, then run `olivercode worktree fix \"<path>\"` on each")


def _queue_decision(step: str) -> None:
    """Queue a problem only the owner can settle, once: not while a line with its text is open, nor while the latest such line holds an answer
    and no run has stopped reporting it."""
    from lib import cmd_owner
    same = [i for i in cmd_owner.items() if _same(str(i.get("step", ""))) == _same(step)]
    if any(i["status"] == "open" for i in same) or (same and same[-1].get("answer") and not same[-1].get("gone")):
        return
    with contextlib.suppress(ValueError):  # a first line the queue refuses too stays in the report alone
        cmd_owner.add("maintain", step)


def _close_gone(cfg: placement.Config, ran: set[str], problems: list[Problem]) -> None:
    """Close each open owner line of a step in `ran` whose text no problem carries, and record that on an answered one. A step that reports a
    failed read keeps its lines, and so does every step when the repo root cannot be listed (#1723)."""
    from lib import cmd_owner
    try:
        os.listdir(cfg.root)
    except OSError:
        return
    read = tuple(f"maintain {step}:" for step in ran - {p.step for p in problems if p.unread})
    carried = {_same(_owner_step(p)) for p in problems if not _hooks_queues_it(p) and p.step != "hooks"}
    if hooks := _hooks_step(problems):  # the one hooks line stays while its set of worktrees does (#1798)
        carried.add(_same(hooks))
    twice = {_same(_owner_step(p)) for p in problems if _hooks_queues_it(p)}
    for item in cmd_owner.items():
        step = str(item.get("step", ""))
        if item.get("session") != "maintain" or not step.startswith(read) or _same(step) in carried:
            continue
        if item["status"] == "open":
            cmd_owner.close(item["id"], TWICE_REASON if _same(step) in twice else GONE_REASON)
        elif item.get("answer") and not item.get("gone"):
            cmd_owner.mark_gone(item["id"])


def report(problems: list[Problem], fix: bool) -> int:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [f"OliverCode maintain {stamp} ({'fixing' if fix else 'checking only'})",
             f"  interpreter: {sys.executable} ({sys.version_info[0]}.{sys.version_info[1]})"]
    left = 0
    for p in problems:
        if p.fixed:
            state = "FIXED"
        elif p.fixable and not fix:
            state = "FIXABLE (run with --fix)"
        elif p.step in REPORT_ONLY or _hooks_queues_it(p) or (p.step == "hooks" and p.unread) or (p.step == "tidy" and not fix):  # no owner decision settles a repeat gate block (#1569) or low memory (#1637); a check only run asks nothing about a kept worktree (#1840)
            state = "REPORTED"
        else:
            state = "NEEDS A DECISION" if not p.fixable else "NOT FIXED"
        lines.append(f"  [{state}] {p.step}: {p.text}")
        if state == "NEEDS A DECISION" and p.step != "hooks":  # the hooks step asks once for all its worktrees, below (#1798)
            _queue_decision(_owner_step(p))
        if not p.fixed and p.step not in UNCOUNTED:
            left += 1
            failure_log.record("maintain", f"{p.step}: {p.text}", "machine")
    if hooks := _hooks_step(problems):
        _queue_decision(hooks)
    if not problems:
        lines.append("  [OK] nothing to repair")
    text = "\n".join(lines)
    if left or any(p.step == HELD_STEP for p in problems):  # a run that leaves no failure prints nothing unless it held a change back (#1832); the log still records it
        print(text)
    log = failure_log.home() / "maintenance.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    failure_log.append_private(log, text + "\n")
    failure_log.trim(log)
    return 1 if left else 0


def job_python() -> str:
    """The python3 the daily job runs: one that meets the minimum, else the system python3 so the job still installs."""
    if sys.version_info[:2] >= MIN_PYTHON:
        return sys.executable
    return newer_python() or shutil.which("python3") or "/usr/bin/python3"


def plist() -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [job_python(), str(OC_ROOT / "scripts" / "olivercode"), "maintain", "--fix"],
        "StartCalendarInterval": {"Hour": 6, "Minute": 30},
        "StandardOutPath": str(failure_log.home() / "maintain.out"),
        "StandardErrorPath": str(failure_log.home() / "maintain.out"),
    }


def schedule(on: bool) -> int:
    return launchd.schedule(on, LABEL, plist, "daily maintenance job",
                            "`olivercode maintain --fix` runs daily at 06:30. Remove it with `olivercode maintain --unschedule`.")


def command_maintain(argv: list[str]) -> int:
    if argv == ["--schedule"]:
        return schedule(True)
    if argv == ["--unschedule"]:
        return schedule(False)
    if argv not in ([], ["--fix"]):
        print("Usage: olivercode maintain [--fix | --schedule | --unschedule]")
        return 1
    fix = argv == ["--fix"]
    changes = local_config.daily_repo_changes()
    write = changes and fix  # a check only run writes nothing, so bug intake waits for --fix (#1868)
    held = [] if write else [Problem(HELD_STEP, f"bug intake did not run, so no bug story was filed or reopened, and no finished epic was closed. {TURN_ON if not changes else 'Run with --fix to let it run.'}")]
    for repo in dict.fromkeys([OC_ROOT, *_repos(placement.config())]) if write else ():  # the daily run files the bugs each repo's failure and run logs hold, each read once by a fresh reader (#1371, #1397)
        try:
            with contextlib.redirect_stdout(io.StringIO()):  # a clean daily run prints nothing, and a failure still reaches stderr
                intake.bugs(repo)
        except Exception as exc:  # noqa: BLE001 -- bug intake never stops the daily repair
            print(f"maintain: bug intake for {repo.name} failed open: {type(exc).__name__}: {exc}", file=sys.stderr)
    return report([*held, *run(fix)], fix)
