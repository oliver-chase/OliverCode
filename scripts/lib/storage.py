"""What OliverCode's runs leave on the disk, for the daily `maintain --fix` (#1671) and a drain (#1712).

`prune` removes old land logs and base worktrees a drain left behind, `sizes` reports the other
large folders and removes none of them, bar the replaced and old backups in the OliverCode home, and
`clear_tool_caches` runs a tool's own cleanup for each tool the user named in `clearToolCaches`, over CACHE_BYTES or under DISK_FLOOR (#2153). maintain_state.check_state calls all three, and a drain
calls maintain_state.clear_leftovers, which clears no tool cache. `sweep` and `Problem` serve maintain too, which imports this module.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from lib import failure_log, gitfiles, local_config, placement, run_scope, process_table

STORAGE_STEP = "storage"  # every line of storage's that gives a size, or why no cache was cleared: counted as no failure, like TEMP_STEP
LEFT_STEP = "run leftovers"
CACHE_STEP = "tool cache"
BACKUP_STEP = "backups"
LOG_SECONDS = 14 * 86400  # a land log or a backup is unchanged this long before it is removed
BASE_SECONDS = 3 * 86400  # and a base worktree this long
STATE_SECONDS = 30 * 86400  # a restore, audit session or audit run folder is unchanged this long before it is removed
# land-REPO-STORY.log, and landSTORY.log. Its .lock goes with it unless a land holds it.
LAND_LOG = re.compile(r"land(-.+-)?\d+\.log")
# the other files lands and drains leave in the land folder: locks, handovers and lead outputs
LAND_LEFT = re.compile(r"land(-.+-)?\d+\.lock|(handover|lead|out|rerun)[\w-]*\.(md|out|txt)")
# `name.<stamp>` in the backups folder is one copy of the file `name`
ROLLED = re.compile(r"(.+?\.(?:log|json|jsonl))\.\d[\d-]*\D*")
CUT_BACKUP = re.compile(r".+\.\d{15,}")  # the lines a log cut, named by failure_log.cut with nanoseconds: each holds lines no other copy has
BASE_NAME = re.compile(r"(.+)-base-[a-z0-9_]{8}")  # the name drain_io gives its base worktree: 8 characters as tempfile draws them
CACHE_BYTES = 2 * 1024 ** 3  # a chosen tool cache over this is cleared
DISK_FLOOR = 10 * 1024 ** 3  # free bytes on the worktrees' disk under which a drain starts no builder, and a chosen cache is cleared whatever its size (#2153)
REPO_LOG_BYTES = 1024 ** 2  # a git-ignored log with no retention keeps its last 1 MB
CLEAN_SECONDS = 900
CLEANUPS = {"npm": ["npm", "cache", "clean", "--force"], "pip": ["python3", "-m", "pip", "cache", "purge"], "brew": ["brew", "cleanup"]}


@dataclass
class Problem:
    step: str
    text: str
    fixable: bool = False
    fixed: bool = False
    removed: str = ""  # what the step ended or removed, also when that fixed only part of the problem
    unread: bool = False  # the step could not read what it judges, so no owner line of it is closed
    level: str = "FAIL"  # health: FAIL, WARN, OK, INFO or EXCEPTION. The text is the cause, with no repo name in it
    repo: str = ""  # health: the repo the cause is found in
    path: str = ""  # health: that repo's folder, which `fix` names
    fix: str = ""  # health: what to run


def names(paths: list[Path]) -> str:
    return ", ".join(p.name for p in paths[:4]) + (" and more" if len(paths) > 4 else "")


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
        text = why or (f"{len(old)} {what}{size(old)}: {names(old)}" if old else "")
        return [Problem(step, text, fixable=True)] if text else []
    left = [p for p in tried if os.path.lexists(p)]
    gone = [p for p in tried if p not in left]
    removed = f"{len(gone)} {what}: {names(gone)}" if gone else ""
    problems = [Problem(step, f"{len(gone)} {what} removed: {names(gone)}", fixable=True, fixed=True, removed=removed)] if gone else []
    if left:
        problems.append(Problem(step, f"{len(left)} {what} could not be removed: {names(left)}", fixable=True))
    if why:
        problems.append(Problem(step, why, fixable=True))
    return problems


def remove_temp(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        run_scope.remove(path)
    else:
        path.unlink()



def _size(paths: list[Path]) -> int | None:
    """The bytes of the files at and under `paths`, links counted as themselves and never followed. None when a part cannot be read."""
    parts, total = [str(p) for p in paths], 0
    while parts:
        part = parts.pop()
        try:
            info = os.lstat(part)
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(part) as entries:
                    parts += [entry.path for entry in entries]
            else:
                total += info.st_size
        except FileNotFoundError:
            continue  # removed while the folder was read
        except OSError:
            return None
    return total


def measure(folder: Path) -> int | None:
    """The bytes under `folder`, or None, which reads unknown, when it cannot be read in full. A link is not followed, so it is unknown too."""
    return None if folder.is_symlink() else _size([folder])


def readable(size: int | None) -> str:
    if size is None:
        return "unknown"
    for unit, scale in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if size >= scale:
            return f"{size / scale:.1f} {unit}"
    return f"{size} B"


def free_bytes() -> int | None:
    """The free bytes on the disk that holds the repo's worktrees, or None when it cannot be read."""
    folder = placement.config().worktrees
    try:  # before the first worktree the folder is missing, so its nearest parent names the disk
        return shutil.disk_usage(next((p for p in (folder, *folder.parents) if p.exists()), folder)).free
    except OSError:
        return None


def _old_land_log(path: Path, form: re.Pattern = LAND_LOG) -> bool:
    try:
        regular = stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False
    named = regular and bool(form.fullmatch(path.name))
    return named and unchanged_since(path, time.time() - LOG_SECONDS)


def _old_base_worktree(path: Path) -> bool:
    """True when `path` is a detached worktree named for its repo, clean by placement's rule, on a commit an origin branch holds and unchanged for
    BASE_SECONDS. Anything git cannot say keeps it."""
    named = BASE_NAME.fullmatch(path.name)
    if not named or path.is_symlink() or not placement.is_worktree(path):
        return False
    owner = placement.main_checkout(path)
    if owner is None or owner.name != named[1]:
        return False
    branch = gitfiles.run(path, "branch", "--show-current", timeout=30)
    if branch.returncode or branch.stdout.strip() or placement.uncommitted(path) is not False:
        return False
    holds = gitfiles.run(path, "for-each-ref", "--contains", "HEAD", "refs/remotes/origin", timeout=60)
    if holds.returncode or not holds.stdout.strip():
        return False
    return unchanged_since(path, time.time() - BASE_SECONDS)  # the age is read last, closest to the removal


def _remove_worktree(path: Path) -> None:
    owner = placement.main_checkout(path)
    if owner:
        gitfiles.run(owner, "worktree", "remove", str(path), timeout=120)  # no --force, so git keeps one that changed since it was judged


def _remove_land_log(path: Path) -> None:
    """Remove a land log, and its lock file under flock, so a lock a land holds stays.
    shortcut: a land that opened the lock just before the unlink locks a removed file,
    check the inode in cmd_land._claim if two lands of a story ever run."""
    path.unlink()
    lock = path.with_suffix(".lock")
    try:
        with open(lock, "r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock.unlink()
    except OSError:
        pass


def _listed(repo: Path, *args: str) -> list[str]:
    """The NUL-separated paths git lists in `repo`. A failed listing raises OSError."""
    ran = gitfiles.run(repo, *args, timeout=300)
    if ran.returncode:
        raise OSError(ran.stderr.strip() or "git ls-files failed")
    return [t for t in ran.stdout.split("\0") if t]


def prune(fix: bool, land: Path, worktrees: Path, repos: tuple | list = ()) -> list[Problem]:
    """The old land logs in `land` and the base worktrees in `worktrees` that no process holds.
    The entries of the restore, audit session and audit run folders in the home of `land` unchanged for STATE_SECONDS, and, only when the
    `rescuedDays` setting is a number of days, the rescued patches unchanged that long. For each of `repos`, what its declared `retention`
    (REFERENCE.md) allows, with the bytes."""
    def size(paths: list[Path]) -> str:
        return f" ({readable(_size(paths))})"

    step = LEFT_STEP if fix else STORAGE_STEP
    kinds = ((land, "old land log(s)", _old_land_log, _remove_land_log),
             (worktrees, "base worktree(s) left behind", _old_base_worktree, _remove_worktree))
    found = [problem for folder, what, ours, remove in kinds
             for problem in sweep(fix, [folder], what, ours, remove, step, size)]
    from lib.maintain_state import LOG_QUIET_SECONDS, _free_lock, cut_log  # lazy: it imports this

    def left(p: Path) -> bool:  # a held lock is not listed, so it is never reported removed
        free = p.suffix != ".lock" or _free_lock(p, remove=False)
        return free and _old_land_log(p, LAND_LEFT)

    def drop(p: Path) -> None:  # a lock a land holds stays
        _free_lock(p, remove=True) if p.suffix == ".lock" else p.unlink()

    found += sweep(fix, [land], "old land lock, handover or lead file(s)", left, drop, step, size)
    home, kept = land.parent, local_config.setting("rescuedDays")
    ages = [([home / "wip-restore", home / "audits" / "sessions", *(home / "audits").glob("*/runs")], STATE_SECONDS, "old restore or audit state entry(ies)")]
    if isinstance(kept, (int, float)) and not isinstance(kept, bool) and kept > 0:  # no default age: deleting rescued work is the owner's call
        ages.append(([home / "rescued"], kept * 86400, f"rescued patch(es) past {kept:g} days"))
    for folders, seconds, what in ages:
        found += sweep(fix, folders, what, lambda p, seconds=seconds: unchanged_since(p, time.time() - seconds), remove_temp, step, size)
    for repo in repos:
        repo, freed, folders = repo.resolve(), 0, []
        try:
            config = local_config.has_backlog_config(repo) and local_config.backlog_config(repo)
            for rule in (config or {}).get("retention", []):
                folder = (repo / rule["path"]).resolve()
                rel = folder.relative_to(repo).as_posix() if folder.is_relative_to(repo) else ""
                if rel in ("", ".") or ".git" in rel.split("/"):
                    raise ValueError(f"{rule['path']} is not a folder of the repo")
                folders.append(folder)
                tracked = {t[len(rel) + 1:].split("/")[0]
                           for t in _listed(repo, "ls-files", "-z", "--", rel)}

                def ours(p: Path) -> bool:  # an entry git tracks stays
                    cutoff = time.time() - rule["days"] * 86400
                    return p.name not in tracked and unchanged_since(p, cutoff)

                here = folder.iterdir() if folder.is_dir() else []
                sized = {p: _size([p]) or 0 for p in here if ours(p)}
                what = f"entry(ies) past {rule['days']} days in {repo.name}/{rel}"
                found += sweep(fix, [folder], what, ours, remove_temp, step)
                freed += sum(n for p, n in sized.items() if not fix or not os.path.lexists(p))
            ignored = ["ls-files", "-o", "-i", "--exclude-standard", "-z", "--", "*.log"]
            for listed in _listed(repo, *ignored):
                path = repo / listed
                info = path.lstat()
                quiet = time.time() - info.st_mtime >= LOG_QUIET_SECONDS
                if not stat.S_ISREG(info.st_mode) or any(path.is_relative_to(f) for f in folders):
                    continue
                if info.st_size <= REPO_LOG_BYTES or not quiet:
                    continue
                if fix:
                    cut_log(path, REPO_LOG_BYTES)
                freed += info.st_size - (path.stat().st_size if fix else REPO_LOG_BYTES)
            if freed:
                verb = "freed" if fix else "reclaimable"
                text = f"{repo.name}: {readable(freed)} {verb} by retention"
                found.append(Problem(step, text, True, fix, text if fix else ""))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            found.append(Problem(LEFT_STEP, f"{repo.name} retention failed: {exc}", fixable=True))
    return found


def tool_cache(tool: str) -> Path:
    """The folder `tool`'s cleanup empties.
    shortcut: each tool's default folder, so a cache moved by the tool's own setting is not seen; ask the tool for its folder when a user moves one."""
    base = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
    return {"npm": Path.home() / ".npm" / "_cacache", "pip": base / "pip", "brew": base / "Homebrew"}[tool]


def _report(text: str) -> Problem:
    return Problem(STORAGE_STEP, text)


def _retention(fix: bool, hub: Path) -> list[Problem]:
    """A backup in `hub` goes once a newer copy of the same file is there, or once it is unchanged for LOG_SECONDS. A cut backup is never
    replaced by a newer one, for its lines are in no other. The rolled run logs are left: they are history that is summarized first."""
    if not os.path.isdir(hub):
        return []
    try:
        entries = sorted(hub.iterdir(), key=lambda p: os.lstat(p).st_mtime)
    except OSError as exc:
        return [_report(f"backups: {hub} cannot be listed: {exc}")]
    newest = {m[1]: p.name for p in entries if (m := ROLLED.fullmatch(p.name)) and not CUT_BACKUP.fullmatch(p.name)}

    def ours(p: Path) -> bool:
        if p.name.startswith("run-log.jsonl."):
            return False
        copy = ROLLED.fullmatch(p.name)
        replaced = bool(copy) and not CUT_BACKUP.fullmatch(p.name) and newest.get(copy[1], p.name) != p.name
        return replaced or unchanged_since(p, time.time() - LOG_SECONDS)

    return sweep(fix, [hub], "backup(s) replaced or past 14 days", ours, remove_temp, BACKUP_STEP,
                 lambda paths: f" ({readable(_size(paths))})")


def sizes(repo_root: Path, fix: bool = False) -> list[Problem]:
    """One reported line with the size of each large folder that exists. It removes nothing, except the dated backups the owner's standing rule
    names with `fix` (#2002). Under DISK_FLOOR after the cleanups, one more line says builders cannot start and names the three largest (#2153)."""
    home, support = Path.home(), Path.home() / "Library" / "Application Support" / "Claude"
    caches = [home / ".npm", tool_cache("pip"), tool_cache("brew"), home / "Library" / "pnpm" / "store", home / ".cargo" / "registry",
              home / ".gradle" / "caches", home / "go" / "pkg" / "mod"]
    folders = [*(("package or tool cache", c) for c in caches), ("cache folder", home / "Library" / "Caches"), ("cache folder", home / ".cache"),
               ("Claude Code scratchpads", Path(run_scope.BASE) / f"claude-{os.getuid()}"),
               ("chat transcripts", local_config.claude_dir() / "projects"), ("chat side notes", support / "side-session-notes"),
               ("kept log backups", failure_log.home() / "backups")]
    present = [(what, folder) for what, folder in folders if os.path.lexists(folder)]
    sized = [(f"{what}: {folder}", measure(folder)) for what, folder in present  # a folder inside a listed one is in its total
             if not any(folder != other and folder.is_relative_to(other) for _, other in present)]
    compiled, unread = [], []
    for here, dirs, _ in os.walk(repo_root, onerror=unread.append) if repo_root.is_dir() else ():
        if "__pycache__" in dirs:
            dirs.remove("__pycache__")
            if not os.path.islink(os.path.join(here, "__pycache__")):
                compiled.append(Path(here) / "__pycache__")
    denied = any(not isinstance(error, FileNotFoundError) for error in unread)  # a folder removed during the walk is no failed read
    found = [_report(f"{name} holds {readable(size)}") for name, size in sized]
    if compiled or denied:
        total, name = None if denied else _size(compiled), f"Python cache folders: {len(compiled)} under {repo_root}"
        found.append(_report(f"{name} hold {readable(total)}"))
        sized.append((name, total))
    found += _retention(fix, failure_log.home() / "backups")
    free = free_bytes()
    if free is not None and free < DISK_FLOOR:
        largest = sorted(sized, key=lambda item: item[1] or 0, reverse=True)[:3]
        found.append(_report(f"Builders cannot start: the disk that holds the worktrees has {readable(free)} free, under {readable(DISK_FLOOR)}. "
                             f"Largest measured: {'; '.join(f'{name} {readable(size)}' for name, size in largest)}"))
    return found


def _running_work() -> str:
    """Why no cache may be cleared now: a drain, dispatch, land, validation or test run is in progress, or the processes cannot be listed. "" when
    neither is so. A Claude session alone is not such a run."""
    try:
        rows, lines = process_table.table(), process_table.commands()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"the process list cannot be read: {exc}"
    if not rows or not lines:
        return "the process list cannot be read: it names no process"
    for pid, (_, _, program) in rows.items():
        what = process_table.work(program, lines.get(pid, ""))
        if what and what != "a Claude session":
            return f"{what} is running (process {pid})"
    return ""


def clear_tool_caches(fix: bool) -> list[Problem]:
    """With `fix`, run the cleanup command of each tool named in clearToolCaches whose cache is over CACHE_BYTES, or of any size while the free
    space is under DISK_FLOOR (#2153), while no OliverCode or test run is in progress. OliverCode deletes no file of a cache itself."""
    chosen = local_config.setting("clearToolCaches")
    if not fix or not isinstance(chosen, list):
        return []
    found = []
    for tool, command in CLEANUPS.items():
        folder = tool_cache(tool)
        if tool not in chosen or not os.path.lexists(folder):
            continue
        before, shown, free = measure(folder), " ".join(command), free_bytes()
        low = free is not None and free < DISK_FLOOR  # read for each tool, since an earlier cleanup may have freed room
        if before is None:
            found.append(_report(f"{tool} cache not cleared: the size of {folder} is unknown"))
            continue
        if before <= CACHE_BYTES and not low:
            continue
        if why := _running_work():  # read again for each tool, since a cleanup takes minutes
            found.append(_report(f"{tool} cache of {readable(before)} not cleared, because {why}"))
            continue
        try:
            ran = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=CLEAN_SECONDS, stdin=subprocess.DEVNULL)
            failed = f"exit {ran.returncode} {ran.stderr.strip()[-200:]}".rstrip() if ran.returncode else ""
        except (OSError, subprocess.SubprocessError) as exc:
            failed = str(exc)
        text = f"{tool} cache: {readable(before)} before and {readable(measure(folder))} after `{shown}`"
        if low:
            text += f"; free space {readable(free)} before and {readable(free_bytes())} after"
        found.append(Problem(STORAGE_STEP, text, fixable=not failed, fixed=not failed, removed="" if failed else text))
        if failed:
            found.append(Problem(CACHE_STEP, f"`{shown}` failed: {failed}", fixable=True))
    return found
