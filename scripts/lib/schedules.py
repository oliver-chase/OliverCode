"""Scheduled tasks and launchd jobs: every path they name must exist, be tracked and name a live repo.

A scheduled task (~/.claude/scheduled-tasks/NAME/SKILL.md) or a launchd job (~/Library/LaunchAgents/*.plist)
that points at a moved script or a retired repo fails on every run and nobody sees it. `check()` reads both,
pulls out the absolute and ~-relative paths, and reports a FAIL for a missing path (unless a `worktree add` line in the task makes it), a retired name or an
archived repo, and a WARN for a script its own repo does not track (untracked means untracked by its repo; a script in no repo is skipped). It also WARNs when a live task's last three runs
all ended interrupted or failed; a task whose folder is deleted is not read. It also FAILs an enabled recurring task whose start folder (`cwd` in the
app's scheduled-tasks.json) is missing, since such a run writes no session file and the run history cannot show it. Run history is read from the Claude desktop app's session files, one per run,
or from an injected source. Standard library only; GitHub is asked only through repo_state's daily cache.
"""

from __future__ import annotations

import json
import plistlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from lib import gitfiles, launchd, repo_state
from lib.local_config import load_local

THIRD_PARTY = ("com.google.", "com.apple.", "com.microsoft.", "com.adobe.", "org.mozilla.")
SCRIPT_SUFFIXES = {".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".ts", ".rb", ".pl", ".command"}
OUTPUT_SUFFIXES = {".log", ".out", ".err"}
SYSTEM_PREFIXES = ("/bin/", "/sbin/", "/usr/", "/dev/", "/tmp/", "/etc/", "/var/", "/opt/", "/private/",
                   "/System/", "/Library/", "/Applications/")
LAST_RUNS = 3
# A path in backticks or quotes is read whole (it may hold spaces or accents); a glob or variable inside one is not a path.
PATH = re.compile(r"(?P<q>[`'\"])(?P<quoted>(?:~/|/)[^\n*?\[\]{}$<]*?)(?P=q)|(?<![\w:./~$-])(?P<bare>(?:~/|/)[A-Za-z0-9_.@+\-/]+)")
SPACED = re.compile(r" ([A-Za-z0-9_.@+\-][A-Za-z0-9_.@+\-/]*)")


@dataclass
class Finding:
    level: str  # "FAIL" or "WARN"
    task: str
    text: str


@dataclass
class Run:
    at: float
    state: str  # "ok", "interrupted" or "failed"
    session: str = field(default="", compare=False)  # the Claude Code session id, which names the run's transcript (#1696)


def sessions_dir() -> Path:
    return Path(os.environ.get("OLIVERCODE_SESSIONS_DIR") or Path.home() / "Library" / "Application Support" / "Claude" / "claude-code-sessions")


def settings() -> dict:
    return load_local().get("schedules", {})


def _expanded(raw: str, home: Path) -> str | None:
    """The full path for raw, or None for nothing, a bare root or home, or a system folder that is not the owner's."""
    if raw in ("", "~", "/", "~/"):
        return None
    path = str(home / raw[2:]) if raw.startswith("~/") else raw
    if path.startswith(SYSTEM_PREFIXES) and not path.startswith(str(home) + "/"):
        return None
    return path


def paths_in(text: str, home: Path | None = None) -> list[str]:
    """Absolute and ~-relative paths named in the text, expanded, in order, without repeats. A quoted or backticked path is read whole."""
    home = home or Path.home()
    found: list[str] = []
    for m in PATH.finditer(text):
        if m.group("quoted") is not None:
            raw = m.group("quoted")
        else:
            raw, end = m.group("bare"), m.end()
            # A folder name with a space ("Notes Vault") ends the match early, so extend it across a space
            # while the longer folder exists on disk.
            while True:
                nxt = SPACED.match(text, end)
                if not nxt:
                    break
                head = raw + " " + nxt.group(1).split("/")[0]
                full = str(home / head[2:]) if head.startswith("~/") else head
                if not os.path.exists(full):
                    break
                raw, end = raw + " " + nxt.group(1), nxt.end()
            if text[end:end + 1] in ("*", "<", "{", "$", "["):
                continue
            raw = raw.rstrip(".,;:)'\"/")
        path = _expanded(raw, home)
        if path and path not in found:
            found.append(path)
    return found


def _plist_paths(data: dict, home: Path) -> list[str]:
    """The paths a launchd job names. An argument, working folder or variable value that starts with / or ~/ is one path, read whole; the rest is scanned. A variable value is split on colons first, as a PATH is."""
    entries = [str(a) for a in data.get("ProgramArguments", [])]
    entries.append(str(data.get("WorkingDirectory", "")))
    for value in data.get("EnvironmentVariables", {}).values():
        entries += str(value).split(":")
    found: list[str] = []
    for e in entries:
        if e.startswith(("/", "~/")):
            path = _expanded(e, home)
            if path:
                found.append(path)
        else:
            found += paths_in(" " + e, home)
    return found


def _ours(label: str, paths: list[str], home: Path, prefixes: tuple[str, ...]) -> bool:
    if prefixes and label.startswith(prefixes):
        return True
    if label.startswith(THIRD_PARTY):
        return False
    library = str(home / "Library")
    return any(p.startswith(str(home) + "/") and not p.startswith(library + "/") for p in paths)


def jobs(tasks_dir: Path, agents_dir: Path, home: Path, prefixes: tuple[str, ...]) -> list[tuple[str, str, list[str]]]:
    """(name, raw text, paths) for each scheduled task and each launchd job that is ours."""
    found = []
    for skill in sorted(tasks_dir.glob("*/SKILL.md")) if tasks_dir.is_dir() else []:
        text = skill.read_text(encoding="utf-8", errors="replace")
        found.append((skill.parent.name, text, paths_in(text, home)))
    for plist in sorted(agents_dir.glob("*.plist")) if agents_dir.is_dir() else []:
        try:
            data = plistlib.loads(plist.read_bytes())
        except (OSError, ValueError, plistlib.InvalidFileException):
            continue
        label = str(data.get("Label", plist.stem))
        paths = _plist_paths(data, home)
        if _ours(label, paths, home, prefixes):
            found.append((label, plist.read_text(encoding="utf-8", errors="replace"), paths))
    return found


def _classify(session: dict) -> str | None:
    """"ok", "interrupted" or "failed" for a finished run of a scheduled task, None for one still running."""
    summary = session.get("postTurnSummary") or {}
    if session.get("error") or summary.get("status_category") == "blocked":
        return "failed"
    if session.get("lastTurnCutShort"):
        return "interrupted"
    if summary.get("status_category") or session.get("completedTurns"):
        return "ok"
    return None


def task_runs(directory: Path | None = None) -> dict[str, list[Run]] | None:
    """Runs per scheduled task id, oldest first, read from the desktop app's session files. None when there are none to read."""
    directory = directory or sessions_dir()
    if not directory.is_dir():
        return None
    runs: dict[str, list[Run]] = {}
    for f in directory.glob("*/*/local_*.json"):
        try:
            session = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        task = session.get("scheduledTaskId") if isinstance(session, dict) else None
        state = _classify(session) if task else None
        if task and state:
            runs.setdefault(task, []).append(Run(float(session.get("createdAt", 0)), state, str(session.get("cliSessionId") or "")))
    for lst in runs.values():
        lst.sort(key=lambda r: r.at)
    return runs


def deleted(task: str, tasks_dir: Path | None = None) -> bool:
    """True when the scheduled task's folder is gone, so the runs the app still holds for it are history of nothing."""
    return not ((tasks_dir or Path.home() / ".claude" / "scheduled-tasks") / task).is_dir()


def _missing_starts() -> list[Finding]:
    """A FAIL for each enabled recurring task whose start folder (`cwd`) is not a folder. The app keeps scheduled-tasks.json beside the session files."""
    out: list[Finding] = []
    for f in sessions_dir().glob("*/*/scheduled-tasks.json"):
        try:
            tasks = json.loads(f.read_text(encoding="utf-8")).get("scheduledTasks", [])
        except (OSError, ValueError, AttributeError):
            continue
        for t in tasks:
            cwd = t.get("cwd") or ""
            if t.get("enabled") and t.get("cronExpression") and cwd and not Path(cwd).is_dir():
                out.append(Finding("FAIL", t.get("displayName") or t.get("id", "?"),
                                   f"its start folder {cwd} is missing; choose a folder with Edit on the task's page"))
    return out


def _git_root(path: Path) -> Path | None:
    probe = path if path.is_dir() else path.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    for parent in (probe, *probe.parents):
        if (parent / ".git").exists():
            return parent
    return None


def _recreated(text: str, home: Path) -> set[str]:
    """Paths a `worktree add` line in the text names. A task's own first step makes them, so a missing one is not a fault."""
    return {p for line in text.splitlines() if "worktree add" in line for p in paths_in(line, home)}


def check(tasks_dir: Path | None = None, agents_dir: Path | None = None, runs=None,
          prefixes=None, repo_root: Path | None = None, home: Path | None = None, archived=None) -> tuple[list[Finding], int]:
    """(findings for every scheduled task and launchd job, how many it read). `runs` is a dict of task to Run lists or None to read the app's files."""
    home = home or Path.home()
    tasks_dir = tasks_dir or home / ".claude" / "scheduled-tasks"
    agents_dir = agents_dir or launchd.agents_dir(home)
    retired = tuple(settings().get("retiredNames", ()))
    prefixes = tuple(prefixes if prefixes is not None else settings().get("labelPrefixes", ()))
    if repo_root is None:
        repo_root = repo_state.config().root
    archived = archived or repo_state.archived
    out: list[Finding] = _missing_starts()
    tracked: dict[Path, tuple[Path, set[str]]] = {}
    repo_seen: dict[str, str | None] = {}
    listed = jobs(tasks_dir, agents_dir, home, prefixes)
    for name, text, paths in listed:
        lowered = text.lower()
        for word in retired:
            if word.lower() in lowered:
                out.append(Finding("FAIL", name, f"names the retired {word}"))
        made = _recreated(text, home)
        for raw in paths:
            path = Path(raw)
            if not path.exists():
                if not (raw in made or (path.suffix in OUTPUT_SUFFIXES and path.parent.is_dir())):
                    out.append(Finding("FAIL", name, f"{raw} does not exist"))
                continue
            try:
                inside = path.resolve().relative_to(repo_root.resolve())
            except ValueError:
                inside = None
            if inside is not None and inside.parts:
                repo = inside.parts[0]
                if repo not in repo_seen:
                    repo_seen[repo] = archived(repo_root / repo) if (repo_root / repo / ".git").exists() else None
                if repo_seen[repo]:
                    out.append(Finding("FAIL", name, f"{raw} is in {repo}, which is {repo_seen[repo]} on GitHub"))
                    continue
            if path.is_file() and path.suffix in SCRIPT_SUFFIXES:
                root = _git_root(path.resolve())
                if root is None:
                    continue
                if root not in tracked:
                    tracked[root] = (root.resolve(), set(gitfiles.tracked_files(root)))
                resolved_root, files = tracked[root]
                if str(path.resolve().relative_to(resolved_root)) not in files:
                    out.append(Finding("WARN", name, f"{raw} is not tracked by git in {root.name}"))
    history = runs if runs is not None else task_runs()
    for task, lst in sorted((history or {}).items()):
        if deleted(task, tasks_dir):
            continue
        last = lst[-LAST_RUNS:]
        if len(last) == LAST_RUNS and all(r.state != "ok" for r in last):
            out.append(Finding("WARN", task, f"its last {LAST_RUNS} runs ended {', '.join(r.state for r in last)}"))
    return out, len(listed)
