"""One temp folder for each build and validation, removed with every process the run started (#1615), which ends and names in the run log every process it still holds when the command ends, passes its time limit or the runner is stopped; a folder a killed runner left behind is found by `leftovers` (#1617, #3238).
shortcut: macOS shows no environment for a system binary, so one that starts its own session and outlives its parent is missed, and a folder made before the pid was in its name has no owner (#1638); a detached server is claimed only by its working folder in a story worktree, at the run's end, so one started within a second of its run or one that moved out of its worktree is missed; upgrade when one is seen."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections import Counter, defaultdict
from pathlib import Path
from time import monotonic, sleep, time as wall  # bound here, so a test that fakes the landing's clock does not feed this one

from lib import failure_log, process_table, run_lock
from lib.cli import MIN_PYTHON, python_version

BASE = "/tmp"  # short, so a socket under the run folder stays within the system's path limit, and a run inside a run grows no longer
RUN_PREFIX = "oc-run-"
VARS = ("TMPDIR", "TMP", "TEMP", "CLAUDE_CODE_TMPDIR")  # the last holds Claude Code's own temp files, scratchpads included (#1638)
RECORD = ".run-scope.json"  # the story worktree and start time `_record_worktree` writes into a run folder
STORY_WORKTREE = re.compile(r"(.*?/_worktrees(?:\.noindex)?/[^/]+-\d+)(?=/|$)")  # the folder of a story worktree, from a path inside it
GRACE = 3.0  # seconds a process gets to end after each signal
DRAIN = 30  # seconds `run` waits past its limit for output that a process it could not find still holds open
TEMP_ENTRIES = 10_000  # entries in the temp folder past which `olivercode health` warns (#1617)
TEMP_BYTES = 5 * 1024 ** 3
LOOK = 15  # seconds between looks at a running command for processes it left with no parent
QUIET_AFTER = 600  # seconds a run's processes may use under QUIET_CPU seconds of CPU before `on_quiet` is called
QUIET_CPU = 6
HOLDER_SECONDS = 60  # the limit on listing what processes hold
IMAGE_TYPES = (".png", ".jpg", ".jpeg", ".webp", ".gif")
IMAGE_COUNT = 100  # images kept from one run, and their bytes, past which the rest are left
IMAGE_BYTES = 50 * 1024 ** 2

_active: set[_Run] = set()
_starting = threading.Lock()  # held while a run starts, so stop_all finds each run with its process or not at all
_stopped = False  # True once stop_all ran


def _table(*args: str) -> list[str]:
    return process_table.listing("-A", *args).splitlines()


def _marked(folder: str) -> set[int]:
    """The processes whose TMPDIR, TMP or TEMP names the run folder, with or without the system's `/private` prefix, which finds one that left the tree
    and the group. A command's shell replaces TMPDIR and leaves TMP naming the folder with `/private` (#3566)."""
    bare = folder.removeprefix("/private")
    needles = [f"{var}={path}" for var in ("TMPDIR", "TMP", "TEMP") for path in {bare, "/private" + bare}]
    if os.path.isdir("/proc/self"):
        wanted = {needle.encode() for needle in needles}
        found = set()
        for entry in Path("/proc").glob("[0-9]*"):
            with contextlib.suppress(OSError):
                if not wanted.isdisjoint((entry / "environ").read_bytes().split(b"\0")):
                    found.add(int(entry.name))
        return found
    named = re.compile("(?<!\\S)(?:" + "|".join(map(re.escape, needles)) + ")(?!\\S)")
    return {int(line.split()[0]) for line in _table("-E", "-ww", "-o", "pid=,command=") if named.search(line)}


def _session(pid: int) -> int:
    try:
        return os.getsid(pid)
    except OSError:
        return 0


def _found(proc: subprocess.Popen | None, folder: str, seen: set[int]) -> set[int]:
    """The run's live processes. `seen` keeps one that was found before its parent ended. With no `proc` (its runner is dead), the sessions are those
    of the processes the folder marks."""
    rows = [(int(f[0]), int(f[1]), int(f[2]), f[3]) for f in (line.split() for line in _table("-o", "pid=,ppid=,pgid=,state=")) if len(f) == 4]
    marked = _marked(folder)
    roots = {proc.pid} if proc else {_session(pid) for pid in marked} - {0}
    pids = seen | marked | {pid for pid, *_ in rows if _session(pid) in roots}
    if proc and proc.returncode is None:  # once the root is reaped, its number can belong to another process
        pids.add(proc.pid)
    size = -1
    while size != len(pids):
        size = len(pids)
        groups = {group for pid, _, group, _ in rows if pid in pids} - {os.getpgrp()}
        pids |= {pid for pid, parent, group, _ in rows if parent in pids or group in groups}
    return {pid for pid, _, _, state in rows if pid in pids and not state.startswith("Z")} - {os.getpid()}


def _commands() -> dict[int, str]:
    return {int(f[0]): f[1] for f in (line.split(None, 1) for line in _table("-ww", "-o", "pid=,command=")) if len(f) == 2 and f[0].isdigit()}


def _record_worktree(folder: str, cwd: str | None) -> None:
    """Write into a run folder the story worktree its run works in, from `cwd` else the current folder, and the run's start time, which `_detached_servers` reads
    at the run's end. A run outside a story worktree writes nothing."""
    found = STORY_WORKTREE.match(os.path.realpath(cwd or os.getcwd()))
    if found:
        with contextlib.suppress(OSError):
            Path(folder, RECORD).write_text(json.dumps({"worktree": found.group(1), "started": wall()}))


def _recorded(folder: str) -> tuple[str, float] | None:
    """The story worktree and start time `_record_worktree` wrote into a run folder, or None when it wrote none or the record cannot be read."""
    with contextlib.suppress(OSError, ValueError, KeyError):
        record = json.loads(Path(folder, RECORD).read_text())
        return record["worktree"], float(record["started"])
    return None


def _shared(folder: str, worktree: str) -> bool:
    """True while a run folder other than `folder`, whose runner is alive, records `worktree`."""
    own = os.path.realpath(folder)
    for base in _bases():
        for path in Path(base).glob(f"{RUN_PREFIX}*"):
            owner = re.fullmatch(rf"{RUN_PREFIX}(\d+)-.*", path.name)
            if owner and os.path.realpath(path) != own and run_lock.pid_alive(int(owner.group(1))):
                recorded = _recorded(str(path))
                if recorded and recorded[0] == worktree:
                    return True
    return False


def _cwds(pids: list[int]) -> dict[int, str]:
    """The working folder of each of `pids`, read from /proc where the system mounts it, else from lsof; raises OSError when lsof cannot list them."""
    if os.path.isdir("/proc/self"):
        cwds = {}
        for pid in pids:
            with contextlib.suppress(OSError):
                cwds[pid] = os.readlink(f"/proc/{pid}/cwd")
        return cwds
    cwds, pid = {}, 0
    for line in _lsof("-a", "-d", "cwd", "-Fpn", "-p", ",".join(map(str, pids))).splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n"):
            cwds[pid] = line[1:]
    return cwds


def _detached_servers(folder: str) -> dict[int, str]:
    """The processes a detached start left in the run's story worktree, with their commands and their descendants. Each has parent 1, belongs to
    this user, sits in a group other than this runner's, started at least a second after the run and works in the worktree. The claim waits while
    another live run records the same worktree, and reads nothing when ps, lsof or /proc cannot be read."""
    recorded = _recorded(folder)
    if not recorded:
        return {}
    worktree, started = recorded
    before = wall()  # taken before the listing, so a process is never placed later than it started
    try:
        rows = {}
        for f in (line.split(None, 6) for line in _table("-ww", "-o", "pid=,ppid=,pgid=,state=,uid=,etime=,command=")):
            if len(f) == 7:
                rows[int(f[0])] = (int(f[1]), int(f[2]), f[3], int(f[4]), process_table.elapsed(f[5]), f[6])
    except ValueError:
        return {}
    keep, pid = set(), os.getpid()  # this runner and what started it, which no claim reaches
    while pid > 1 and pid not in keep:
        keep.add(pid)
        pid = rows[pid][0] if pid in rows else 0
    # ps gives whole seconds, so a process started up to a second before its age says is still counted as started after the run
    starts = [pid for pid, (parent, group, state, uid, age, _) in rows.items()
              if parent == 1 and uid == os.getuid() and group != os.getpgrp() and not state.startswith("Z")
              and pid not in keep and before - age - 1 > started]
    if not starts or _shared(folder, worktree):
        return {}
    try:
        cwds = _cwds(starts)
    except OSError:
        return {}
    children = defaultdict(list)
    for pid, (parent, *_) in rows.items():
        children[parent].append(pid)
    claimed, todo = {}, [pid for pid, path in cwds.items() if path == worktree or path.startswith(worktree + "/")]
    while todo:
        pid = todo.pop()
        if pid in claimed or pid in keep or rows[pid][2].startswith("Z"):
            continue
        claimed[pid] = rows[pid][5]
        todo.extend(children[pid])
    return claimed


def _end(proc: subprocess.Popen | None, folder: str) -> dict[int, str]:
    """End the run's processes and return every pid it ended, with its command, for the run log (#3566). The servers `_detached_servers` finds are ended and
    named too, but never join `seen`, so no session or group grows from them."""
    seen: dict[int, str] = {}
    claimed: dict[int, str] = {}
    for sig in (signal.SIGTERM, signal.SIGKILL):
        told: set[int] = set()
        deadline = monotonic() + GRACE
        while monotonic() < deadline:
            live = _found(proc, folder, set(seen))
            servers = _detached_servers(folder)
            if not live and not servers:
                break
            fresh = live - seen.keys()
            if fresh:
                commands = _commands()  # read while the processes still run, so each is named
                seen.update((pid, commands.get(pid, "?")) for pid in fresh)
            claimed.update(servers)
            for pid in (live | set(servers)) - told:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, sig)
            told |= live | set(servers)
            sleep(0.05)
    return {**seen, **claimed}


def _log_ended(folder: str, ended: dict[int, str], reason: str = "") -> None:
    """Name the programs a run ended in the run log (#3238, #3566)."""
    failure_log.append_run_log({"check": "run-folder", "folder": folder, "ended": [f"{pid} {name}" for pid, name in sorted(ended.items())],
                                "reason": reason, "at": failure_log.stamp()})


def _end_dead(folder: str) -> None:
    """End the programs a dead runner's run started, which the folder marks, and name them in the run log (#3238). A folder whose runner is alive, or
    whose name carries no pid, is left alone."""
    owner = re.fullmatch(rf"{RUN_PREFIX}(\d+)-.*", os.path.basename(folder))
    if not owner or run_lock.pid_alive(int(owner.group(1))):
        return
    ended = _end(None, folder)
    if ended:
        still = _found(None, folder, set()) | set(_detached_servers(folder))
        _log_ended(folder, ended, f"still running: {sorted(still)}" if still else "")


def _cpu(pids: set[int]) -> dict[int, float]:
    """The CPU seconds each of `pids` has used, read from `ps` (`[dd-][hh:]mm:ss[.cc]`)."""
    used = {}
    for line in _table("-o", "pid=,time="):
        fields = line.split()
        if len(fields) == 2 and int(fields[0]) in pids:
            days, _, clock = fields[1].rpartition("-")
            seconds = 0.0
            for part in clock.split(":"):
                seconds = seconds * 60 + float(part)
            used[int(fields[0])] = seconds + 86400 * int(days or 0)
    return used


def _orphans(proc: subprocess.Popen, folder: str) -> set[int]:
    """The run's live processes whose parent ended, which init or the system's reaper now holds. The command itself and anything with a parent stay."""
    live = _found(proc, folder, set()) - {proc.pid}
    return {pid for pid, parent in (map(int, f) for f in map(str.split, _table("-o", "pid=,ppid=")) if len(f) == 2) if pid in live and parent == 1}


def leftovers(base: str | None = None) -> list[Path]:
    """The run folders in the temp folder whose runner is gone, so a crash left them and no process holds them (#1617). A folder whose
    runner is alive, or whose name carries no pid, is never listed."""
    found = []
    for path in Path(base or BASE).glob(f"{RUN_PREFIX}*"):
        owner = re.fullmatch(rf"{RUN_PREFIX}(\d+)-.*", path.name)
        if owner and path.is_dir() and not path.is_symlink() and not run_lock.pid_alive(int(owner.group(1))):
            found.append(path)
    return sorted(found)


def remove(path: Path | str) -> None:
    """Remove a run's own folder or a leftover one, the same way. A leftover's programs end first, so they cannot hold the folder or keep running (#3238)."""
    folder = str(path)
    _end_dead(folder)
    shutil.rmtree(folder, ignore_errors=True)
    if not os.path.lexists(folder):
        return
    if not os.path.islink(folder):  # a test that took away its own write permission would keep the folder
        for root, dirs, _ in os.walk(folder):
            for entry in (root, *(os.path.join(root, d) for d in dirs)):
                if not os.path.islink(entry):
                    with contextlib.suppress(OSError):
                        os.chmod(entry, 0o700)
    try:
        shutil.rmtree(folder)
    except OSError as exc:
        failure_log.append_run_log({"check": "run-folder", "folder": folder, "reason": str(exc), "at": failure_log.stamp()})


def user_temp() -> str:
    """The temp folder the system gives this user: on macOS the one `getconf` names, else BASE. TMPDIR is not read, since inside a run it names the
    run folder (#1638)."""
    if sys.platform == "darwin":
        with contextlib.suppress(OSError):
            named = subprocess.run(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True).stdout.strip()
            if named:
                return os.path.normpath(named)
    return BASE


def _lsof(*args: str) -> str:
    """What `lsof` prints for `args`; raises OSError when it cannot list, exits nonzero or runs past HOLDER_SECONDS."""
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"  # by full path too: the daily job's PATH has no /usr/sbin
    try:
        ran = subprocess.run([lsof, "-nPw", *args], capture_output=True, text=True, errors="replace", timeout=HOLDER_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"{lsof} ran past {HOLDER_SECONDS} seconds") from exc
    if ran.returncode:
        raise OSError(f"{lsof} exited {ran.returncode} {ran.stderr.strip()[:200]}".rstrip())
    return ran.stdout


def held(paths: list[Path]) -> set[Path]:
    """The ones of `paths` that a process holds open or works in, itself or anything under it, compared with links resolved (#1638); raises OSError when the processes cannot be listed, so a caller removes nothing.
    shortcut: lsof run by this user lists this user's processes only, a privileged listing is the upgrade if another account holds these files."""
    names = {line[1:] for line in _lsof("-Fn").splitlines() if line.startswith("n/")}
    if not names:
        raise OSError("lsof listed no paths")
    wanted: dict[str, list[Path]] = {}
    for path in paths:
        wanted.setdefault(os.path.realpath(path), []).append(path)
    found = set()
    for name in names:
        real = Path(os.path.realpath(name))
        for part in (real, *real.parents):
            found.update(wanted.get(str(part), ()))
    return found


def temp_folder(base: str) -> tuple[int, int, list[tuple[str, int]]]:
    """The entries in the temp folder, their bytes with links left out, and the three most common name prefixes with their counts (#1617)."""
    root = Path(base)
    if not root.is_dir():
        return 0, 0, []
    names = list(root.iterdir())
    prefixes = Counter((m.group(1) if (m := re.match(r"\.?([A-Za-z]+)", p.name)) else "(other)") for p in names)
    size = 0
    # shortcut: every file's size is read on each health run, a cached size is the upgrade if health gets slow over a large temp folder
    for dirpath, _, files in os.walk(root):
        for name in files:
            full = os.path.join(dirpath, name)
            with contextlib.suppress(OSError):
                if not os.path.islink(full):
                    size += os.path.getsize(full)
    return len(names), size, prefixes.most_common(3)


def _bases() -> list[str]:
    """The folders a run folder can be made in, in the order `make_folder` tries them."""
    return [base for base in (BASE, "/tmp/claude", os.environ.get("TMPDIR")) if base]


def make_folder() -> str:
    """A run folder made ahead of its run, for a caller that must name it before the command starts, as the fence does (#2933)."""
    for base in _bases():
        try:
            return tempfile.mkdtemp(prefix=f"{RUN_PREFIX}{os.getpid()}-", dir=base)
        except (PermissionError, FileNotFoundError, OSError):
            continue
    raise OSError("Could not create temp folder")


class _Run:
    def __init__(self, folder: str | None = None):
        self.folder = folder or make_folder()
        self.proc: subprocess.Popen | None = None
        self.closed = False
        self.lock = threading.RLock()  # the watcher, the caller and stop_all can end one run at once

    def stop(self) -> None:
        with self.lock:
            if self.proc:
                ended = _end(self.proc, self.folder)
                if ended:
                    _log_ended(self.folder, ended)
                self.proc.kill()  # does nothing once it ended, and ends it when the process list could not be read
                self.proc = None

    def close(self) -> None:
        with self.lock:
            if not self.closed:
                self.stop()
                remove(self.folder)
                self.closed = True
        _active.discard(self)

    def watch(self, proc: subprocess.Popen, timeout: float | None, stop: threading.Event | None = None, on_quiet=None) -> None:
        """End the run when its command ends, so nothing it left holds the output open, or when it passes the limit or `stop` is set. While it runs, end each process
        whose parent ended, such as a test loop a finished command left behind, and leave the command and everything with a live parent.
        `on_quiet` is called once, and the run goes on, when its processes together gain under QUIET_CPU seconds of CPU in QUIET_AFTER seconds."""
        deadline = None if timeout is None else monotonic() + timeout
        used, gained, window = {}, 0.0, monotonic()
        while True:
            left = None if deadline is None else deadline - monotonic()
            if left is not None and left <= 0:
                proc.timed_out = True
                break
            if stop and stop.is_set():
                break
            try:
                proc.wait(min(LOOK, 1.0 if stop else LOOK, *([] if left is None else [left])))
                break
            except subprocess.TimeoutExpired:
                with self.lock:
                    if self.proc:
                        for pid in _orphans(proc, self.folder):
                            with contextlib.suppress(ProcessLookupError, PermissionError):
                                os.kill(pid, signal.SIGKILL)
                        if on_quiet:
                            now = _cpu(_found(proc, self.folder, set()))
                            gained += sum(max(0.0, cpu - used.get(pid, 0.0)) for pid, cpu in now.items())
                            if not now:  # a process list that cannot be read never counts as quiet
                                window = monotonic()
                            used = now
                            if monotonic() - window >= QUIET_AFTER:
                                if gained < QUIET_CPU:
                                    on_quiet()
                                    on_quiet = None
                                used, gained, window = now, 0.0, monotonic()
        self.stop()


def stopped() -> bool:
    """True once stop_all ran, so a thread it woke leaves the stopped runner's records alone."""
    return _stopped


def stop_all() -> None:
    """End every run still open in this process and refuse any later one, for a stop that leaves through os._exit, which runs no finally block."""
    global _stopped
    with _starting:
        _stopped = True
        runs = list(_active)
    for run_ in runs:
        run_.close()


@contextlib.contextmanager
def _signals_unwind():
    """SIGTERM and SIGHUP raise while a run is open on the main thread, so the run is ended on the way out. By default they end the runner at once, and
    the run's processes, which are in their own session, would keep going."""
    def leave(signum, frame):
        raise SystemExit(128 + signum)

    main = threading.current_thread() is threading.main_thread()  # only it may set a handler
    taken = [s for s in (signal.SIGTERM, signal.SIGHUP) if main and signal.getsignal(s) == signal.SIG_DFL]
    for sig in taken:
        signal.signal(sig, leave)
    try:
        yield
    finally:
        for sig in taken:
            signal.signal(sig, signal.SIG_DFL)


def _current_python(env: dict, folder: str) -> dict:
    """The env with a folder of the run's first on PATH, holding a python3 that links to the runner's interpreter, when the python3 first on PATH is older
    than MIN_PYTHON and the runner is not. Every other PATH entry keeps its order, and the folder goes with the run folder (#1711)."""
    path = env.get("PATH", "")
    first = shutil.which("python3", path=path) if path else None
    if not first or (python_version(first) or (0, 0)) >= MIN_PYTHON or sys.version_info[:2] < MIN_PYTHON:
        return env
    link = os.path.join(folder, "bin")
    os.makedirs(link)
    os.symlink(sys.executable, os.path.join(link, "python3"))
    return {**env, "PATH": os.pathsep.join([link, path])}


def _keep_images(folder: str, keep: str) -> None:
    """Clear `keep` and copy the image files under the run folder into it, as the same relative paths, with links skipped and the count and bytes capped. A failure prints a line and leaves the run's result alone."""
    shutil.rmtree(keep, ignore_errors=True)
    count = size = 0
    try:
        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
            for name in sorted(files):
                path = os.path.join(root, name)
                if not name.lower().endswith(IMAGE_TYPES) or os.path.islink(path):
                    continue
                size += os.path.getsize(path)
                count += 1
                if count > IMAGE_COUNT or size > IMAGE_BYTES:
                    return
                target = os.path.join(keep, os.path.relpath(path, folder))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copyfile(path, target)
    except OSError as exc:
        print(f"Check images were not kept: {exc}", flush=True)


@contextlib.contextmanager
def popen(argv: list[str], timeout: float | None = None, env: dict | None = None, folder: str | None = None, stop: threading.Event | None = None, keep: str | None = None, stdin=subprocess.DEVNULL, on_quiet=None, **kw):
    """subprocess.Popen inside a run folder of its own; `timed_out` on the process is True once the run passed `timeout` seconds and was stopped, and setting `stop` ends the run as the limit does.
    After stop_all it raises SystemExit, so no thread takes the stop for a crash or a failed run, and an older python3 first on PATH is replaced by the runner's interpreter (#1711); `folder` is one `make_folder` made.
    `stdin` is the run's input, a file object, and nothing by default. `on_quiet` is called once when the run goes quiet, as in `watch`. Given `keep`, the images the run drew are copied there once its processes end and before the folder goes."""
    with _signals_unwind():
        run_ = None
        try:
            with _starting:
                if _stopped:
                    raise SystemExit("The runner is stopping, so no new run starts.")
                run_ = _Run(folder)
                _record_worktree(run_.folder, kw.get("cwd"))
                _active.add(run_)
                env = _current_python({**(os.environ if env is None else env), **dict.fromkeys(VARS, run_.folder)}, run_.folder)
                proc = subprocess.Popen(argv, env=env, stdin=stdin, start_new_session=True, **kw)
                proc.timed_out = False
                run_.proc = proc
            threading.Thread(target=run_.watch, args=(proc, timeout, stop, on_quiet), daemon=True).start()
            with proc:
                try:
                    yield proc
                finally:
                    run_.stop()  # before Popen's exit, which waits for the command
        finally:
            if run_:
                if keep:
                    run_.stop()
                    _keep_images(run_.folder, keep)
                run_.close()
            if _stopped:  # replaces the ended run's result, and any error that ending it caused
                raise SystemExit("The runner is stopping, so the run has no result.")


def run(argv: list[str], timeout: float | None = None, folder: str | None = None, stop: threading.Event | None = None, on_quiet=None, **kw) -> subprocess.CompletedProcess:
    """subprocess.run inside a run folder of its own. Raises subprocess.TimeoutExpired once the run passed `timeout` seconds and was stopped."""
    with popen(argv, timeout=timeout, folder=folder, stop=stop, on_quiet=on_quiet, **kw) as proc:
        out, err = proc.communicate(timeout=None if timeout is None else timeout + DRAIN)
    if proc.timed_out:
        raise subprocess.TimeoutExpired(argv, timeout, out, err)
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)
