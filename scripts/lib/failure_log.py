"""The local failure log that the commit hooks write, and repeated(), which finds the blockers it holds REPEAT or more times: one tab-separated line per blocked commit or audit finding (time, repo, gate, reason) in ~/.olivercode, outside every repo, so no commit can carry it.
It also holds the private-home helpers every state file uses: home() makes the folder mode 700, locked() takes a flock for one writer at a time, write_private() replaces a file at mode 600, and headless() reads the session flag."""

from __future__ import annotations

import fcntl
import functools
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

HEADLESS_ENV = "OLIVERCODE_HEADLESS"  # "1" in every headless call's environment (model.run_cli sets it); kept here so a hook reads it without loading model (#911)


def headless() -> bool:
    """True inside a session that model.run_cli started."""
    return os.environ.get(HEADLESS_ENV) == "1"


def home_path() -> Path:
    """Where the OliverCode home is, whether or not it exists yet."""
    return Path(os.environ.get("OLIVERCODE_HOME") or Path.home() / ".olivercode")


def home() -> Path:
    """The OliverCode home. It holds the owner's words and repo names, so only its user can read it: the folder is made mode 700, once, the first time it is not yet 700.
    A file in it is private only where its own writer uses write_private or append_private (both mode 600); a plain open() leaves the OS default."""
    path = home_path()
    try:
        if not path.is_dir() or (path.stat().st_mode & 0o777) != 0o700:  # a folder already private was walked on an earlier call
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            privatize(path)
    except OSError:
        pass
    return path


def _saved_state():
    try:
        from lib import saved_state
    except ImportError:  # loaded bare, with scripts/lib on the path
        import saved_state  # type: ignore[no-redef]
    return saved_state


def privatize(path: Path) -> None:
    """Set a folder to mode 700 and every file and folder under it to 600 and 700."""
    os.chmod(path, 0o700)
    for entry in os.scandir(path):
        if entry.is_symlink():
            continue
        if entry.is_dir():
            privatize(Path(entry.path))
        elif (entry.stat().st_mode & 0o777) != 0o600:
            os.chmod(entry.path, 0o600)


def log_path() -> Path:
    return Path(os.environ.get("OLIVERCODE_FAILURE_LOG") or home() / "failures.log")


def append_private(path: Path, text: str) -> None:
    """Append text to a file that only the owner can read, creating it at mode 600."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, 0o600)


@contextmanager
def locked(path: Path):
    """One writer at a time for a state file: hold an exclusive flock on a sibling .lock file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def write_private(path: Path, text: str | bytes) -> None:
    """Replace a file with text through a temp file and a rename, so a reader sees the old or the new file, never half of one. Mode 600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    with os.fdopen(fd, "wb") as fh:
        fh.write(text if isinstance(text, bytes) else text.encode("utf-8"))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


STAMP = "%Y-%m-%dT%H:%M:%SZ"


def stamp(at: float | None = None) -> str:
    """The UTC second a log line carries, now or AT. Stamps of one format compare as text,
    so a window of lines is read by comparing them."""
    when = datetime.now(timezone.utc) if at is None else datetime.fromtimestamp(at, timezone.utc)
    return when.strftime(STAMP)


def record(gate: str, reason: str, repo: str = "") -> None:
    """Append one finding, the way the hooks do. A maintain row is a health note, kept beside the
    failure log in health-notes.log, so that log holds gate blocks only."""
    path = log_path().with_name("health-notes.log") if gate == "maintain" else log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    when = stamp()
    clean = " ".join(reason.split())[:200]
    append_private(path, f"{when}\t{repo or Path.cwd().name}\t{gate}\t{clean}\n")
    trim(path)


def failed_open(what: str, exc: Exception) -> None:
    """Say on stderr that a check failed open, and keep it in the failure log as a hook crash, which maintain reports (#1731)."""
    print(f"{what} failed open: {type(exc).__name__}: {exc}", file=sys.stderr)
    try:
        record("hook-crash", f"{what}: {exc!r}")
    except Exception:  # noqa: BLE001 -- the record is best effort
        pass


# A log keeps its newest lines, so it never grows past a fixed size however long the machine runs.
KEEP_LINES = 1000


def cut(path: Path, kept: bytes, removed: bytes, in_place: bool = False, folder: Path | None = None) -> None:
    """Rewrite a log as `kept` after saving `removed`, the lines it cuts, into a backups folder (beside the log unless `folder` names one) under a name no later cut overwrites (#1622); `in_place` rewrites the log's own file so a holder keeps its handle.
    If either write fails, the log keeps every line and the saved copy is removed, so a line is never in both places or in neither."""
    folder = folder or path.parent / "backups"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    saved = folder / f"{path.name}.{time.time_ns()}"
    fd = os.open(saved, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # O_EXCL: a taken name raises, it is never overwritten
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(removed)
        path.write_bytes(kept) if in_place else write_private(path, kept)
    except OSError:
        saved.unlink(missing_ok=True)
        raise


def trim(path: Path, keep: int = KEEP_LINES) -> None:
    """Cut a log to its newest `keep` lines once it holds twice that, so most appends cost no rewrite. The cut lines are kept in the backups folder (#1622),
    and a cut that cannot keep them leaves the log whole."""
    try:
        # shortcut: a line is taken as 40 bytes or more, so a log of shorter lines is cut late, never not at all; upgrade if real lines run under 40 bytes
        if path.stat().st_size < 2 * keep * 40:
            return
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    except OSError:
        return
    if len(lines) > 2 * keep:
        try:
            cut(path, "".join(lines[-keep:]).encode("utf-8"), "".join(lines[:-keep]).encode("utf-8"))
        except OSError:
            pass


def entries() -> list[tuple[str, str, str, str]]:
    """The (when, repo, gate, reason) rows of the log; a line without exactly 4 tab-separated fields is skipped."""
    path = log_path()
    if not path.is_file():
        return []
    rows = [line.split("\t") for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()]
    return [tuple(r) for r in rows if len(r) == 4]


def since(repo: str, start: str) -> list[tuple[str, str, str, str]]:
    """The lines a repo wrote at or after `start`, a stamp from `stamp`, oldest first (#1058)."""
    return [row for row in entries() if row[1] == repo and row[0] >= start]


REPEAT = 3


def repeated() -> dict[tuple[str, str], list[str]]:
    """(gate, reason) -> times, for each blocker the log holds REPEAT or more times. No model call; maintain findings are left out."""
    seen: dict[tuple[str, str], list[str]] = {}
    for when, _repo, gate, reason in entries():
        if gate != "maintain":
            seen.setdefault((gate, reason), []).append(when)
    return {k: v for k, v in seen.items() if len(v) >= REPEAT}


def log_cap(run_log: bool = False) -> int:
    """Bytes a log grows to before it rolls: stateLogBytes in docs/LIMITS.json. The run log keeps 32 times more raw rows, since what it replaces is saved by day before maintain trims it."""
    from lib import limits  # local: limits imports this module
    cap = limits.state_limits()["stateLogBytes"]
    return cap * _saved_state().FILES["run-log.jsonl"].times if run_log else cap


def roll(path: Path, keep: bool = False) -> None:
    """Move a log over log_cap() to its one backup `<name>.1`, so the next append starts a small live log; the backup it replaces moves to `backups/<name>.<time>`, where maintain saves the run log's days before it trims them.
    With `keep`, for the run log, the cap is log_cap(True), and a log that cannot be moved is left as it is."""
    try:
        if path.stat().st_size <= log_cap(keep):
            return
        backup = path.with_name(path.name + ".1")
        with locked(path):  # two writers that roll at once would lose a backup
            if path.stat().st_size <= log_cap(keep):
                return
            if backup.exists():
                (path.parent / "backups").mkdir(mode=0o700, exist_ok=True)
                os.replace(backup, path.parent / "backups" / f"{path.name}.{time.time_ns()}")
            os.replace(path, backup)
    except OSError:
        pass


def run_log_lines() -> list[str]:
    """The run log's lines, oldest first: its backup `run-log.jsonl.1` before the live log, so a roll never hides history. A part that cannot be read is skipped."""
    lines = []
    for path in (home() / "run-log.jsonl.1", home() / "run-log.jsonl"):
        try:
            lines += path.read_text(encoding="utf-8").splitlines()
        except OSError:
            pass
    return lines


def run_log_rows() -> list[dict]:
    """The run log's JSON object rows, oldest first."""
    from lib import usage_sessions  # local: usage_sessions imports local_config, which imports this module
    return list(usage_sessions.json_objects(run_log_lines()))


@functools.lru_cache(maxsize=None)
def engine_commit() -> str:
    """The commit of the OliverCode checkout this process runs, read once so a checkout that moves under a long drain never renames its code. '' when git cannot say."""
    from lib import gitfiles  # local: hooks import this module flat, outside the lib package
    from lib.local_config import OC_ROOT  # local: local_config imports this module
    return gitfiles.out(OC_ROOT, "rev-parse", "HEAD", timeout=10).strip()


def append_run_log(row: dict) -> None:
    """Append one JSON row to the run log with the commit that wrote it, unless the row names its
    own, rolling the log first. A log that cannot be written never stops a loop."""
    try:
        path = home() / "run-log.jsonl"
        roll(path, keep=True)
        _saved_state().append(path, {"commit": engine_commit(), **row})
    except OSError:
        pass
