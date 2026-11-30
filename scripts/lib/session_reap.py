"""Reads what the desktop app and the process table say about a chat, for the commands that name one (#1613).

`newest_record` gives a chat's newest app record and raises Keep when none can be read. `track_agents` keeps the background agents a transcript still runs,
which the helper guard counts. `table`, `commands` and `tree` list the live processes and what runs under a process, and `work` says which process does real
work, for the health and storage reports.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path

from lib import schedules

INLINE = re.compile(r"-[A-Za-z]*c[A-Za-z]*")  # a shell's or Python's command given as text
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
VALIDATORS = {"validate.sh", "run-tests.sh", "validate_gates.py", "smoke_runner.py"}
RUNNERS = {"unittest", "pytest", "py.test", "jest", "jest.js", "vitest", "vitest.mjs", "mocha", "playwright", "rspec", "phpunit", "ctest", "tox", "xcodebuild"}
PACKAGE_TOOLS = {"npm", "npm-cli.js", "pnpm", "pnpm.cjs", "yarn", "yarn.js"}
CHECK_NAMES = re.compile(r"(test|validate|check)(:.*)?")


class Keep(Exception):
    """Raised when a chat's app record cannot be read, so the commands that name the chat print why."""


def app_record(app: str) -> list[dict]:
    """The desktop app's records whose sessionId is `app`."""
    found = []
    for path in schedules.sessions_dir().glob("*/*/local_*.json"):
        if path.stem != app:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Keep(f"its app record cannot be read: {exc}") from exc
        if isinstance(data, dict) and data.get("sessionId") == app:
            found.append(data)
    if not found:
        raise Keep("its app record cannot be read: none names it")
    return found


def newest_record(app: str) -> dict:
    """The newest of the desktop app's records for the chat `app`. Raises Keep when none can be read."""
    return max(app_record(app), key=lambda r: r.get("lastActivityAt") or 0)


def _when(value) -> float | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def track_agents(row: dict, agents: dict, launched: dict) -> None:
    """Update AGENTS, the (description, start time) of each background agent still running by its id, from one transcript row. LAUNCHED keeps each
    description ever launched, so a resumed agent counts again."""
    attachment = row.get("attachment") or {}
    result = row.get("toolUseResult")
    at = _when(row.get("timestamp")) or 0.0
    if isinstance(result, dict):
        if result.get("status") == "async_launched" and result.get("agentId"):
            launched[result["agentId"]] = str(result.get("description") or "")
            agents[result["agentId"]] = (launched[result["agentId"]], at)
        resumed = result.get("resumedAgentId") or (result.get("pin") or {}).get("id")
        if result.get("success") and resumed in launched:
            agents[resumed] = (launched[resumed], at)
        agents.pop(result.get("task_id"), None)  # TaskStop
    for text in (row.get("content"), attachment.get("prompt"), (row.get("message") or {}).get("content")):
        if isinstance(text, str) and text.startswith("<task-notification>"):
            for ended in re.findall(r"<task-id>([^<]+)</task-id>", text):
                agents.pop(ended, None)


def _ps(*args: str) -> str:
    return subprocess.run(["ps", *args], capture_output=True, text=True, errors="replace", timeout=20, check=True).stdout


def table() -> dict[int, tuple[int, int, str]]:
    """pid -> (parent, process group, program) for each live process."""
    rows = (line.split(None, 4) for line in _ps("-A", "-ww", "-o", "pid=,ppid=,pgid=,state=,comm=").splitlines())
    return {int(r[0]): (int(r[1]), int(r[2]), r[4].strip()) for r in rows if len(r) == 5 and not r[3].startswith("Z")}


def commands() -> dict[int, str]:
    rows = (line.split(None, 1) for line in _ps("-A", "-ww", "-o", "pid=,command=").splitlines())
    return {int(r[0]): r[1] for r in rows if len(r) == 2 and r[0].isdigit()}


def tree(roots: set[int], rows: dict) -> set[int]:
    """`roots`, everything under them and the members of each process group one of those leads."""
    pids, size = set(roots), -1
    while size != len(pids):
        size = len(pids)
        pids |= {pid for pid, (parent, group, _) in rows.items() if parent in pids or group in pids}
    return pids - {os.getpid()}


def work(program: str, command: str, npm_names: set[str] = frozenset()) -> str:
    """What real work a process is, '' for none: judged by the program it runs. The text of an inline shell or Python command is never read, so a loop that
    waits for a validation is not one."""
    if "/" in program and f"{command} ".startswith(f"{program} "):  # a program path can hold a space
        first, words = program, command[len(program):].split()
    else:
        first, *words = command.split() or [""]
    name = Path(first).name.lstrip("-").lower()
    interpreter = name in SHELLS or name.startswith("python") or name == "node"
    if interpreter:
        flags = words[:next((i for i, w in enumerate(words) if not w.startswith("-")), len(words))]
        if name != "node" and any(INLINE.fullmatch(f) for f in flags):
            return ""
        if name == "node" and "--test" in flags:
            return "a test runner"
    else:
        words = [first, *words]
    # Every word of an interpreter's command is looked at, so a script path that holds a space is still found.
    for i, word in enumerate(words if interpreter else words[:1]):
        base, after = Path(word).name, words[i + 1:i + 3]
        if base == "claude":
            return "a Claude session"
        if base == "olivercode" and after[:1] and after[0] in ("land", "drain", "dispatch", "promote"):
            return f"olivercode {after[0]}"
        if base in VALIDATORS:
            return f"the validation script {base}"
        if base in RUNNERS or re.fullmatch(r"test_.+\.py|.+_test\.py", base):
            return f"the test runner {base}"
        script = after[1:] if after[:1] == ["run"] else after
        if base in PACKAGE_TOOLS and script and (CHECK_NAMES.fullmatch(script[0]) or script[0] in npm_names):
            return f"{base} {script[0]}"
        if base in ("go", "cargo", "swift", "make") and after[:1] and CHECK_NAMES.fullmatch(after[0]):
            return f"{base} {after[0]}"
    return ""
