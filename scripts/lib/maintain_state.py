"""The state and temp sweep of `olivercode maintain`: free locks, dead job outputs, old markers and long logs in the OliverCode home,
crashed run folders, old test leftovers in the temp folders and stray files in the worktrees and work folders. `clear_leftovers` runs the removals for a drain (#1712)."""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import shutil
import signal
import stat
import sys
import time
from pathlib import Path

from lib import agent_loop, failure_log, gitfiles, launchd, open_issues, owner_queue, placement, process_table, run_scope, saved_state, storage
from lib import repo_state
from lib.claude_settings import MEMORY_DIR
from lib.local_config import OC_ROOT
from lib.repo_state import Problem
from lib.storage import names, remove_temp, sweep, unchanged_since


def _gone(paths: list[Path], what: str) -> tuple[list[Path], str]:
    """The `paths` that still exist, and "N what: names" for the rest, or "" when none are gone. One pass tells a caller
    both whether its removal fully took (no path left) and what to report."""
    left, gone = [], []
    for p in paths:
        (left if os.path.lexists(p) else gone).append(p)
    return left, (f"{len(gone)} {what}: {names(gone)}" if gone else "")


STATE_STEP = "state"
RUN_STEP = "run folders"
TEMP_SWEEP_STEP = "temp sweep"
OLD_SECONDS = 3 * 86400  # nothing under a temp entry changed for this long before a sweep removes it
LEFTOVER_NAME = re.compile(r"olivercode-(?:[a-z]+-)+[a-z0-9_]{8}")  # 8 characters as tempfile draws them
OUTPUT_SUFFIXES = (".out", ".log", ".txt")
UNREAD_STATE = ("owner-shown-*", "status-digest.md")  # root-level files no code reads: old markers from before status_hint moved them to marks/, and the digest a retired status command wrote
MARK_DAYS = 30
STATE_FILE_CHARS = 8000  # the work-state file a chat re-reads stays under this
PREFIX = "com.olivercode."
SUMMARY_AFTER_SECONDS = 30 * 86400  # a run-log backup this old has its days saved and is removed
LOG_QUIET_SECONDS = 3600  # a log written more recently than this may have a live writer, so it waits for a quieter run
STRAY_FILE = re.compile(r"out-.*")
STRAY_FOLDER = re.compile(r"scratch-.*")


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


ARCHIVE_DAYS = 30  # archived work states older than this are removed with --fix


def cap_work_state(fix: bool, root: Path) -> list[Problem]:
    """state/current_state.md over STATE_FILE_CHARS characters moves its oldest `## ` sections, which are the first ones, whole to
    state/archive/current_state-<date>.md until it fits. The newest section stays however large. Nothing is dropped, and the problem says what moved and where.
    With `fix`, archive files last written over ARCHIVE_DAYS days ago are removed."""
    path = root / MEMORY_DIR / "state" / "current_state.md"
    if fix:
        cutoff = time.time() - ARCHIVE_DAYS * 86400
        for old in (path.parent / "archive").glob("current_state-*.md"):
            with contextlib.suppress(OSError):
                if old.stat().st_mtime < cutoff:
                    old.unlink()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    if len(text) <= STATE_FILE_CHARS:
        return []
    head, *sections = re.split(r"(?m)^(?=## )", text)
    keep = len(sections)
    size = len(text)
    moved = 0
    while moved < keep - 1 and size > STATE_FILE_CHARS:
        size -= len(sections[moved])
        moved += 1
    if not moved:
        return [Problem(STATE_STEP, f"{path} holds {len(text)} characters over {STATE_FILE_CHARS} in one section, so nothing can move")]
    where = path.parent / "archive" / f"current_state-{time.strftime('%Y-%m-%d')}.md"
    text_moved = f"{moved} oldest section(s) of {path.name} ({len(text) - size} characters) to {where}"
    problem = Problem(STATE_STEP, f"{path} holds {len(text)} characters, over {STATE_FILE_CHARS}", fixable=True)
    if fix:
        where.parent.mkdir(exist_ok=True)
        with where.open("a", encoding="utf-8") as out:  # written and flushed before the file shrinks
            out.write("".join(sections[:moved]))
        path.write_text(head + "".join(sections[moved:]), encoding="utf-8")
        problem.fixed, problem.removed = True, f"moved {text_moved}"
    return [problem]


def _size_mtime(path: Path) -> tuple[int, float]:
    """The size and mtime of a log, or an empty log written now when it was deleted since the listing."""
    try:
        info = path.stat()
    except OSError:
        return 0, time.time()
    return info.st_size, info.st_mtime


def cut_log(path: Path, cap: int) -> None:
    """Keep the newest whole lines of a log within `cap` bytes. The file is rewritten in place, so a
    process that holds it open keeps its handle. The cut lines move to the home's backups folder."""
    data = path.read_bytes()
    start = max(len(data) - cap, 0)
    if start and data[start - 1:start] != b"\n":  # the window starts mid-line, so that line is cut too
        newline = data.find(b"\n", start)
        start = len(data) if newline < 0 else newline + 1
    if start:
        failure_log.cut(path, data[start:], data[:start], in_place=True, folder=failure_log.home_path() / "backups")


def _summarize_backups(fix: bool, home: Path) -> list[Problem]:
    """The run-log backups older than 30 days: with `fix` each day their rows hold is saved to report-days.json and read back, and the files are removed only once every day is.
    A day that cannot be saved keeps them all and is reported."""
    from lib import figures, report_days  # lazy: report_days imports modules that import this one
    every = sorted((home / "backups").glob("run-log.jsonl.*"))
    cutoff = time.time() - SUMMARY_AFTER_SECONDS
    old = [p for p in every if p.stat().st_mtime < cutoff]
    if not old:
        return []
    what = f"{len(old)} run-log backup(s) older than 30 days"
    if not fix:
        return [Problem(STATE_STEP, f"{what}: {names(old)}", fixable=True)]

    def rows_of(paths):
        return list(agent_loop.json_objects(
            [line for p in paths for line in p.read_text(errors="replace").splitlines()]))

    try:
        rows = rows_of([p for p in (*every, home / "run-log.jsonl.1", home / "run-log.jsonl") if p.is_file()])
        days = sorted({figures.day(figures.epoch(r["at"])) for r in rows_of(old) if figures.epoch(r.get("at"))})
        totals = report_days.usage_totals(days, [r for r in rows if "check" not in r])
        for day in days:
            saved = report_days.save_day(day, rows, totals[day])
            if saved_state.read(report_days.path()).get(day) != saved:
                raise OSError(f"{report_days.path()} does not read back {day}")
        for path in old:
            path.unlink()
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return [Problem(STATE_STEP, f"{what} could not be saved by day, so they are kept: {exc}", fixable=True)]
    removed = ", ".join(p.name for p in old)
    text = f"saved {len(days)} day(s) ({', '.join(days)}) and removed {removed}"
    return [Problem(STATE_STEP, text, fixable=True, fixed=True, removed=text)]


def check_state(fix: bool, home: Path | None = None, limits: dict | None = None) -> list[Problem]:
    """The OliverCode home keeps only what is live: it reports each lock file no process holds, each output file of a removed job and each log over `stateLogBytes` in docs/LIMITS.json, and with --fix removes the locks and outputs and cuts the logs.
    A lock a live process holds is never touched, and a run that passes no `home` (the real daily run) also sweeps the temp folders, prunes what runs leave, clears the chosen tool caches and reports folder sizes."""
    from lib.limits import state_limits
    real = home is None
    home = home or failure_log.home()
    limits = state_limits() if limits is None else limits
    found = []
    locks = [p for p in sorted(home.glob("*.lock")) if _free_lock(p, remove=fix)]
    if locks:
        left, removed = _gone(locks, "lock file(s)")
        found.append(Problem(STATE_STEP, f"{len(locks)} lock file(s) that no process holds: {names(locks)}", fixable=True,
                             fixed=fix and not left, removed=removed))
    dead = [home / name for name in sorted({label[len(PREFIX):] + s for label in launchd.REMOVED_JOBS for s in OUTPUT_SUFFIXES}) if (home / name).is_file()]  # what a removed job wrote
    unread = sorted({q for pattern in UNREAD_STATE for q in home.glob(pattern)})
    old = [p for p in (home / "marks").glob("*") if time.time() - p.stat().st_mtime > MARK_DAYS * 86400]  # status_hint's markers, one per chat and handed-back item
    kinds = [  # (paths, problem text, removed text, whether a folder is removed as a tree)
        (dead, f"{len(dead)} output file(s) of removed jobs: {names(dead)}", "output file(s) of removed jobs", False),
        (unread, f"{len(unread)} file(s) no code reads: {', '.join(p.name for p in unread)}", "file(s) no code reads", True),
        (old, f"{len(old)} marker(s) in marks older than {MARK_DAYS} days", "old marker(s)", False),
    ]
    for paths, text, what, tree in kinds:
        if not paths:
            continue
        if fix:
            for path in paths:
                shutil.rmtree(path) if tree and path.is_dir() and not path.is_symlink() else path.unlink(missing_ok=True)
        left, removed = _gone(paths, what)
        found.append(Problem(STATE_STEP, text, fixable=True, fixed=fix and not left, removed=removed))
    logs = sorted(p for p in home.iterdir() if p.suffix in (".log", ".out") and p.is_file()) if home.is_dir() else []
    quiet = [p for p in logs if time.time() - _size_mtime(p)[1] >= LOG_QUIET_SECONDS]  # a log still being written is cut by a later run
    caps = {p: saved_state.size_cap(p, limits) for p in quiet}  # each log's own cap, from its FILES row
    big = [p for p in quiet if caps[p] and _size_mtime(p)[0] > caps[p] and p not in dead]
    if big:
        if fix:
            for path in big:
                cut_log(path, caps[path])
        cut = [p for p in big if _size_mtime(p)[0] <= caps[p]]
        found.append(Problem(STATE_STEP, f"{len(big)} log(s) over {limits['stateLogBytes']} bytes: {names(big)}", fixable=True, fixed=fix and cut == big,
                             removed=f"the oldest lines of {len(cut)} log(s): {names(cut)}" if cut else ""))
    found += _summarize_backups(fix, home)
    if real:
        found += sweep_test_leftovers(fix, [run_scope.user_temp(), run_scope.BASE])
        cfg = placement.config()
        found += cap_work_state(fix, OC_ROOT)
        if fix and (dropped := owner_queue.compact()):
            text = f"{dropped} owner queue line(s) of closed questions dropped"
            found.append(Problem(STATE_STEP, text, fixable=True, fixed=True, removed=text))
        fleet = repo_state.fleet_repos(cfg.root)
        if stuck := process_table.old_status_requests():  # OliverCode's own read-only requests, never another program
            if fix:
                for pid in stuck:
                    with contextlib.suppress(OSError):
                        os.kill(pid, signal.SIGTERM)
            text = f"{len(stuck)} OliverCode status request(s) older than {process_table.STATUS_SECONDS // 60} minutes"
            found.append(Problem(STATE_STEP, text, fixable=True, fixed=fix, removed=f"{text} stopped" if fix else ""))
        found += [*storage.prune(fix, home / "land", cfg.worktrees, fleet),
                  *storage.clear_tool_caches(fix), *storage.sizes(cfg.root, fix, fleet)]  # sizes last
    return found


def check_run_folders(fix: bool, base: str | None = None) -> list[Problem]:
    """A run folder whose runner is gone was left by a crash, and no process holds it. With --fix each is removed and counted. A folder whose
    runner is alive is never touched, and this step removes nothing else."""
    dead = run_scope.leftovers(base)
    if not dead:
        return []
    if not fix:
        return [Problem(RUN_STEP, f"{len(dead)} run folder(s) left by a crashed run: {names(dead)}", fixable=True)]
    for path in dead:
        run_scope.remove(path)
    left, removed = _gone(dead, "run folder(s) left by a crashed run")
    if not left:
        return [Problem(RUN_STEP, f"{len(dead)} run folder(s) left by a crashed run removed: {names(dead)}", fixable=True, fixed=True, removed=removed)]
    return [Problem(RUN_STEP, f"{len(left)} run folder(s) left by a crashed run could not be removed: {names(left)}", fixable=True, removed=removed)]


def _is_old(path: Path, name: re.Pattern, folders_only: bool) -> bool:
    """True when `path` has the whole `name` form, belongs to this user, is no link (and is a folder when `folders_only`) and is unchanged for OLD_SECONDS."""
    try:
        info = path.lstat()
    except OSError:
        return False
    kind = stat.S_ISDIR(info.st_mode) if folders_only else not stat.S_ISLNK(info.st_mode)
    return bool(name.fullmatch(path.name)) and kind and info.st_uid == os.getuid() and unchanged_since(path, time.time() - OLD_SECONDS)


def sweep_test_leftovers(fix: bool, folders: list[str]) -> list[Problem]:
    """Each file or folder in `folders` that a test of OliverCode left: this user's, named olivercode-, words and 8 random characters, unchanged
    for 3 days and held by no process. With --fix each is removed and counted."""
    return sweep(fix, folders, "old test leftover(s)", lambda path: _is_old(path, LEFTOVER_NAME, False), remove_temp, TEMP_SWEEP_STEP)


def _newest(path: Path) -> float:
    """The latest mtime of `path` and every file under it."""
    latest = _size_mtime(path)[1]
    for root, _, files in os.walk(path):
        latest = max([latest, *(_size_mtime(Path(root, f))[1] for f in files)])
    return latest


def _over_cap(work: Path, expired) -> set[Path]:
    """The oldest entries of the work folder, bar those `expired` removes, to remove until what stays holds no more entries or bytes than
    workEntries and workBytes in docs/LIMITS.json. A cap the file lacks is off. An entry's age is the newest file under it."""
    from lib.limits import read_limits
    cap = read_limits(OC_ROOT)
    kept = sorted((p for p in work.iterdir() if not expired(p)), key=_newest) if work.is_dir() else []
    sizes = {p: storage.measure(p) or 0 for p in kept}
    entries, total, cut = len(kept), sum(sizes.values()), set()
    for path in kept:
        if entries <= (cap.get("workEntries") or entries) and total <= (cap.get("workBytes") or total):
            break
        cut.add(path)
        entries, total = entries - 1, total - sizes[path]
    return cut


def stray_worktree_files(cfg: placement.Config, fix: bool) -> list[Problem]:
    """Each plain file named out-* and each folder named scratch-* in the worktrees folder that nothing changed for 3 days, and each entry of the work folder (workRoot) unchanged for 14 days, then the oldest of the rest while it holds more than the workEntries or workBytes cap.
    With --fix each is removed and named, a work entry to the Trash (~/.local/share/Trash/files off macOS)."""
    work = Path(os.path.realpath(placement.work_dir()))

    def expired(path: Path) -> bool:
        return unchanged_since(path, time.time() - saved_state.FILES["work/*"].age)
    cut = _over_cap(work, expired)

    def ours(path: Path) -> bool:
        if path.parent == work:
            return path in cut or expired(path)
        return _is_old(path, STRAY_FOLDER, True) or (path.is_file() and _is_old(path, STRAY_FILE, False))

    def remove(path: Path) -> None:
        if (path / ".git").exists():
            placement.remove_checkout(path)  # saves its changes first and keeps it when it cannot
        elif path.parent == work:
            storage.trash(path, Path.home() / (".Trash" if sys.platform == "darwin" else ".local/share/Trash/files"))
        else:
            remove_temp(path)
    return sweep(fix, [cfg.worktrees, work], "stray file(s) or folder(s) in the worktrees or work folder", ours, remove, TEMP_SWEEP_STEP)


def check_plans(cfg: placement.Config, fix: bool) -> list[Problem]:
    """Each plan in a fleet repo's docs/plans that names stories (#N) and no open one is finished: it is named, and with --fix one story per plan files its removal, unless an open story already has that title.
    shortcut: a #N is read as a story whether or not it is one, upgrade when a plan lists its steps' stories."""
    from lib.board_api import epic_of, file_story, gh_api
    from lib.local_config import has_backlog_config
    found, asked = [], {}
    for repo in repo_state.fleet_repos(cfg.root):
        slug = repo_state.origin(repo, timeout=30)
        ref = f"origin/{gitfiles.default_branch(repo)}"
        plans = sorted(gitfiles.out(repo, "ls-tree", "--name-only", f"{ref}:docs/plans/").split()) if slug else []
        rows = open_issues.fetch(slug) if plans and slug and has_backlog_config(repo) else None
        for name in plans if rows is not None else []:
            body = gitfiles.out(repo, "show", f"{ref}:docs/plans/{name}")
            numbers = {int(n) for n in re.findall(r"#(\d+)\b", body)}
            stages = re.split(r"^#+[ \t]*(?:Stage|Step)\b", body, flags=re.M | re.I)[1:]
            if not numbers or numbers & {r["number"] for r in rows} or not all(re.search(r"#\d+\b", st) for st in stages):
                continue
            title = f"Delete the finished plan {name}"
            text = f"{repo.name}: docs/plans/{name} names only closed stories ({', '.join(f'#{n}' for n in sorted(numbers))}), so it can go"
            epic = epic_of(repo, OC_ROOT, gh_api, asked=asked) if fix and title not in {r["title"] for r in rows} else None
            if epic and epic[2] in ("open", "closed") and (n := file_story(epic[0], repo, title, _plan_story(name, epic[1]), gh_api)):
                text += f"; filed story #{n} to delete it"
            found.append(Problem("plans", text, fixable=False))
    return found


def _plan_story(name: str, epic: int) -> str:
    path = f"docs/plans/{name}"
    return (f"**As the owner**, I want {name} deleted, so that a finished plan leaves no stale file behind.\n\n```gherkin\nFeature: A finished plan goes\n"
            f"  Scenario: The plan is deleted\n    Given {path} names only closed stories\n    When this story is built\n"
            f"    Then `test ! -e {path}` passes\n```\n\nExisting coverage checked: {path} on the landing branch names only closed stories, and no open story deletes it. Second opinion skipped: the change deletes one finished document.\n"
            f"Change: edit {path}, delete the file\nTests: none, because a deleted document has no behavior\nFiles area: {path}\n\n"
            f"Home: Daily maintenance and upkeep, scripts/lib/maintain_state.py\nFit: removes one finished document; no code.\nRepeatable: yes, for every finished plan.\n"
            f"Left out: deleting the plan's stories, because they are already closed.\n\nEpic: #{epic}\nBlocked by: none.\nPriority: P2. Size: XS. Work type: Story.\n")


def clear_leftovers() -> list[Problem]:
    """The removals daily `maintain --fix` makes of run folders, temp leftovers, land logs and base worktrees, under the same rules, for a drain
    to run (#1712)."""
    return [*sweep_test_leftovers(True, [run_scope.user_temp(), run_scope.BASE]),
            *check_run_folders(True), *storage.prune(True, failure_log.home() / "land", placement.config().worktrees)]
