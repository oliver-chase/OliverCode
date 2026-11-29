"""Ends the process of a desktop-app chat that another chat took over (#1613).

`olivercode handoff read` starts `python -m lib.session_reap WRITER` as its own process. It waits up to an hour for the retired writer to be quiet for two
minutes, saves its uncommitted work, then ends its process and the commands under it. It never archives the chat and writes no transcript, app record or
worktree. A chat that is starred, named by an open owner item, typed in after the handoff, mid-turn, running a land, validation or drain, or that cannot be
read keeps running. session-reap.log in the OliverCode home names each chat that is kept or ended, and why. closeHandedOffChats false turns it off.
shortcut: a chat that stays busy past the hour is left running, the follow-on story to #1613 closes older chats.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep, time

from lib import agent_loop, cmd_owner, failure_log, local_config, schedules, usage_sessions, wip

KEY = "closeHandedOffChats"
QUIET = 120  # seconds with no transcript entry before a chat counts as quiet
WAIT = 3600  # seconds one check waits for that
EVERY = 30
GRACE = 5.0  # seconds the processes get to end after each signal
APP_BINARY = re.compile(r"/Claude/claude-code/.+/claude\.app/Contents/MacOS/claude$")
INLINE = re.compile(r"-[A-Za-z]*c[A-Za-z]*")  # a shell's or Python's command given as text
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
VALIDATORS = {"validate.sh", "run-tests.sh", "validate_gates.py", "smoke_runner.py"}
RUNNERS = {"unittest", "pytest", "py.test", "jest", "jest.js", "vitest", "vitest.mjs", "mocha", "playwright", "rspec", "phpunit", "ctest", "tox", "xcodebuild"}
PACKAGE_TOOLS = {"npm", "npm-cli.js", "pnpm", "pnpm.cjs", "yarn", "yarn.js"}
CHECK_NAMES = re.compile(r"(test|validate|check)(:.*)?")


class Keep(Exception):
    """Why a chat keeps running. A final reason ends the check, any other is judged again."""

    def __init__(self, why: str, final: bool = False):
        super().__init__(why)
        self.final = final


def enabled() -> bool:
    try:
        return local_config.setting(KEY) is True
    except (OSError, ValueError):  # an unreadable local file may hold the owner's false, so nothing is ended
        return False


def log_path() -> Path:
    return failure_log.home() / "session-reap.log"


def log(line: str) -> None:
    failure_log.append_private(log_path(), f"{failure_log.stamp()}\t{' '.join(line.split())}\n")
    failure_log.trim(log_path())


def start(writer: str) -> None:
    """Start the check for `writer` as its own process, which outlives this command."""
    if not enabled() or os.environ.get("OLIVERCODE_NO_BACKGROUND"):
        return
    try:
        with os.fdopen(os.open(log_path(), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as out:
            subprocess.Popen([sys.executable, "-m", "lib.session_reap", writer], cwd=Path(__file__).resolve().parents[1],
                             stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
    except OSError as exc:  # the handoff is already read, so the read goes on
        print(f"The check that closes the old chat did not start: {exc}")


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


def _when(value) -> float | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def read_transcript(path: Path, handed_off: float) -> tuple[float, set[str]]:
    """(the time of the last entry, the folders the chat worked in). Raises Keep when a person typed after `handed_off`, a tool call is unanswered, a
    background agent runs, or the file cannot be read."""
    calls: set[str] = set()
    agents: set[str] = set()
    launched: set[str] = set()
    folders: set[str] = set()
    last = 0.0
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.endswith("\n"):
                    raise Keep("it is mid-turn: its transcript is being written")
                row = json.loads(line)
                at = _when(row.get("timestamp"))
                last = max(last, at or 0.0)
                if row.get("cwd"):
                    folders.add(row["cwd"])
                kind = row.get("type")
                attachment = row.get("attachment") or {}
                content = (row.get("message") or {}).get("content")
                origin = (attachment if kind == "attachment" else row).get("origin")
                if kind in ("user", "attachment") and isinstance(origin, dict) and origin.get("kind") == "human" and not row.get("isSidechain"):
                    if at is None or at > handed_off:
                        raise Keep("a person typed in it after the handoff", final=True)
                # Only the conversation's own rows count: an api-request-blob row holds a copy of a message, with calls whose results it never gets.
                blocks = [b for b in content if isinstance(b, dict)] if kind in ("assistant", "user") and isinstance(content, list) else []
                calls |= {b["id"] for b in blocks if b.get("type") == "tool_use"}
                calls -= {b.get("tool_use_id") for b in blocks if b.get("type") == "tool_result"}
                result = row.get("toolUseResult")
                if isinstance(result, dict):
                    if result.get("status") == "async_launched" and result.get("agentId"):
                        launched.add(result["agentId"])
                        agents.add(result["agentId"])
                    resumed = result.get("resumedAgentId") or (result.get("pin") or {}).get("id")
                    if result.get("success") and resumed in launched:
                        agents.add(resumed)
                    agents.discard(result.get("task_id"))  # TaskStop
                for text in (row.get("content"), attachment.get("prompt"), content):
                    if isinstance(text, str) and text.startswith("<task-notification>"):
                        agents -= set(re.findall(r"<task-id>([^<]+)</task-id>", text))
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
        raise Keep(f"its transcript cannot be read: {exc}") from exc
    if calls:
        raise Keep("it is mid-turn: a tool call is unanswered")
    if agents:
        raise Keep("it is mid-turn: a background agent is running")
    if not last:
        raise Keep("its transcript cannot be read: it holds no timed entry")
    return last, folders


def _ps(*args: str) -> str:
    return subprocess.run(["ps", *args], capture_output=True, text=True, errors="replace", timeout=20, check=True).stdout


def table() -> dict[int, tuple[int, int, str]]:
    """pid -> (parent, process group, program) for each live process."""
    rows = (line.split(None, 4) for line in _ps("-A", "-ww", "-o", "pid=,ppid=,pgid=,state=,comm=").splitlines())
    return {int(r[0]): (int(r[1]), int(r[2]), r[4].strip()) for r in rows if len(r) == 5 and not r[3].startswith("Z")}


def commands() -> dict[int, str]:
    rows = (line.split(None, 1) for line in _ps("-A", "-ww", "-o", "pid=,command=").splitlines())
    return {int(r[0]): r[1] for r in rows if len(r) == 2 and r[0].isdigit()}


def environment(pid: int) -> str:
    """The environment of a process, '' when it cannot be read. `ps -E` prints it after the arguments, which are cut off so none is read as a variable."""
    try:
        args = _ps("-ww", "-o", "command=", "-p", str(pid)).rstrip("\n")
        full = _ps("-E", "-ww", "-o", "command=", "-p", str(pid)).rstrip("\n")
    except (OSError, subprocess.SubprocessError):
        return ""
    return full[len(args):].strip() if full.startswith(args) else ""


def chat_processes(app: str, rows: dict) -> set[int]:
    """The app's claude processes whose environment names the chat `app`. One with OLIVERCODE_HEADLESS set is a build and never one."""
    found, unread = set(), []
    for pid, (_, _, program) in rows.items():
        if not APP_BINARY.search(program):
            continue
        env = environment(pid)
        if not env:
            unread.append(pid)
        elif not re.search(r"(?<!\S)OLIVERCODE_HEADLESS=", env) and re.search(rf"(?<!\S)CLAUDE_CODE_HOST_SESSION_ID={re.escape(app)}(?!\S)", env):
            found.add(pid)
    if not found:
        if unread:
            raise Keep(f"its process cannot be read: process {unread[0]} shows no environment")
        raise Keep("no process of it is running", final=True)
    return found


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


def judge(writer: str) -> tuple[set[int], dict, set[str], str]:
    """(the chat's processes, the process table, its folders, its transcript id) when the retired chat `writer` can be ended, else raises Keep."""
    from lib import cmd_handoff  # here, because cmd_handoff imports this module
    if not enabled():
        raise Keep(f"{KEY} is off", final=True)
    retired = cmd_handoff.stored_state()["retired"].get(writer)
    if not retired:
        raise Keep("no chat took it over", final=True)
    app = retired["app"]
    if app == cmd_handoff.app_session():
        raise Keep("it is the chat that read the handoff", final=True)
    records = app_record(app)
    if any(r.get("isStarred") for r in records):
        raise Keep("it is starred", final=True)
    record = max(records, key=lambda r: r.get("lastActivityAt") or 0)
    cli = record.get("cliSessionId") or ""
    if {writer, app, cli} & {i["session"] for i in cmd_owner.open_items()}:
        raise Keep("an open owner item names it", final=True)
    path = usage_sessions.transcript(cli)
    if path is None:
        raise Keep("its transcript cannot be read: there is none")
    last, folders = read_transcript(path, retired["wrote"])
    if time() - last < QUIET:
        raise Keep("it was active in the last 2 minutes")
    rows = table()
    roots = chat_processes(app, rows)
    run = commands()
    own = {record[k] for k in ("cwd", "originCwd", "worktreePath") if record.get(k)}
    npm = {c[-1] for c in (agent_loop.validation_command(f) for f in own) if c and c[0] == "npm"}
    for pid in sorted(tree(roots, rows) - roots):
        found = work(rows[pid][2], run.get(pid, ""), npm)
        if found:
            raise Keep(f"{found} is running under it (process {pid})")
    return roots, rows, own | folders, cli


def save_work(folders: set[str], session: str) -> list[str]:
    """Snapshot every dirty git tree of each repo among `folders`, once per repo."""
    made, covered = [], set()
    for folder in sorted(folders):
        trees = wip.trees(Path(folder)) if Path(folder).is_dir() else []
        if trees and trees[0] not in covered:
            covered |= set(trees)
            made += wip.save(Path(folder), session=session, say=False)
    return made


def stop(roots: set[int], rows: dict) -> list[int]:
    """End the chat's processes and everything under them, the chat first, and return the ones still running."""
    live = {pid: rows[pid][2] for pid in tree(roots, rows)}
    for sig in (signal.SIGTERM, signal.SIGKILL):
        told: set[int] = set()
        deadline = monotonic() + GRACE
        while live and monotonic() < deadline:
            for pid in sorted(set(live) - told, key=lambda p: (p not in roots, p)):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, sig)
            told |= set(live)
            sleep(0.1)
            rows = table()
            same = {pid for pid, program in live.items() if pid in rows and rows[pid][2] == program}  # a reused number is another process
            live = {pid: rows[pid][2] for pid in tree(same, rows)}
    return sorted(live)


def check(writer: str) -> bool:
    """Judge the retired chat `writer` until it can be ended, a final reason keeps it or the wait runs out. True when it was ended."""
    from lib import cmd_handoff
    app = (cmd_handoff.stored_state()["retired"].get(writer) or {}).get("app") or writer
    try:
        name = f'{app} "{app_record(app)[0].get("title", "")}"'
    except Keep:
        name = app
    deadline, said = monotonic() + WAIT, ""
    while True:
        try:
            _, _, folders, cli = judge(writer)
            saved = save_work(folders, cli)
            roots, rows, _, _ = judge(writer)  # again, since the save took time
            left = stop(roots, rows)
            log(f"ended {name}: process {', '.join(map(str, sorted(roots)))} and the commands under it, {len(saved)} work snapshot(s) saved first"
                + (f". Still running: {', '.join(map(str, left))}" if left else ""))
            return not left
        except Keep as keep:
            why, final = str(keep), keep.final
        except Exception as exc:  # whatever fails, a chat that cannot be judged keeps running
            why, final = f"it cannot be judged: {type(exc).__name__}: {exc}", False
        if why != said:
            log(f"kept {name}: {why}")
            said = why
        if final:
            return False
        if monotonic() >= deadline:
            log(f"kept {name}: the check stopped after {WAIT // 60} minutes. Last reason: {why}")
            return False
        sleep(EVERY)


if __name__ == "__main__":
    check(sys.argv[1])
