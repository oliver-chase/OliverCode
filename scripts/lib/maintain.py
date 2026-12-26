"""`olivercode maintain`: check this machine's harness and repair what is safe to repair.

Each step returns the problems it found and, with --fix, repairs the ones that cannot lose work.
The steps, their limits and the owner queue lines are described in docs/REFERENCE.md, under daily maintenance.
"""

from __future__ import annotations

import contextlib
import getpass
import io
import os
import platform
import re
import signal
import subprocess
import sys
import time
import types
from functools import partial
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from lib import gh_budget
from lib import agent_loop, board_api, failure_log, health_machine, hygiene, intake, launchd, placement
from lib import process_table, repo_gates, repo_repair, repo_state, run_lock
from lib import local_config, saved_state, update_state
from lib.local_config import OC_ROOT, claude_dir
from lib import gitfiles, limits, storage
from lib.health_report import NO_ADVICE
from lib.main_checkout import fast_forward
from lib.repo_state import Problem
from lib.storage import STORAGE_STEP
from lib.maintain_state import _free_lock, _gone, check_plans, check_run_folders, check_state, stray_worktree_files

LABEL = launchd.MAINTAIN_LABEL
DOWNLOAD_SECONDS = 60
TEMP_STEP = "temp"  # health's temp folder warning: reported, and neither the exit code nor the failure log counts it
HELD_STEP = "held"  # what dailyRepoChanges being off held back: counted as no failure, like TEMP_STEP
TURN_ON = "To turn this on, set dailyRepoChanges to true in olivercode.local.json"
IN_USE_STEP = "in use"  # worktrees kept while something uses them: named in the report, never asked about or counted as failures
UNCOUNTED = {TEMP_STEP, STORAGE_STEP, HELD_STEP, IN_USE_STEP}
REPORT_ONLY = {"blocker", "ci", "memory", "repair", *UNCOUNTED}  # problem steps the report names and no owner queue line asks about; repair is repo_repair's
# The steps whose owner lines a run with --fix may close, besides suite and health, which count when they ran.
STEPS = ("links", "worktrees", "branches", "stashes", "icloud", "copies", "gitsync", "run folders", "hookspath", "tidy", "synced",
         "placement", "docs", "hooks")
# run only on this machine's own config
MACHINE_STEPS = ("temporary", "checkout", "delete-on-merge", "outsiders", "pull requests", "queues", "gaps", "state",
                 "temp sweep", "backups", "update")
# what a day alone changes in a problem's text
PASSING = re.compile(r"(?<=last commit )[^)]*? ago|(?<=has run )\d+ day\(s\)"
                     r"|(?<=last ran )[\d.]+ days ago|, and origin has \d+ more"
                     r"|(?<=oldest )\d+(?= hours old)|(?<=\. )(?:\d+|under 1) MB(?=\. Recommended)")
KEEP_ONLY = {"tidy", "branches", "stashes"}  # steps whose one answer is keep: the log holds them and the owner queue none
GONE_REASON = "the daily job no longer reports it"


def dataless_files(repo: Path) -> list[Path]:
    """Files in the repo's .git that iCloud evicted: they read as empty until downloaded, and git hangs on them."""
    ran = subprocess.run(["find", str((repo / ".git").resolve()), "-type", "f", "-flags", "+dataless"], capture_output=True, text=True)
    return [Path(line) for line in ran.stdout.splitlines() if line]


def check_links(fix: bool, install) -> list[Problem]:
    """A dangling CLAUDE.md, VOICE.md or skill link loads no rules. `install` re-points them: the launcher passes `command_install`."""
    from lib.skill_links import broken_links, link_state
    skills = claude_dir() / "skills"
    links = {claude_dir() / n: OC_ROOT / rel for n, rel in launchd.RULE_LINKS.items()}
    links |= {skills / n: OC_ROOT / "skills" / n for n in (broken_links(skills) if skills.is_dir() else [])}
    dangling = lambda: [p for p, want in links.items() if link_state(p, want) == "broken"]  # noqa: E731
    broken = dangling()
    if not broken:
        return []
    problem = Problem("links", f"{len(broken)} dangling link(s) in ~/.claude: " + ", ".join(p.name for p in broken[:5]), fixable=True)
    if fix:
        with contextlib.redirect_stdout(io.StringIO()):
            install()
        problem.fixed = not dangling()
        problem.removed = _gone(broken, "dangling link(s)")[1]
    return [problem]


def _missing(repo: Path) -> list[str]:
    return [l[9:] for l in gitfiles.run(repo, "worktree", "list", "--porcelain", timeout=60).stdout.splitlines() if l.startswith("worktree ") and not Path(l[9:]).exists()]


def check_worktrees(cfg: placement.Config, fix: bool) -> list[Problem]:
    """A worktree whose folder is gone leaves metadata that git keeps listing. `git worktree prune` drops only that. A worktree in the older _worktrees
    folder, which Spotlight indexes, is named, and with --fix `git worktree move` takes an idle one into the worktrees folder when no run holds its repo,
    and the emptied older folder goes."""
    found = []
    for repo in repo_state.fleet_repos(cfg.root):
        if not (gone := _missing(repo)):
            continue
        problem = Problem("worktrees", f"{repo.name}: {len(gone)} worktree(s) with no folder: {', '.join(gone[:3])}", fixable=True)
        if fix:
            placement.forget_missing(repo)
            problem.fixed = not (left := _missing(repo))
            if len(gone) > len(left):
                problem.removed = f"{repo.name}: {len(gone) - len(left)} record(s) of worktrees with no folder"
        found.append(problem)
    legacy = cfg.root / placement.LEGACY_WORKTREES
    for wt in placement.worktrees(cfg) if legacy != cfg.worktrees else []:
        if wt.path.parent.resolve() != legacy.resolve():
            continue
        problem = Problem("worktrees", f"{wt.path} sits where Spotlight indexes it", fixable=True)
        slug = repo_state.origin(wt.common, timeout=30)
        if (fix and not placement.runs_olivercode(wt.path) and not placement.held_reason(wt)
                and not (slug and run_lock.active(slug))):
            cfg.worktrees.mkdir(parents=True, exist_ok=True)
            dest = cfg.worktrees / wt.path.name
            if gitfiles.run(wt.common, "worktree", "move", str(wt.path), str(dest), timeout=60).returncode == 0:
                problem.fixed, problem.removed, wt.path = True, f"moved {wt.path} to {dest}", dest  # the shared list follows the move
        found.append(problem)
    if fix:
        with contextlib.suppress(OSError):
            legacy.rmdir()  # only when empty
    return found


STALE_BRANCH_HOURS = 24


def _base_ref(repo: Path) -> str | None:
    """The ref branches are merged into: the repo's default branch as the drain names it, else origin's main or master, else the local one."""
    for ref in (placement._default_ref(repo), "origin/main", "origin/master", "main", "master"):
        if gitfiles.run(repo, "rev-parse", "--verify", "--quiet", ref, timeout=60).returncode == 0:
            return ref
    return None


def _open_story_numbers(repo: Path) -> set[int] | None:
    """Numbers of the repo's open stories, or None when it has no backlog config or GitHub could not be read."""
    try:
        board = local_config.backlog_config(repo)
        return set(intake.open_stories(f"{board['repoOwner']}/{board['repoName']}"))
    except (OSError, ValueError, KeyError, RuntimeError):
        return None


def _oldest(now: float, stamps: dict[str, int], names: list[str]) -> str:
    return f"{int(now - min(stamps[n] for n in names)) // 3600} hours old"


def _story_landed(repo: Path, base: str, text: str, open_now: set[int] | None) -> bool:
    """True when `text` (a branch name or stash subject) names a story that is closed and has its landing commit on `base`. open_now None: not read, so false."""
    story = placement.STORY_BRANCH.search(text)
    return bool(story and open_now is not None and int(story[1]) not in open_now and placement.landing_sha(repo, base, story[1]))


def _save_bundle(repo: Path, sha: str, base: str, kind: str) -> Path | None:
    """Bundle the history of commit SHA that `base` lacks under backups/KIND, once git has written it. None when it did not."""
    ref = f"refs/olivercode/{kind}/{sha}"  # a bundle takes refs, not bare commits
    bundle = failure_log.home() / "backups" / kind / f"{repo.name}-{sha[:12]}.bundle"
    bundle.parent.mkdir(parents=True, exist_ok=True)
    gitfiles.run(repo, "update-ref", ref, sha, timeout=60)
    made = gitfiles.run(repo, "bundle", "create", str(bundle), ref, "--not", base, timeout=60)
    gitfiles.run(repo, "update-ref", "-d", ref, timeout=60)
    return bundle if made.returncode == 0 else None


def check_branches(cfg: placement.Config, fix: bool, now: float | None = None) -> list[Problem]:
    """Merged local branches are clutter, and with --fix only those are deleted, each through `placement.remove_branch`, which keeps one it cannot clear.
    An unmerged branch older than 24 hours that no worktree has checked out has no live session: with --fix one proven landed (patch-equivalent on the base, or its
    story closed with the landing commit there) is bundled and removed, and an unproven one is reported and left."""
    now = time.time() if now is None else now
    found, swept = [], swept_repos(cfg)
    for repo in repo_state.fleet_repos(cfg.root):
        if (base := _base_ref(repo)) is None:
            continue
        busy = placement.checked_out(gitfiles.run(repo, "worktree", "list", "--porcelain", timeout=60).stdout) | placement.PROTECTED_REMOTE_BRANCHES | {agent_loop.default_branch(repo)}
        merged = set(gitfiles.run(repo, "branch", "--merged", base, "--format=%(refname:short)", timeout=60).stdout.split())
        theirs = placement.CLOSED_BRANCH.fullmatch if repo.resolve() in swept else lambda _: None
        mergeable = sorted(b for b in merged - busy if not theirs(b))
        if mergeable:
            text = f"{len(mergeable)} merged local branch(es) ({', '.join(mergeable[:4])})"
            problem = Problem("branches", f"{repo.name}: {text}", fixable=True)
            if fix:
                for name in mergeable:
                    placement.remove_branch(repo, name, "local")
                after = set(gitfiles.run(repo, "branch", "--format=%(refname:short)", timeout=60).stdout.split())
                problem.fixed = not (set(mergeable) & after)
                if deleted := [name for name in mergeable if name not in after]:
                    problem.removed = f"{repo.name}: {len(deleted)} merged local branch(es): {', '.join(deleted[:4])}"
            found.append(problem)
        stale = {}  # name -> commit time
        for line in gitfiles.run(repo, "for-each-ref", "--format=%(refname:short) %(committerdate:unix)", "refs/heads", timeout=60).stdout.splitlines():
            name, _, stamp = line.rpartition(" ")
            if name not in merged and name not in busy and stamp.isdigit() and now - int(stamp) > STALE_BRANCH_HOURS * 3600:
                stale[name] = int(stamp)
        open_now = _open_story_numbers(repo) if any(placement.STORY_BRANCH.search(n) for n in stale) else None  # None: not read, so nothing is judged closed
        proven = sorted(n for n in stale if not theirs(n) and (placement.held_by_default(repo, n, base) or _story_landed(repo, base, n, open_now)))
        if proven:
            problem = Problem("branches", f"{repo.name}: {len(proven)} landed local branch(es) ({', '.join(proven[:4])})", fixable=True)
            if fix:
                deleted = [n for n in proven if _save_bundle(repo, gitfiles.out(repo, "rev-parse", n, timeout=60).strip(), base, "branches")
                           and placement.remove_branch(repo, n, "local", saved=True).startswith("REMOVE")]
                problem.fixed = len(deleted) == len(proven)
                if deleted:
                    problem.removed = f"{repo.name}: {len(deleted)} landed local branch(es), bundled first: {', '.join(deleted[:4])}"
            found.append(problem)
        stale = {n: t for n, t in stale.items() if n not in proven and not theirs(n)}
        waiting = sorted(n for n in stale if open_now is not None and (m := placement.STORY_BRANCH.fullmatch(n)) and int(m[1]) in open_now)
        if waiting:  # open work is asked about once per repo and never removed
            found.append(Problem("branches", f"{repo.name}: {len(waiting)} branch(es) hold commits not on main for a story still open, oldest {_oldest(now, stale, waiting)} ({', '.join(waiting[:4])}): land when validation passes"))
        unproven = sorted(n for n in stale if n not in waiting)
        if unproven:
            found.append(Problem("branches", f"{repo.name}: {len(unproven)} unproven branch(es) older than {STALE_BRANCH_HOURS} hours with no worktree, oldest {_oldest(now, stale, unproven)}: {', '.join(unproven[:4])}"))
    return found


def drop_stash(repo: Path, sha: str) -> bool:
    """Drop the stash at commit SHA, found by commit since each new stash renumbers the rest."""
    held = gitfiles.run(repo, "stash", "list", "--format=%H", timeout=60).stdout.split()
    return sha in held and gitfiles.run(repo, "stash", "drop", "-q",
                                        f"stash@{{{held.index(sha)}}}", timeout=60).returncode == 0


def check_stashes(cfg: placement.Config, fix: bool) -> list[Problem]:
    """A stash that adds nothing to the base branch, or whose story is closed with its landing commit there, is clutter, and with --fix it is
    saved to a bundle and dropped. One that holds other work is named for the owner and stays.
    shortcut: merge-tree --merge-base needs git 2.40, so an older git keeps every stash;
    upgrade when a machine on an older git piles them up."""
    found, now = [], time.time()
    for repo in repo_state.fleet_repos(cfg.root):
        if (base := _base_ref(repo)) is None:
            continue
        tree = gitfiles.out(repo, "rev-parse", f"{base}^{{tree}}", timeout=60).split() or [None]
        held = set(gitfiles.out(repo, "ls-tree", "-r", base, timeout=60).splitlines())
        listed = gitfiles.out(repo, "stash", "list", "--format=%H %gs", timeout=60).splitlines()
        open_now, holding = None, []
        for sha, _, subject in (line.partition(" ") for line in listed):
            name = f"{repo.name}: stash {sha[:8]} ({subject})"
            # the working and staged changes each merge into base, and ^3 holds the untracked files
            merged = [gitfiles.out(repo, "merge-tree", "--write-tree", f"--merge-base={sha}^1",
                                   base, side, timeout=60).split()[:1]
                      for side in (sha, f"{sha}^2")]
            untracked = gitfiles.out(repo, "ls-tree", "-r", f"{sha}^3", timeout=60).splitlines()
            nothing = merged == [tree, tree] and held.issuperset(untracked)
            if not nothing and placement.STORY_BRANCH.search(subject):
                open_now = open_now if open_now is not None else _open_story_numbers(repo)
            landed = not nothing and _story_landed(repo, base, subject, open_now)
            if not (nothing or landed):
                holding.append((sha, int(gitfiles.out(repo, "log", "-1", "--format=%ct", sha, timeout=60).strip() or now)))
                continue
            problem = Problem("stashes", f"{name} {'adds nothing to' if nothing else 'is of a story landed on'} {base}", fixable=True)
            if fix:
                bundle = _save_bundle(repo, sha, base, "stashes")
                problem.fixed = bool(bundle) and drop_stash(repo, sha)
                problem.removed = f"{name}, saved to {bundle}" if problem.fixed else ""
            found.append(problem)
        if holding:  # one line per repo
            found.append(Problem("stashes", f"{repo.name}: {len(holding)} unproven stash(es) hold changes not on {base}, oldest {_oldest(now, dict(holding), [s for s, _ in holding])} ({', '.join(s[:8] for s, _ in holding[:4])})"))
    return found


def check_icloud(cfg: placement.Config, fix: bool) -> list[Problem]:
    """Evicted .git files make git hang. Reading them downloads them."""
    found = []
    for repo in repo_state.fleet_repos(cfg.root):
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
    for repo in repo_state.fleet_repos(cfg.root):
        if not (configured := repo_gates.hooks_path(repo)) or not Path(configured).expanduser().is_absolute() or not repo_gates.has_gates(repo):
            continue
        found.append(problem := Problem("hookspath", f"{repo.name}: core.hooksPath is the absolute path {configured}", fixable=True))
        if fix:
            gitfiles.run(repo, "config", "core.hooksPath", ".githooks", timeout=60)
            problem.fixed = repo_gates.hooks_path(repo) == ".githooks"
    return found


def check_worktree_hooks(cfg: placement.Config) -> list[Problem]:
    """Each linked worktree whose commit hooks predate origin/main, named once. Left alone: a rebase is the owner's call."""
    from lib.health_standards import hooks_not_compared_text, stale_hook_text, stale_worktree_hooks
    try:
        stale = stale_worktree_hooks(placement.worktrees(cfg))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return [Problem("hooks", f"the worktree commit hooks could not be read: {error}", unread=True)]
    if not stale and (text := hooks_not_compared_text()):
        return [Problem("hooks", text)]
    return [Problem("hooks", stale_hook_text(path, why)) for path, why in stale]


def check_placement(cfg: placement.Config) -> list[Problem]:
    """A checkout outside repoRoot is the owner's to move, so it is reported with the command that moves it."""
    return [Problem("placement", f"{f.kind} out of place: {f.path}. {f.fix}") for f in placement.findings(cfg)]


def check_copies(cfg: placement.Config, fix: bool) -> list[Problem]:
    """Numbered sync-conflict copies: identical ones are deleted, older ones archived, newer ones left for the owner."""
    found = []
    for repo in repo_state.fleet_repos(cfg.root):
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
    for repo in repo_state.fleet_repos(cfg.root) if marker else []:
        if hygiene.git_protected(repo):
            continue
        found.append(problem := Problem("gitsync", f"{repo.name}: .git is inside {marker}", fixable=True))
        if fix:
            copies = list(repo.glob(".git [0-9]*"))
            problem.fixed = not (why := hygiene.protect_git(repo, cfg.archive))
            problem.removed = _gone(copies, f"sync copy(ies) of .git in {repo.name}")[1]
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
    return [Problem("docs", f"{repo.name}: {line}") for repo in repo_state.fleet_repos(cfg.root) for line in hygiene.stale_docs(repo)]


MONTHLY_DAY = 1  # shortcut: a machine off on this day asks next month, when to upgrade: a last-asked stamp


def check_dead_weight(cfg: placement.Config, fix: bool, now: datetime | None = None) -> list[Problem]:
    """On the monthly day of a --fix run, one owner question per repo that names its blank CSV columns, unread files and replaced v1 twins with a
    recommendation each. A repo whose test lines pass twice its other lines gets one more line naming the ratio and asking for a cut.
    Nothing is removed."""
    now = now or datetime.now()
    if not fix or now.day != MONTHLY_DAY:
        return []
    found = []
    for repo in repo_state.fleet_repos(cfg.root):
        if lines := hygiene.dead_weight(repo, now.timestamp()):
            found.append(Problem("dead weight", f"{repo.name}: keep, archive or delete? " + "; ".join(lines), fixable=False))
        code, tests = limits.line_totals(repo)
        if tests > 2 * code:
            found.append(Problem("test growth", f"{repo.name}: {tests} test lines against {code} code lines, {tests / max(code, 1):.1f} times; run \"do a cut\"", fixable=False))
    return found


def check_main_checkout(fix: bool, root: Path | None = None) -> list[Problem]:
    """The OliverCode checkout that runs the hooks fast-forwards to origin/main when it is clean. main_checkout.drift reports its lag when it has
    local edits or its own commits, because the hooks and gates it runs are then older than main's."""
    root = root or OC_ROOT
    fetched = gitfiles.run(root, "fetch", "-q", "origin", timeout=60)
    failed = [Problem("checkout", f"{root}: git fetch failed: {fetched.stderr.strip()[:200]}", fixable=True, unread=True)] if fetched.returncode else []
    branch = agent_loop.default_branch(root)
    behind, state = repo_state.main_checkout_lag(root, branch=branch)
    from lib import main_checkout
    drifted = failed + [Problem("checkout", line) for line in main_checkout.drift(root)]
    if not behind or state != "clean":  # drift names edited, off-main and diverged lag, and an unread lag counts 0 behind
        return drifted
    problem = Problem("checkout", f"{root} is {behind} commit(s) behind origin/{branch} and clean",
                      fixable=True)
    if fix:
        problem.fixed = fast_forward(root, branch=branch)[2]
    return [problem, *drifted]


def _building() -> list[str]:
    """The repos a live drain run holds on this computer."""
    now = time.time()
    return [r.stem.replace("__", "/") for r in sorted((gh_budget.home() / "runs").glob("*.json"))
            if not run_lock.dead_reason(saved_state.read(r), now)]


def check_update(start: str) -> list[Problem]:
    """Runs `olivercode update` when the tracked branch has new commits and no drain or landing runs
    here. `start` is the commit the daily run began on: check_main_checkout may have fast-forwarded
    past it, and install still has to run. A refused update is the owner's to fix."""
    root = OC_ROOT
    if stuck := update_state.problem(root):
        return [Problem("update", f"{platform.node()}: OliverCode at {root} was not updated: "
                                  f"{stuck[0]}. Fix: {stuck[1]}")]
    head = lambda: gitfiles.out(root, "rev-parse", "HEAD", timeout=30).strip()  # noqa: E731
    target = "refs/tags/stable^{commit}" if update_state.detached(root) else "@{u}"
    new = gitfiles.out(root, "rev-parse", target, timeout=30).strip()
    locks = (failure_log.home() / "land").glob("*.lock")
    if new == head() == start or _building() or any(not _free_lock(p, False) for p in locks):
        return []
    problem = Problem("update", f"OliverCode at {root} has new commits to install", fixable=True)
    if update_state.command_update(root) == 0:
        problem.fixed = True
        problem.text = f"updated OliverCode at {root} from {start[:12]} to {head()[:12]}"
    return [problem]


def check_health(health_results, daily: dict | None = None, cfg: placement.Config | None = None) -> list[Problem]:
    """Anything `olivercode health` fails on that the steps above did not repair, and its temp
    folder warning. `health_results` is the launcher's cmd_health.health_results. `daily` gets each failure and warning. `cfg` files those a commit fixes."""
    from lib.health_checks import TEMP_LINE
    from lib.health_report import included, lines as cause_lines
    building = _building()  # the landing check's gates and tests would take the builders' cores
    found = [(level, line.split("\n")[0]) for _, rows in health_results(daily_run=True, skip_settings=bool(building)) for level, line in cause_lines(included(rows))]  # the headline only: a detail list would reword a queued owner item
    lines, warnings = ([line for level, line in found if level == tag] for tag in ("FAIL", "WARN"))
    if daily is not None:
        daily.update(health_failures=lines, health_warnings=warnings)
    failed, filed = [], []
    if lines:
        from lib.health_standards import Gap
        for repo in repo_repair.adopted(cfg) if cfg else []:
            starts = tuple(f"{repo.name}: {r}: " for r in ("hooks", "validation"))
            held = [l for l in lines if l.startswith(starts) and ". Fix: " in l]
            gaps = [Gap(r, *why.rsplit(". Fix: ", 1), ())
                    for _, r, why in (l.split(": ", 2) for l in held)]
            if repo_repair._file_repair(repo, gaps, True, failed, each=True) is not None:
                filed += held
        hooks = [l for l in lines if l.split(": ", 2)[1:2] == ["hooks"] and l not in filed]
        failed += [Problem(repo_repair.STEP if l in filed or repo_repair.handles(l) else "health",
                           l) for l in lines if l not in hooks]
        if hooks:  # every repo whose hooks fail is one owner question, naming each with its fix
            failed.append(Problem("health", _hooks_question(hooks)))
    return failed + [Problem(TEMP_STEP, l) for l in warnings if l.startswith(TEMP_LINE)]


def _hooks_question(lines: list[str]) -> str:
    """One line naming each repo whose health check fails on hooks with its fix command, so the owner answers once."""
    repos = [f"{l.split(': ', 1)[0]} (`{l.rsplit('. Fix: ', 1)[-1]}`)" for l in lines]
    return f"{len(repos)} repo(s) fail the hooks requirement, each fixed with its command: {'; '.join(repos)}"


STRAY_COMMANDS = {"claude", "ffmpeg", "python", "python3", "Python"}
ONE_TIME_DATE = re.compile(r"-(\d{4}-\d{2}-\d{2})$")


def _stray_processes(ps_text: str, own_pid: int) -> list[str]:
    """One line per claude, ffmpeg or python process of this user that has run a day or more.
    Another account's processes are not this user's to report."""
    user = getpass.getuser()
    return [f"process {pid} ({comm}) owned by {user} has run {etime.split('-')[0]} day(s)"
            for pid, etime, _, comm in health_machine.old_processes(ps_text, user)
            if pid != str(own_pid) and comm in STRAY_COMMANDS]


def check_tidy(cfg: placement.Config, fix: bool, ps_text: str | None = None, tasks_dir: Path | None = None, today: str | None = None) -> list[Problem]:
    """The daily tidy: with --fix, remove merged and clean worktrees (the `olivercode clean --apply` step). List, and delete none of, the
    worktrees that stay and why, branches with commits not on the default branch, claude, ffmpeg and python processes older than a day,
    and one-time scheduled tasks whose dated name has passed."""
    found: list[Problem] = []
    removed, kept = [], {}  # kept: repo name -> (path, commit time) of each worktree held for the owner
    found += [*stray_worktree_files(cfg, fix), *check_plans(cfg, fix)]
    for repo in sorted(swept_repos(cfg)) if fix else []:  # before the read
        swept = placement.sweep(repo)
        found += [Problem("tidy", l, fixable=False) for l in swept if l.startswith("FAILED")]
        if took := [l.split(": ", 1)[1] for l in swept if l.startswith("REMOVE")]:
            what = f"{len(took)} item(s) of closed stories in {repo.name}: {'; '.join(took)}"
            found.append(Problem("tidy", f"removed {what}", True, fixed=True, removed=what))
    trees = placement.worktrees(cfg)
    sizes = {str(wt.path): storage.measure(wt.path) for wt in trees if fix and wt.merged and not wt.dirty}  # read before the removal, for the space freed
    if fix:
        for wt in trees:  # a proven-landed worktree's commits are bundled before its checkout goes
            if wt.merged and not wt.dirty and (base := _base_ref(wt.common)) and (head := gitfiles.out(wt.path, "rev-parse", "HEAD", timeout=60).strip()):
                _save_bundle(wt.common, head, base, "worktrees")  # no bundle when base holds every commit: nothing to save
        lines = placement.clean(swept_repos(cfg), cfg, apply=True)  # a branch whose changes main holds loses nothing
        removed = [l for l in lines if l.startswith("REMOVE") and " origin/" not in l]
        if branches := [l.split(" ", 2)[2].split(" (")[0] for l in lines if l.startswith("REMOVE") and " origin/" in l]:
            found.append(Problem("tidy", f"deleted {len(branches)} origin branch(es) whose changes main holds: " + "; ".join(branches), fixable=True, fixed=True, removed=f"{len(branches)} origin branch(es)"))
        found += [Problem("tidy", l, fixable=True) for l in lines if l.startswith("FAILED")]
    gone = {l.split(" ", 1)[1] for l in removed}
    busy = []  # kept while in use: the report names them, the owner is never asked
    unlanded = {}  # key -> each unmerged worktree not in use
    stranded = set()  # keys of every unmerged worktree, in use or not, so a running drain's line stays open
    for wt in trees:
        if str(wt.path) in gone:
            continue
        key = f"unlanded:{wt.common.name}:{wt.branch}"
        if not wt.merged and wt.branch:
            stranded.add(key)
        if placement.runs_olivercode(wt.path):
            continue
        if key in stranded:
            unlanded[key] = wt
        if wt.dirty:
            why, owner = "uncommitted changes", True
        elif not wt.merged:
            why, owner = f"commits not on the default branch ({wt.branch or 'detached'})", True
        else:
            why, owner = placement.held_reason(wt), False
        if why:
            stamp, _, age = gitfiles.run(wt.path, "log", "-1", "--format=%ct %cr", timeout=60).stdout.strip().partition(" ")
            if owner:
                kept.setdefault(wt.common.name, []).append((str(wt.path), int(stamp) if stamp.isdigit() else time.time()))
            else:
                busy.append(f"{wt.path} ({why}; last commit {age or 'no commits'})")
    if fix:
        _sync_unlanded(unlanded, stranded)
    if removed:
        freed = storage.readable(sum(sizes.get(l.split(" ", 1)[1], 0) or 0 for l in removed))
        what = f"{len(removed)} merged or landed and clean worktree(s), {freed} freed"
        found.append(Problem("tidy", f"removed {what}", fixable=True, fixed=True, removed=what))
    for name, rows in sorted(kept.items()):  # one line per repo: its count and oldest age
        old = int(time.time() - min(t for _, t in rows)) // 3600
        found.append(Problem("tidy", f"{name}: {len(rows)} unproven worktree(s) hold uncommitted or unlanded work, oldest {old} hours old ({', '.join(p for p, _ in rows[:4])})"))
    if busy:
        found.append(Problem(IN_USE_STEP, f"{len(busy)} worktree(s) stay while in use:\n    " + "\n    ".join(busy)))
    if ps_text is None:
        ps_text = process_table.listing("-axo", health_machine.CLAUDE_PS_FIELDS)
    stray = _stray_processes(ps_text, os.getpid())
    if stray:
        found.append(Problem("tidy", f"{len(stray)} long-running process(es), none stopped:\n    " + "\n    ".join(stray)))
    today = today or datetime.now().strftime("%Y-%m-%d")
    tasks_dir = tasks_dir or claude_dir() / "scheduled-tasks"
    spent = [p.parent.name for p in sorted(tasks_dir.glob("*/SKILL.md")) if (m := ONE_TIME_DATE.search(p.parent.name)) and m.group(1) < today] if tasks_dir.is_dir() else []
    if spent:
        found.append(Problem("tidy", f"{len(spent)} one-time scheduled task(s) are past their date, none deleted: {', '.join(spent)}"))
    return found


def check_memory(before: tuple | None = None, steps: list[Problem] | None = None) -> list[Problem]:
    """Health's memory warnings. With `before`, the pressure read before the fixes, at warning or worse, also what `steps` ended or removed
    and the pressure and swap before and after them."""
    after = health_machine.memory_pressure() if before else None  # read first, so it is the closest to the steps
    found = [Problem("memory", text) for text in health_machine.memory_report()[0]]
    if before and (before[0] or 0) >= health_machine.LOW:
        gone = "; ".join(f"{p.step}: {p.removed}" for p in steps or [] if p.removed)
        found.append(Problem("memory", f"before this run's steps: {health_machine.pressure_text(*before[:2])}. After them: "
                                       f"{health_machine.pressure_text(*after[:2])}. The steps ended or removed: {gone or 'nothing'}. "
                                       "Other work changes these figures too"))
    return found


def close_resolved() -> int:
    """Close each open owner question whose story closed on GitHub, except after-landing steps, which the owner runs after the story closes. Returns how many closed."""
    from lib import owner_queue, settle_stopped
    from lib.story_state import Story, move
    done = 0
    for item in owner_queue.items():
        key = settle_stopped.QUESTION_KEY.fullmatch(str(item.get("key")))
        if (item["status"] == "open" and "After-landing step pending" not in str(item.get("step", ""))
                and key and board_api.epic_state(key[1], int(key[2])) == "closed"):
            done += move(Story(types.SimpleNamespace(slug=key[1]), int(key[2]), "owner-waits"), "closed", "maintenance", text="Closed: the story it waits on is closed")  # shortcut: the move reads only the slug, so no Io is built, upgrade when a move out of owner-waits writes a card
    return done


def check_queues(fix: bool) -> list[Problem]:
    """Closes each owner question whose story closed, once `maintain --fix` runs. It creates no issue."""
    if not fix:
        return []
    try:
        close_resolved()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return [Problem("queues", f"the owner queue was not processed: {error}", fixable=False, unread=True)]
    return []


def check_outsiders(fix: bool) -> list[Problem]:
    """Each warning of `outsiders.warn` is a fixable problem, so the report lists it and queues no owner line. With `fix` it reads OliverCode's
    own board, when that has a backlog config whose repo is the checkout's origin (#982)."""
    from lib import outsiders  # its import puts the backlog scripts on sys.path, for check_board_hygiene
    slugs = []
    with contextlib.suppress(OSError, ValueError, KeyError, SystemExit):  # a config that names another repo's Project is never read (#687)
        if fix and {"projectOwner", "projectNumber"} <= (cfg := local_config.backlog_config(OC_ROOT)).keys():
            import check_board_hygiene  # noqa: PLC0415
            check_board_hygiene.verify_config(cfg, OC_ROOT / "docs" / "backlog-config.json")
            slugs = [f"{cfg['repoOwner']}/{cfg['repoName']}"]
    try:
        return [Problem("outsiders", line, fixable=True, unread=" did not run for " in line or " was not checked: " in line) for line in outsiders.warn(slugs)]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return [Problem("outsiders", f"the outsider check did not run: {error}", fixable=False, unread=True)]


def _backlog_repos(cfg: placement.Config):
    """(repo, board, slug) for each repo whose backlog config names the checkout's origin, once per GitHub repo. A config that cannot be read
    is (repo, the error, None). A user's install leaves its OliverCode checkout out."""
    maintainer = local_config.is_maintainer()
    checked: set[str] = set()
    for repo in [OC_ROOT, *repo_state.fleet_repos(cfg.root), *repo_repair.adopted(cfg)]:
        if not local_config.has_backlog_config(repo) or (not maintainer and intake.engine_checkout(repo)):
            continue
        try:
            board = local_config.backlog_config(repo)
            slug = f"{board['repoOwner']}/{board['repoName']}".lower()
        except Exception as error:  # noqa: BLE001 -- one repo's unreadable config never stops the others
            yield repo, error, None
            continue
        if slug not in checked and slug == agent_loop.origin_of(repo):
            checked.add(slug)
            yield repo, board, slug


def swept_repos(cfg: placement.Config) -> set[Path]:
    """The main checkout of each repo whose closed stories `placement.sweep` clears."""
    return {placement.main_checkout(r) or r.resolve() for r, _, s in _backlog_repos(cfg) if s}


# an open pull request with no update this long is acted on by the daily job
STALE_PULL = timedelta(days=7)


def _idle_story(slug: str, repo: Path, pr: dict, ref: str, fix: bool) -> Problem | None:
    """The problem for an idle pull request OliverCode or a bot opened: a story to land or close it,
    filed with `fix` and commented on the pull request. None when an open story already names it.
    A failed read of the open stories is unread."""
    try:
        opened = intake.open_stories(slug)
    except RuntimeError as error:
        return Problem("pull requests", f"{ref} was not checked for a story: {error}", unread=True)
    named = rf"{re.escape(ref)}(?!\d)"
    if any(re.search(named, f"{s.get('title')} {s.get('body')}") for s in opened.values()):
        return None
    if not fix:
        return Problem("pull requests", f"{ref} would have a story filed to land or close it "
                                        "(run with --fix)", fixable=True)
    body = f"{ref} has had no update for over 7 days: {pr.get('html_url')}\n\n"
    body += "Land it if its commits belong on main, otherwise close it, and say so here."
    fields = {"priority": "P2", "size": "S", **intake.story_card(local_config.backlog_config(repo))}
    title = f"Land or close the idle pull request {ref}"
    number = board_api.file_story(slug, repo, title, body, board_api.gh_api, status="Backlog",
                               fields=fields)
    if not number:
        return Problem("pull requests", f"{ref}: the story to land or close it could not be filed",
                       fixable=True)
    comments = f"repos/{slug}/issues/{pr['number']}/comments"
    note = f"Filed #{number} to land or close this pull request."
    board_api.gh_api(["-X", "POST", comments, "-f", f"body={note}"])
    return Problem("pull requests", f"{ref}: filed #{number} to land or close it",
                   fixable=True, fixed=True)


def check_pull_requests(cfg: placement.Config, fix: bool) -> list[Problem]:
    """Each open pull request with no update for 7 days, of each repo with a backlog config that
    names the checkout's origin. An idle one that OliverCode or a bot opened gets a story to land
    or close it (_idle_story). A person's gets one owner line that recommends. Nothing is merged
    or closed."""
    from lib import outsiders
    now, found = datetime.now(timezone.utc), []
    for repo, board, slug in _backlog_repos(cfg):
        if slug is None:
            found.append(Problem("pull requests",
                                 f"the open pull requests of {repo.name} were not checked: {board}",
                                 unread=True))
            continue
        pulls = outsiders.rest_rows(f"repos/{slug}/pulls?state=open&per_page=100")
        if pulls is None:
            why = "GitHub is held or the read failed"
            found.append(Problem("pull requests", f"the open pull requests of {slug} were not "
                                                  f"checked: {why}", unread=True))
        for pr in pulls or []:
            if now - datetime.fromisoformat(pr["updated_at"].replace("Z", "+00:00")) <= STALE_PULL:
                continue
            ref, who = f"{slug}#{pr['number']}", (pr.get("user") or {}).get("login") or "unknown"
            head = str((pr.get("head") or {}).get("ref", ""))
            if who.endswith("[bot]") or head.startswith("story/"):
                if problem := _idle_story(slug, repo, pr, ref, fix):
                    found.append(problem)
            else:
                verb = "close" if pr.get("draft") else "review"
                reason = f"{ref} by {who} has had no update for over 7 days, so recommend {verb}"
                found.append(Problem("pull requests", f"{reason}: {pr.get('html_url')}"))
    return found


def check_repos(cfg: placement.Config, fix: bool) -> list[Problem]:
    """The daily repair of adopted repos. Without dailyRepoChanges it writes nothing, and each of its lines is a held one that names the setting."""
    if local_config.daily_repo_changes():
        return repo_repair.check(cfg, fix)
    return [Problem(HELD_STEP, f"{p.text.removesuffix(' (run with --fix)')}. {TURN_ON}") for p in repo_repair.check(cfg, False)]


def readme_summary(path) -> str:
    """The first sentence of the README's first plain paragraph, or empty."""
    from lib.cli import first_sentence
    try:
        text = (Path(path) / "README.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    for block in re.split(r"\n\s*\n", text):
        block = " ".join(block.split())
        if block and not block.startswith(("#", "<", "![", "[![", "|", "```", ">", "-", "*")):
            return first_sentence(re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", block))[:350]
    return ""


def check_merge_setting(cfg: placement.Config, fix: bool) -> list[Problem]:
    """With --fix, turn on delete branch after merge for each adopted repo with a GitHub origin that keeps merged branches (#2855),
    and fill an empty repository description from the README (#3584).
    Without it, name each one and write nothing."""
    from lib import board_api, health_standards
    found = []
    for path in repo_repair.adopted(cfg):
        slug = repo_state.origin(path)
        if not slug or "delete-on-merge" in health_standards.contract_exceptions(path):
            continue
        try:
            if board_api.delete_on_merge(*slug.split("/"), apply=fix, description=readme_summary(path) if fix else "") is False:
                said = "turned on delete branch after merge" if fix else "delete branch after merge is off (run with --fix)"
                found.append(Problem("delete-on-merge", f"{slug}: {said}", fixable=True, fixed=fix))
        except ValueError as error:
            found.append(Problem("delete-on-merge", f"{slug} was not checked or changed: {error}", fixable=True, unread=True))
            if gh_budget.refusal("rest"):  # a hold answers every later repo the same way
                break
    return found


def check_epics(cfg: placement.Config, fix: bool) -> list[Problem]:
    """With --fix, close each finished epic (complete_story.close_epics) of each repo with a backlog config and
    each adopted private repo, only where the config names the checkout's origin. A user's install leaves its OliverCode checkout out. It
    returns no problem, since each close and failed check prints its own line and the next run tries again."""
    if not fix:
        return []
    import complete_story  # intake puts the backlog skill's scripts on the path
    for repo, board, slug in _backlog_repos(cfg):
        if slug is None:
            print(f"maintain: the epic check for {repo.name} failed open: {type(board).__name__}: {board}", file=sys.stderr)
            continue
        try:
            complete_story.close_epics(board, repo)
        except Exception as exc:  # noqa: BLE001 -- one repo's epic check never stops the daily repair
            print(f"maintain: the epic check for {repo.name} failed open: {type(exc).__name__}: {exc}", file=sys.stderr)
    return []


def check_readbacks(cfg: placement.Config, fix: bool) -> list[Problem]:
    """With --fix, read back each closed story's Measure whose window has passed (complete_story.readback_due, complete_story.readback)
    of each repo with a backlog config and each adopted private repo, only where the config names the checkout's
    origin. A miss queues one owner item naming the story and its gap; a source that could not be read is reported and tried again the
    next day. It returns no problem, since each post and failed check prints its own line."""
    if not fix:
        return []
    import complete_story  # intake puts the backlog skill's scripts on the path
    from lib import owner_queue
    for repo, board, slug in _backlog_repos(cfg):
        if slug is None:
            print(f"maintain: the measure readback for {repo.name} failed open: {type(board).__name__}: {board}", file=sys.stderr)
            continue
        try:
            due = complete_story.readback_due(slug, board_api.gh_api, board.get("measureCommands", ()))
        except Exception as exc:  # noqa: BLE001 -- one repo's readback never stops the daily repair
            print(f"maintain: the measure readback for {repo.name} failed open: {type(exc).__name__}: {exc}", file=sys.stderr)
            continue
        for number, body in due:
            try:
                state = complete_story.readback(board, number, body, repo, board_api.gh_api)
            except Exception as exc:  # noqa: BLE001 -- one story's failed readback never stops the rest
                print(f"maintain: {slug}#{number} was not read back: {type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            if state == "missed":
                _, _, target, by = complete_story.measure_line(body)
                with contextlib.suppress(ValueError):
                    owner_queue.add("maintain", f"measure missed: {slug}#{number} did not reach its target of {target:g} by {by}",
                                    key=f"measure:{slug}:{number}", decision=None)
    return []


# shortcut: a longer undo counts as failed, upgrade to a limit per record when one needs more
UNDO_SECONDS = 600


def _drop_temporary(record: dict) -> None:
    """Remove `record` from the saved temporary changes. Read again before dropping, since the undo may itself have edited the local file."""
    kept = [r for r in local_config.temporary() if r != record]
    local_config.save_local({"temporary": kept})


def check_temporary(fix: bool) -> list[Problem]:
    """With --fix, runs the undo of each temporary change whose condition is met and drops its
    record. A failed undo keeps the record. An issue closed as not planned keeps the record's fix
    for good: it is dropped with --fix, but never undone, and the report names it as kept."""
    found, today = [], local_config.local_time(time.time(), "%Y-%m-%d")
    for record in local_config.temporary():
        change, undo, until = (str(record.get(key, "")) for key in ("change", "undo", "until"))
        issue = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", until)
        try:
            if issue:
                if int(issue[2]) in intake.open_stories(issue[1]):
                    continue
                if intake.api_json(board_api.gh_api, f"repos/{issue[1]}/issues/{issue[2]}").get("state_reason") == "not_planned":
                    found.append(problem := Problem("temporary", f"{change}: {until} closed as not planned, so {change} is a gap you keep", fixable=True))
                    if fix:
                        _drop_temporary(record)
                        problem.fixed = True
                    continue
            elif str(date.fromisoformat(until)) >= today:
                continue
        except (ValueError, RuntimeError) as error:
            text = f"{change}: its condition {until!r} could not be checked: {error}"
            found.append(Problem("temporary", text, unread=True))
            continue
        text = f"{change}: its condition {until} is met, undo with `{undo}`"
        found.append(problem := Problem("temporary", text, fixable=True))
        if not fix:
            continue
        try:
            ran = subprocess.run(undo, shell=True, cwd=OC_ROOT, stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=UNDO_SECONDS)
            said = " ".join((ran.stderr or ran.stdout).split())[-200:]
            error = f"exit {ran.returncode}: {said}" if ran.returncode else ""
        except subprocess.TimeoutExpired:
            error = f"still running after {UNDO_SECONDS} seconds"
        if error:
            problem.text, problem.fixable = f"{change}: undo `{undo}` failed with {error}", False
            continue
        _drop_temporary(record)
        problem.fixed = True
        problem.text = f"restored {change} with `{undo}`, since {until} was met"
    return found


def suite_record(code: int, out: str) -> dict:
    """The record of one clean-clone run: the commit it tested, its exit code, its test count and the modules that failed.
    The count is the summary line smoke_runner prints last, since a failed module's own `Ran` line comes first."""
    commit = re.search(r"on commit (\w+)", out)
    ran = re.findall(r"Ran (\d+) tests across", out)
    return {"commit": commit.group(1) if commit else "", "exit": code, "tests": int(ran[-1]) if ran else 0,
            "failed": re.findall(r"^--- (.+) ---$", out, re.M), "at": datetime.now(timezone.utc).timestamp()}


SUITE_LIMIT = 3600  # shortcut: one hour for the clean-clone run, so a hung test cannot hold the daily job; upgrade to a per-module limit if a slow module needs more


def run_clean_clone_suite(root: Path) -> dict:
    """Runs scripts/run-tests.sh on root, which tests a fresh clone of its HEAD, so uncommitted edits and this machine's branch names cannot pass it.
    A run past SUITE_LIMIT is stopped with its child processes and recorded as a failure that timed out."""
    proc = subprocess.Popen(["bash", str(root / "scripts" / "run-tests.sh"), str(root)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)  # its own process group, so a kill reaches the tests it started
    try:
        out, err = proc.communicate(timeout=SUITE_LIMIT)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        return dict(suite_record(1, out + err), note=f"the suite timed out after {SUITE_LIMIT // 60} minutes")
    return suite_record(proc.returncode, out + err)


def check_suite(fix: bool, record: Path | None = None, daily: dict | None = None) -> list[Problem]:
    """A maintainer's daily job runs the clean-clone suite once and writes its record for `olivercode health`. A failing run is a problem that
    names its modules. A user's install, whose settings name no engineBranch, runs none of OliverCode's tests. `daily` is given the tested
    commit, the exit code and the test count."""
    if not fix or not local_config.is_maintainer():
        return []
    from lib.health_checks import suite_record_path
    result = run_clean_clone_suite(OC_ROOT)
    if daily is not None:
        daily.update(suite_exit=result["exit"], tests=result["tests"])
        if result["commit"]:  # a clone that failed names none, so the row keeps the checkout's own
            daily["commit"] = result["commit"]
    record = record or suite_record_path()
    saved_state.write(record, result)
    if not result["exit"]:
        return []
    return [Problem("suite", f"the clean-clone suite failed on commit {result['commit'] or 'unknown'}: {', '.join(result['failed']) or result.get('note') or 'no module was named'}")]


def check_engine_failures(fix: bool) -> list[Problem]:
    """A hook crash of the last 24 hours is one owner line. On a maintainer's install, CI that failed on the engine branch with no open story
    carrying its failing line gets one P0 through intake.file_base_story, with that line."""
    if not fix:
        return []
    found = []
    since = failure_log.stamp(time.time() - 86400)
    crashes = [reason for when, _, gate, reason in failure_log.entries() if gate == "hook-crash" and when >= since]
    if crashes:
        found.append(Problem("hook-crash", f"{len(crashes)} guard(s) raised and failed open in the last day, the latest: {intake.public_text(crashes[-1], 300)}", fixable=False))
    if not (local_config.is_maintainer() and local_config.has_backlog_config(OC_ROOT)):
        return found
    cfg = local_config.backlog_config(OC_ROOT)
    slug, gh = f"{cfg['repoOwner']}/{cfg['repoName']}", partial(board_api.gh_api, lane="maintain")
    run = intake.failed_ci_run(slug, gh, agent_loop.default_branch(OC_ROOT))
    jobs = intake.api_json(gh, f"repos/{slug}/actions/runs/{run['id']}/jobs").get("jobs") or [] if run else []
    bad = next((j for j in jobs if j.get("conclusion") == "failure" and j.get("id")), None)
    log = gh([f"repos/{slug}/actions/jobs/{bad['id']}/logs", "--allow-escape-sequences"]) if bad else None
    out = log.stdout if log and log.returncode == 0 else ""
    line = next((x for x in out.splitlines() if re.search(r"\bFAIL|\bAssertionError", x)), "") or (f"CI run {run.get('html_url', '')} failed" if run else "")
    issues = intake.open_issues.fetch(slug) if line else None
    if issues is not None and not intake.covering_base(line, issues):
        number, why = intake.file_base_story(OC_ROOT, line, out, gh, gh, "")
        found.append(Problem("ci", f"filed #{number} for CI failing on the engine branch: {intake.public_text(line, 200)}" if number else f"no story was filed for CI failing on the engine branch: {why}", fixable=False))
    return found


def check_failure_gaps(fix: bool) -> list[Problem]:
    """A gate blocked 3 or more times, latest within 24 hours, is reported with its reason and latest time. It files no story and writes no list. A stale worktree's
    hooks are the hooks step's alone (check_worktree_hooks), so this step does not repeat them. A read that fails is reported."""
    if not fix:
        return []
    try:
        return [Problem("blocker", line, fixable=False) for line in intake.repeated_blockers()]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return [Problem("gaps", f"the failing checks could not be read: {error}", fixable=False, unread=True)]


def run(fix: bool, cfg: placement.Config | None = None, health: bool = True, install=None, health_results=None) -> list[Problem]:
    """Every maintain step. `cfg` and `health=False` are test seams: a given config checks only its repoRoot and skips the machine steps,
    memory and restart, and health=False skips the health step. `command_maintain` passes neither. `install` and `health_results` are
    the launcher's `command_install` and `health_results`: the command modules import this one, so it takes them as arguments."""
    with placement.one_reading():  # the tidy, the hooks step and health read the worktree list once between them
        return _run(fix, cfg, health, install, health_results)


def _run(fix: bool, cfg: placement.Config | None, health: bool, install, health_results) -> list[Problem]:
    fleet = None if cfg is None else []  # a caller's own config checks only its repoRoot, never this machine's private repos
    cfg = cfg or placement.config()
    daily: dict = {}  # what the suite and health found, filled for the daily run-log row
    before = health_machine.memory_pressure() if fix and fleet is None else None
    start = ""
    if fix and fleet is None:
        start = gitfiles.out(OC_ROOT, "rev-parse", "HEAD", timeout=30).strip()
    always = [*check_links(fix, install), *check_worktrees(cfg, fix), *check_branches(cfg, fix),
              *check_stashes(cfg, fix), *check_icloud(cfg, fix), *check_copies(cfg, fix),
              *check_git_sync(cfg, fix), *check_run_folders(fix), *check_hooks_path(cfg, fix),
              *check_tidy(cfg, fix), *check_synced(cfg, fleet), *check_placement(cfg), *check_docs(cfg), *check_dead_weight(cfg, fix), *check_worktree_hooks(cfg)]
    machine = [*check_temporary(fix), *check_repos(cfg, fix), *check_main_checkout(fix),
               *check_merge_setting(cfg, fix), *check_epics(cfg, fix), *check_readbacks(cfg, fix), *check_outsiders(fix),
               *check_pull_requests(cfg, fix), *check_queues(fix), *check_suite(fix, daily=daily),
               *check_failure_gaps(fix), *check_engine_failures(fix), *check_state(fix)] if fleet is None else []
    problems = [*always, *machine]
    problems += check_memory(before, problems) if fleet is None else []
    if fix and fleet is None:
        sync_restart(health_machine.restart_text([p.text for p in problems if p.step == "memory"]))
    if health:  # health names what the steps above already named only once
        seen = {p.text for p in problems}
        problems += [p for p in check_health(health_results, daily, cfg if fix else None) if p.text not in seen]
        if fix:  # the row carries suite fields only where the suite ran, which is a maintainer's install
            agent_loop.append_run_log({"check": "daily", "at": failure_log.stamp(), **daily})
    if start:  # last, so the steps above ran on one version of the code
        problems += check_update(start)
    if fix:
        ran = {*STEPS, *(MACHINE_STEPS if fleet is None else ()), *(("health",) if health else ()), *(("suite",) if "suite_exit" in daily else ()),
               *(("dead weight", "test growth") if datetime.now().day == MONTHLY_DAY else ())}  # asked monthly, so only that day's run can find it gone
        _close_gone(cfg, ran, problems)
    return problems


def _same(step: str) -> str:
    """An owner line's text without each commit age and count of days running, so a day alone makes it no new line."""
    return PASSING.sub("", step)


def _owner_step(p: Problem) -> str:
    """The owner line that asks about a problem: its lines joined into one step, or its first line alone when the queue refuses that text."""
    from lib import owner_queue
    first, *rest = (line.strip() for line in p.text.splitlines())
    head = f"maintain {p.step}: {first}"
    joined = f"{head} {'; '.join(rest)}" if rest else head
    return head if owner_queue.holds_secret(joined) else joined


def _hooks_step(problems: list[Problem]) -> str:
    """The one owner line for every worktree whose commit hooks predate origin/main, naming each and the fix, so the owner answers once.
    "" when none differs or the read failed."""
    places = [p.text.partition(" runs commit hooks")[0] for p in problems if p.step == "hooks" and not p.unread]
    if not places:
        return ""
    base = f"origin/{agent_loop.default_branch(OC_ROOT)}"
    return (f"maintain hooks: {len(places)} worktree(s) run commit hooks older than {base}: "
            f"{', '.join(places)}. Rebase each with `git -C \"<path>\" rebase {base}`, "
            "then run `olivercode worktree fix \"<path>\"` on each")


def _folded_step(problems: list[Problem]) -> list[str]:
    """The owner lines that fold many findings into one text that stays the same as the set changes: the hooks line, and one line for every loose
    file, which only `olivercode place` lists and the owner moves."""
    loose = any(_is_loose(p) for p in problems)
    return [line for line in (_hooks_step(problems), LOOSE_STEP if loose else "") if line]


def _is_loose(p: Problem) -> bool:
    return p.step == "placement" and p.text.startswith("loose out of place:")


LOOSE_STEP = "maintain placement: loose files sit outside the repo root, so list them with `olivercode place`. Fix: `olivercode place`"
RESTART_STEP = "maintain restart:"
DECISION = {"pull requests": "public change", "dead weight": "deleting"}  # the steps whose answer is an owner decision, by name; every other step is logged only
OWN_CODE_STEPS = ("docs", "dead weight")  # steps whose advice edits the repo a line names
USER_ADVICE = "run `olivercode update`, and if the line stays, run `olivercode gap`, since a user's install never edits OliverCode"
# By the step an owner line names. An autonomous run answers with these, so none deletes.
RECOMMEND = {
    "pull requests": "merge it if its checks pass and you want it, else close it, as it only ages",
    "docs": "update the document to match the code, since the code is what runs",
    "dead weight": "archive them, since an archive can be undone and a delete cannot",
    "setup": "commit or stash the edits, then the next daily run files the repair; delete a branch only once you have read it",
    "hooks": "rebase each named worktree, since that alone refreshes its hooks",
    "sync-hooks": "commit or stash the edit, then the next update syncs and commits the hooks; update never discards it",
}


def sync_restart(text: str) -> None:
    """Log the line that says a restart is required, when `text` is not empty. The caller says it once, so a second reading logs none (#2157)."""
    if text:
        failure_log.record("owner-queue", f"{RESTART_STEP} {text}")


def _sync_unlanded(idle: dict[str, placement.Worktree], held: set[str]) -> None:
    """Send the card of each open story whose unmerged branch nothing uses back to Ready once, so a drain resumes the branch through every landing check.
    A branch already retried, one with no open story and one whose story has an open owner question stay as they are: the tidy report names them and no owner line is queued.
    HELD is every unmerged branch's key, in use or not, so a retry's record outlives a running drain. Closes the lines an older run queued."""
    from lib import owner_queue
    import batch_project  # noqa: PLC0415 -- it loads modules that import this one
    record = saved_state.path("unlanded-retried.json")
    tried = saved_state.read(record)
    asked = {str(i.get("key", "")).rpartition(":")[2] for i in owner_queue.open_items()}  # each open question ends in its story's slug#N
    for key, wt in idle.items():
        story = placement.STORY_BRANCH.fullmatch(wt.branch or "")
        slug = repo_state.origin(wt.common, timeout=30)
        tag = f"{slug}#{story[1]}" if story and slug else ""
        if not tag or tag in tried or tag in asked or placement._claimed(story[1]) or board_api.epic_state(slug, int(story[1])) != "open":
            continue
        try:
            cfg = local_config.backlog_config(wt.common)
        except (OSError, ValueError, KeyError):
            continue
        batch_project.with_queue(lambda q, cfg=cfg, n=int(story[1]): (None, q + [{"cfg": cfg, "issues": [{"number": n, "fields": {"status": "Ready"}}]}]))
        tried[tag] = key
    saved_state.write(record, {t: k for t, k in tried.items() if k in held})
    for item in owner_queue.open_items():
        if str(item.get("key", "")).startswith("unlanded:"):
            owner_queue.close(item["id"], GONE_REASON)


def _queue_decision(step: str) -> None:
    """Queue a problem only the owner can settle, once: not while a line with its text is open, nor while the latest such line holds an answer
    and no run has stopped reporting it."""
    from lib import owner_queue
    same = [i for i in owner_queue.items() if _same(str(i.get("step", ""))) == _same(step)]
    if any(i["status"] == "open" for i in same) or (same and same[-1].get("answer") and not same[-1].get("gone")):
        return
    with contextlib.suppress(ValueError):  # a first line the queue refuses too stays in the report alone
        owner_queue.add("maintain", step, extra={"recommend": _advice(step)}, decision=DECISION.get(_step_name(step)))


def _step_name(step: str) -> str:
    return step.removeprefix("maintain ").partition(":")[0]


def _advice(step: str) -> str:
    """What to do about an owner line: its step's RECOMMEND text, or the fix its own text names."""
    from lib import owner_queue
    name = _step_name(step)
    advice = RECOMMEND.get(name, NO_ADVICE)
    if fix := owner_queue._FIX.search(step):
        advice = f"do what its Fix says, {fix[1]}, since the check that found it names it"
    elif "fail the hooks requirement" in step:
        advice = "run each named command, since each is the fix its check names"
    # shortcut: the repo is matched by its checkout's folder name, when to upgrade: a line that carries the repo's path
    if name in OWN_CODE_STEPS and step.partition(": ")[2].startswith(f"{OC_ROOT.name}:") and not local_config.is_maintainer():
        advice = USER_ADVICE
    return advice


def _close_gone(cfg: placement.Config, ran: set[str], problems: list[Problem]) -> None:
    """Close each open owner line of a step in `ran` whose text no problem carries, and record that on an answered one. A step that reports a
    failed read keeps its lines, and so does every step when the repo root cannot be listed."""
    from lib import owner_queue
    try:
        os.listdir(cfg.root)
    except OSError:
        return
    read = tuple(f"maintain {step}:" for step in ran - {p.step for p in problems if p.unread})
    carried = {_same(_owner_step(p)) for p in problems if p.step not in KEEP_ONLY | {"hooks"} and not _is_loose(p)}
    carried.update(_same(line) for line in _folded_step(problems))  # each folded line stays while any finding it holds does
    for item in owner_queue.items():
        step = str(item.get("step", ""))
        if item.get("session") != "maintain" or not step.startswith(read) or _same(step) in carried:
            continue
        if item["status"] == "open":
            owner_queue.close(item["id"], GONE_REASON)
        elif item.get("answer") and not item.get("gone"):
            owner_queue.mark_gone(item["id"])


def report(problems: list[Problem], fix: bool) -> int:
    """Log every step to maintenance.log and print only each owner decision with its recommendation, so a run that needs nothing prints nothing."""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [f"OliverCode maintain {stamp} ({'fixing' if fix else 'checking only'})",
             f"  interpreter: {sys.executable} ({sys.version_info[0]}.{sys.version_info[1]})"]
    left, asked = 0, []
    for p in problems:
        if p.fixed:
            state = "FIXED"
        elif p.fixable and not fix:
            state = "FIXABLE (run with --fix)"
        elif p.step in REPORT_ONLY or p.unread or p.step in KEEP_ONLY:  # no owner decision settles a repeat gate block, low memory, a read that did not happen, or a leftover that is only kept
            state = "REPORTED"
        else:
            state = "NEEDS A DECISION" if not p.fixable else "NOT FIXED"
        lines.append(f"  [{state}] {p.step}: {p.text}")
        if state == "NEEDS A DECISION" and p.step != "hooks" and not _is_loose(p):  # the hooks and loose-file steps ask once for all, below
            asked.append(_owner_step(p))
            _queue_decision(asked[-1])
        if not p.fixed and p.step not in UNCOUNTED:
            left += 1
            failure_log.record("maintain", f"{p.step}: {p.text}", "machine")
    for line in _folded_step(problems):
        asked.append(line)
        _queue_decision(line)
    if not problems:
        lines.append("  [OK] nothing to repair")
    text = "\n".join(lines)
    for step in asked:
        print(f"{step}. Recommend: {_advice(step)}")
    log = saved_state.path("maintenance.log")
    failure_log.append_private(log, text + "\n")
    failure_log.trim(log)
    return 1 if left else 0


def plist() -> dict:
    return launchd.job(LABEL, ["maintain", "--fix"], "maintain.out", StartCalendarInterval={"Hour": 6, "Minute": 30})


def schedule(on: bool) -> int:
    return launchd.schedule(on, LABEL, plist, "daily maintenance job",
                            "`olivercode maintain --fix` runs daily at 06:30. Remove it with `olivercode maintain --unschedule`.")


def command_maintain(argv: list[str], install, health_results) -> int:
    if argv == ["--schedule"]:
        return schedule(True)
    if argv == ["--unschedule"]:
        return schedule(False)
    if argv not in ([], ["--fix"]):
        print("Usage: olivercode maintain [--fix | --schedule | --unschedule]")
        return 1
    fix = argv == ["--fix"]
    return report(run(fix, install=install, health_results=health_results), fix)
