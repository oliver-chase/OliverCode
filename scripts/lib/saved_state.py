"""The list of what the OliverCode home holds, and the one versioned read and write of it.

FILES has one row per file or folder, keyed by its path under the home: its form, writer, version and limit. A JSON
object carries `"v"` and a rows line carries `"v"`; a file with no `v` is version 0, read as it is and written back with
its `v`. A `v` above the one the row knows is read and never written. A file that cannot be parsed is moved to
`backups/NAME.bad-TIME` before the read returns empty.
"""

from __future__ import annotations

import json
import os
import time
from datetime import date
from fnmatch import fnmatch
from pathlib import Path
from typing import NamedTuple

try:
    from lib import failure_log
except ImportError:  # loaded bare, with scripts/lib on the path
    import failure_log  # type: ignore[no-redef]


class Row(NamedTuple):
    form: str  # object, rows, text, folder or owner
    writer: str
    version: int  # 0 for a form that carries none
    cap: str
    age: int | None = None  # seconds a folder entry stays unchanged before a sweep may remove it
    loses: bool = False  # losing it loses work, so no sweep removes it by age alone
    times: int = 0  # the file's size cap in multiples of stateLogBytes, 0 for a file with no size cap


def _rows(form: str, writer: str, cap: str, *names: str, days: int | None = None, loses: bool = False, times: int = 0) -> dict[str, Row]:
    return {name: Row(form, writer, 1 if form in ("object", "rows") else 0, cap, days and days * 86400, loses, times) for name in names}


FILES: dict[str, Row] = {
    **_rows("rows", "owner_queue", "none", "owner-queue.jsonl"),
    **_rows("rows", "gh_budget, cmd_ghreplay", "none", "gh-queue.jsonl"),
    **_rows("object", "batch_project", "none", "gh-project-queue.json"),
    **_rows("object", "claims, drain_io", "entries past CLAIM_HOURS", "dispatch-claims.json"),
    **_rows("object", "drain_io", "none", "drain-owner-told.json"),
    **_rows("object", "gh_budget", "a window of 60 or 3600 seconds", "gh-limit.json", "gh-calls.json", "gh-writes.json", "gh-points.json"),
    **_rows("object", "gh_cost", "24 hours", "gh-pending.json"),
    **_rows("rows", "gh_cost", "24 hours", "gh-cost.jsonl"),
    **_rows("text", "gh_budget", "one report", "gh-queue-report.txt"),
    **_rows("object", "board_mirror", "stale files removed by board_mirror", "board-*.json"),
    **_rows("object", "repo_state", "none", "repo-state.json"),
    **_rows("rows", "failure_log.append_run_log", "failure_log.log_cap(True), then failure_log.roll", "run-log.jsonl", "run-log.jsonl.1", times=32),
    **_rows("text", "cmd_drain, cmd_headsdown, drain_io", "stateLogBytes, then failure_log.roll to backups", "logs/*.log", times=1),
    **_rows("text", "failure_log.record, failure-log.sh", "KEEP_LINES, cut lines go to backups", "failures.log", "health-notes.log"),
    **_rows("text", "maintain, launchd jobs", "stateLogBytes", "maintenance.log", "maintain.out", "gh-replay.out", times=1),
    **_rows("rows", "validated", "200 lines, 7 days", "validated.jsonl"),
    **_rows("text", "validated", "none", "launcher"),
    **_rows("folder", "smoke_runner", "one file per repo", "validate-slots/*"),
    **_rows("object", "smoke_runner", "one file per repo", "validate-timings-*.json"),
    **_rows("object", "agent_loop, cmd_drain through limits.state_file", "none", "limits.json"),
    **_rows("folder", "agent_loop", "none", "validate-turns/*"),
    **_rows("object", "report_days, maintain_state, context_budget, maintain", "none", "report-days.json", "context-words.json", "clean-clone-suite.json", "unlanded-retried.json"),
    **_rows("object", "bug_intake", "SEEN_DAYS", "bug-seen.json"),
    **_rows("object", "pretool_guard, wip_save", "24 hours, none", "helpers.json", "wip-last.json"),
    **_rows("text", "session_check", "none", "update-fetch-attempt"),
    **_rows("object", "cmd_install, health_chat", "none", "auto-compact.json", "auto-memory.json"),
    **_rows("folder", "status_hint", "MARK_DAYS, by maintain_state", "marks/*"),
    **_rows("object", "cmd_headsdown", "none", "headsdown/run.json"),
    **_rows("object", "cmd_status", "none", "spend-today.json"),
    **_rows("object", "saved_state.mark_used", "one entry per command and skill", "used.json"),
    **_rows("text", "cmd_headsdown, cmd_status", "none", "headsdown/end", "headsdown/stop", "headsdown/report.md"),
    **_rows("object", "run_lock", "removed by maintain when its run is gone", "runs/*.json"),
    **_rows("object", "cmd_stop, run_lock", "removed by resume", "stopped"),
    **_rows("object", "run_lock", "stops lapse after 8 hours, and resume removes them", "stopped-repos"),
    **_rows("text", "cmd_land", "14 days, by storage.prune", "land/*"),
    **_rows("folder", "wip", "30 days", "wip-restore/*", days=30),
    **_rows("folder", "placement", "rescuedDays, the owner's setting", "rescued/*", loses=True),
    **_rows("folder", "failure_log.cut, placement, maintain, cmd_install", "kept on purpose", "backups/*", loses=True),
    **_rows("folder", "placement", "14 days unchanged, by maintain_state", "work/*", days=14, loses=True),
    **_rows("object", "findings.save", "none", "audits/*/AUDIT-FINDINGS.json"),
    **_rows("folder", "findings", "30 days", "audits/*/runs/*", days=30),
    **_rows("folder", "audit", "30 days", "audits/sessions/*", days=30),
    **_rows("owner", "the owner", "none", "fleet/repo-profiles.json", "skills/*"),
    **_rows("folder", "no code writes it", "none", "adopt/*"),
    **_rows("text", "failure_log.locked", "none", "*.lock"),
}


def row(path: Path) -> Row | None:
    """The FILES row of a path under the home, or None for any other path."""
    try:
        rel = path.relative_to(failure_log.home_path()).as_posix()
    except ValueError:
        return None
    return next((r for key, r in FILES.items() if fnmatch(rel, key)), None)


def path(name: str) -> Path:
    """NAME under the home, a path some FILES row covers. A name no row covers is refused."""
    if not any(fnmatch(name, key) for key in FILES):
        raise ValueError(f"{name} is not a saved file: add its row to saved_state.FILES")
    return failure_log.home() / name


def set_aside(path: Path) -> Path:
    """Move a file that cannot be read to backups/NAME.bad-TIME, so the next write cannot replace the only copy."""
    folder = failure_log.home_path() / "backups"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    saved = folder / f"{path.name}.bad-{time.time_ns()}"
    path.replace(saved)
    return saved


def _version(path: Path) -> int:
    found = row(path)
    return found.version if found else 1


def read(path: Path) -> dict:
    """The JSON object in `path`, or {} when it is absent, unreadable or not an object. A file of the home that
    holds text and no object is set aside first."""
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        text = "�"  # bytes that are not UTF-8 hold no object: non-empty, so set aside below
    except OSError:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        return data
    if text.strip() and (found := row(path)) and found.form != "owner":  # an owner file is the owner's: health names it, nothing moves it
        try:
            set_aside(path)
        except OSError:
            pass
    return {}


def write(path: Path, data: dict) -> bool:
    """Replace the object in `path` with DATA and its version. False, with the file left as it is, when it came from a newer version."""
    known = _version(path)
    if isinstance(had := read(path).get("v"), int) and had > known:
        return False
    failure_log.write_private(path, json.dumps({**data, "v": known}) + "\n")
    return True


def used_names() -> list[str]:
    """Every feature a use is recorded for: "command:NAME" for each olivercode command and "skill:NAME" for each skill of this checkout."""
    from lib import cli, local_config, skills_catalog  # local: only a call that marks a use loads them
    return [f"command:{c.split()[1]}" for c, _ in cli.COMMANDS] + [f"skill:{p.name}" for p in skills_catalog.skill_dirs(local_config.OC_ROOT / "skills")]


def mark_used(name: str) -> None:
    """Count one use of NAME ("command:report", "skill:audit") with today's date in used.json, which holds names, dates and counts and nothing
    else: a name outside used_names() is dropped. A failure is swallowed, so a record that cannot be written never stops what ran."""
    try:
        if name not in used_names():
            return
        file = path("used.json")
        with failure_log.locked(file):
            data = read(file)
            today = date.today().isoformat()
            before = data.get(name)
            count = before.get("n", 0) if isinstance(before, dict) and isinstance(before.get("n"), int) else 0
            write(file, {**data, "since": data.get("since") or today, name: {"last": today, "n": count + 1}})
    except Exception:  # noqa: BLE001 -- the record is best effort
        pass


def append(path: Path, line: dict) -> None:
    """Append one JSON line carrying its version, creating the file at mode 600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    failure_log.append_private(path, json.dumps({**line, "v": _version(path)}) + "\n")


def size_cap(path: Path, limits: dict) -> int | None:
    """The bytes `path` may hold before it is cut: its row's multiple of stateLogBytes, stateLogBytes for any other log, None when that limit is off."""
    cap = limits["stateLogBytes"]
    found = row(path)
    return cap * found.times if cap and found and found.times else cap


def unreadable() -> list[Path]:
    """The owner files that cannot be read: a repo-profiles.json that is not a JSON object, and an entry of the skills folder that is not a readable folder."""
    home = failure_log.home_path()
    found = []
    profiles = home / "fleet" / "repo-profiles.json"
    if profiles.is_file():
        try:
            if not isinstance(json.loads(profiles.read_text(encoding="utf-8")), dict):
                found.append(profiles)
        except (OSError, ValueError):
            found.append(profiles)
    for entry in sorted((home / "skills").iterdir()) if (home / "skills").is_dir() else []:
        if not entry.name.startswith(".") and not (entry.is_dir() and os.access(entry, os.R_OK | os.X_OK)):
            found.append(entry)
    return found


def over_cap(home: Path, limits: dict) -> list[str]:
    """The names under HOME, a log or the run log, that hold more bytes than their own cap."""
    over = []
    for pattern in (key for key, r in FILES.items() if r.times and r.form != "folder"):
        for found in sorted(home.glob(pattern)):
            cap = size_cap(found, limits)
            if cap and found.is_file() and found.stat().st_size > cap:
                over.append(found.relative_to(home).as_posix())
    return over
