"""Ends the process of a desktop-app chat that another chat took over (#1613).

`olivercode handoff read` starts `python -m lib.session_reap WRITER` as its own process. It waits up to an hour for the retired writer to be quiet for two
minutes, saves its uncommitted work, then ends its process and the commands under it. It never archives the chat and writes no transcript, app record or
worktree. A chat that is pinned, named by an open owner item, typed in after the handoff, mid-turn, running a land, validation or drain, or that cannot be
read keeps running. A pin is judged again until the wait ends. session-reap.log in the OliverCode home names each chat that is kept or ended, and why.
closeHandedOffChats false turns it off. `judge_closed` is what `olivercode handoff close` asks before it prints a call that archives a retired chat (#1669).
`sweep` is the daily pass of `maintain --fix` (#1636): it judges every handed-off chat once, the retired ones and the older ones whose last handoff write
another chat read, and ends the ones it can. An older chat no one read, or one with no process, is not named. Before a retired chat is ended, its replies
after the handoff are saved to the project's replies file in the OliverCode home, for the next thread to read (#1668).
shortcut: a chat that stays busy past the hour waits for the next daily `maintain --fix`, which ends it once it is quiet.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep, time

from lib import agent_loop, cmd_owner, failure_log, gitfiles, local_config, placement, schedules, usage_sessions, wip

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
NO_PROCESS = "no process of it is running"
ARCHIVED = "it is archived"
HANDOFF_WRITE = re.compile(r"\bhandoff\s+write\b")  # the command of `olivercode handoff write`
HANDOFF_READ = re.compile(r"\bhandoff\s+read\b")
WRITTEN = re.compile(r"^Handoff written: (.+?)\. It is the only ", re.M)  # the first line `write` prints on success
READ = re.compile(r"^Handoff read and deleted: (.+?)\. No copy is kept", re.M)  # the line `read` prints after the handoff


class Keep(Exception):
    """Why a chat keeps running or listed. A final reason ends the wait, any other is judged again. A busy chat is still working."""

    def __init__(self, why: str, final: bool = False, busy: bool = False):
        super().__init__(why)
        self.final = final
        self.busy = busy


def enabled() -> bool:
    try:
        return local_config.setting(KEY) is True
    except (OSError, ValueError):  # an unreadable local file may hold the owner's false, so nothing is ended
        return False


def consent() -> object:
    """The closeHandedOffChats value the user's own file holds, None when it holds none, so a shipped default is never read as a yes. A file that cannot be
    read counts as False."""
    try:
        return local_config.load_local().get(KEY)
    except (OSError, ValueError, AttributeError):
        return False


def log_path() -> Path:
    return failure_log.home() / "session-reap.log"


def log(line: str) -> None:
    failure_log.append_private(log_path(), f"{failure_log.stamp()}\t{' '.join(line.split())}\n")
    failure_log.trim(log_path())


@contextlib.contextmanager
def check_lock(writer: str):
    """Hold the lock one check of `writer` runs under. Yields False, holding nothing, when another process holds it."""
    path = failure_log.home() / f"session-reap-{wip.label_for(writer)}.lock"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600), "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def check_running(writer: str) -> bool:
    with check_lock(writer) as free:
        return not free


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


def all_records() -> list[dict]:
    """Every readable desktop-app record that names a session. A record that cannot be read names no chat to end."""
    found = []
    for path in schedules.sessions_dir().glob("*/*/local_*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("sessionId"):
            found.append(data)
    return found


def _when(value) -> float | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def _text(content) -> str:
    """The text of a tool result's content, which is a string or a list of text blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def handoff_events(path: Path) -> tuple[list[tuple[float, str]], list[tuple[float, str]]]:
    """(each handoff file the transcript wrote with its time, each one it read with its time). Only a Bash result of `handoff write` or `handoff read` that
    printed the success line counts. A line with no 'andoff' is never parsed, and a line that is not JSON is skipped. A file that cannot be read has none."""
    commands: dict[str, str] = {}
    writes, reads = [], []
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "andoff" not in line:
                    continue
                try:
                    row = json.loads(line)
                    content = (row.get("message") or {}).get("content")
                    at = _when(row.get("timestamp"))
                except (ValueError, AttributeError):
                    continue
                if not isinstance(content, list) or at is None:
                    continue
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use":
                        given = block.get("input")
                        commands[block.get("id")] = str(given.get("command", "")) if isinstance(given, dict) else ""
                    elif block.get("type") == "tool_result":
                        command, text = commands.get(block.get("tool_use_id"), ""), _text(block.get("content"))
                        if HANDOFF_WRITE.search(command) and (found := WRITTEN.search(text)):
                            writes.append((at, Path(found.group(1)).name))
                        elif HANDOFF_READ.search(command) and (found := READ.search(text)):
                            reads.append((at, found.group(1)))
    except OSError:
        return [], []
    return writes, reads


def older_chats(skip: set[str]) -> list[tuple[str, float, set[str]]]:
    """(app, the time of its last handoff write, the ids that name it) for each chat not in `skip` whose last write another chat read. A newer write of the
    same project replaces that file, so no read of it counts, and the first read after the write decides: a chat that read its own handoff is not one.
    A chat whose transcript is gone has no write to read and reads nothing, so it keeps running."""
    scanned = []  # (app, cli, writes, reads) for each chat with a transcript
    for record in all_records():
        app, cli = record["sessionId"], record.get("cliSessionId") or ""
        path = usage_sessions.transcript(cli)
        if path is not None:
            writes, reads = handoff_events(path)
            scanned.append((app, cli, writes, reads))
    every_write = [(at, name) for _, _, writes, _ in scanned for at, name in writes]
    found = []
    for app, cli, writes, _ in scanned:
        if not writes or app in skip:
            continue
        at, name = max(writes)
        project = name.split("-handoff-")[0]
        if any(later > at and other.split("-handoff-")[0] == project for later, other in every_write):
            continue
        reads_after = sorted((when, reader) for reader, _, _, reads in scanned for when, read in reads if read == name and when > at)
        if not reads_after or reads_after[0][1] == app:
            continue
        found.append((app, at, {app, cli}))
    return found


def handed_off_chats() -> list[tuple[str, float, set[str]]]:
    """(app, handed off at, the ids that name it) for each chat the daily sweep judges: each retired chat, then each older chat `older_chats` finds. The
    chat that runs this check is never one."""
    from lib import cmd_handoff
    retired = cmd_handoff.stored_state()["retired"]
    chats = [(rec["app"], rec.get("wrote", 0.0), {writer}) for writer, rec in retired.items()
             if isinstance(rec, dict) and rec.get("app")]
    chats += older_chats({app for app, _, _ in chats})
    own = cmd_handoff.app_session()
    return [chat for chat in chats if not (own and chat[0] == own)]


def newest_record(app: str) -> dict:
    """The newest of the desktop app's records for the chat `app`. Raises Keep when none can be read."""
    return max(app_record(app), key=lambda r: r.get("lastActivityAt") or 0)


def chat_name(app: str) -> str:
    """The chat's app id and its title, for the log and the report."""
    try:
        return f'{app} "{app_record(app)[0].get("title", "")}"'
    except Keep:
        return app


def idle(app: str) -> bool:
    """True when no process of the chat `app` runs, so the daily sweep has nothing to end and names nothing."""
    try:
        chat_processes(app, table())
    except Keep as keep:
        return str(keep) == NO_PROCESS
    except (OSError, subprocess.SubprocessError):
        return False
    return False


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


def read_transcript(path: Path, handed_off: float) -> tuple[float, set[str]]:
    """(the time of the last entry, the folders the chat worked in). Raises Keep when a person typed after `handed_off`, a tool call is unanswered, a
    background agent runs, or the file cannot be read."""
    calls: set[str] = set()
    agents: dict = {}
    launched: dict = {}
    folders: set[str] = set()
    last = 0.0
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.endswith("\n"):
                    raise Keep("it is mid-turn: its transcript is being written", busy=True)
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
                track_agents(row, agents, launched)
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
        raise Keep(f"its transcript cannot be read: {exc}") from exc
    if calls:
        raise Keep("it is mid-turn: a tool call is unanswered", busy=True)
    if agents:
        raise Keep("it is mid-turn: a background agent is running", busy=True)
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
        raise Keep(NO_PROCESS, final=True)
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


def retired_record(writer: str) -> dict:
    """What `read` recorded about the retired chat `writer`, {} for a chat no other chat took over. The record `close` keeps outlasts the newest entries."""
    from lib import cmd_handoff  # here, because cmd_handoff imports this module
    state = cmd_handoff.stored_state()
    return state["retired"].get(writer) or state["closes"].get(writer) or {}


def judge(writer: str) -> tuple[set[int], dict, set[str], str]:
    """(the chat's processes, the process table, its folders, its transcript id) when the retired chat `writer` can be ended, else raises Keep."""
    from lib import cmd_handoff  # here, because cmd_handoff imports this module
    if not enabled():
        raise Keep(f"{KEY} is off", final=True)
    retired = retired_record(writer)
    if not retired:
        raise Keep("no chat took it over", final=True)
    if retired["app"] == cmd_handoff.app_session():
        raise Keep("it is the chat that read the handoff", final=True)
    return judge_chat(retired["app"], retired["wrote"], {writer})


def protections(app: str, handed_off: float, names: set[str]) -> tuple[dict, str, set[str]]:
    """(the app record, the transcript id, the folders it worked in) when nothing about the chat `app`, handed off at `handed_off`, protects it, whether or not
    a process of it runs, else raises Keep. `names` are the other ids the owner queue may name the chat by."""
    records = app_record(app)
    if any(r.get("isStarred") for r in records):
        raise Keep("it is pinned")  # not final: the pin can go before the wait ends (#1669)
    record = max(records, key=lambda r: r.get("lastActivityAt") or 0)
    cli = record.get("cliSessionId") or ""
    if (names | {app, cli}) & {i["session"] for i in cmd_owner.open_items()}:
        raise Keep("an open owner item names it", final=True)
    path = usage_sessions.transcript(cli)
    if path is None:
        raise Keep("its transcript cannot be read: there is none")
    last, folders = read_transcript(path, handed_off)
    if time() - last < QUIET:
        raise Keep("it was active in the last 2 minutes", busy=True)
    return record, cli, folders


def judge_chat(app: str, handed_off: float, names: set[str]) -> tuple[set[int], dict, set[str], str]:
    """(the chat's processes, the process table, its folders, its transcript id) when the chat `app`, handed off at `handed_off`, can be ended, else raises
    Keep. `names` are the other ids the owner queue may name the chat by."""
    record, cli, folders = protections(app, handed_off, names)
    rows = table()
    roots = chat_processes(app, rows)
    run = commands()
    own = {record[k] for k in ("cwd", "originCwd", "worktreePath") if record.get(k)}
    npm = {c[-1] for c in (agent_loop.validation_command(f) for f in own) if c and c[0] == "npm"}
    for pid in sorted(tree(roots, rows) - roots):
        found = work(rows[pid][2], run.get(pid, ""), npm)
        if found:
            raise Keep(f"{found} is running under it (process {pid})", busy=True)
    return roots, rows, own | folders, cli


def nested(app: str) -> str:
    """The first chat the app's records show nested under the chat `app` and not archived, as its id and title, '' for none."""
    for record in all_records():
        parent = record.get("spawnedFrom")
        if (isinstance(parent, dict) and parent.get("sessionId") == app and parent.get("sideSession") is True
                and record.get("lineageDetached") is not True and record.get("isArchived") is not True):
            return f'{record["sessionId"]} "{record.get("title", "")}"'
    return ""


def at_risk(folder: str, worktree: str) -> str:
    """What an archive could lose, naming its folder, '' for nothing: uncommitted work in the handoff folder or the chat's worktree, and in that worktree
    a local file git ignores or a commit no branch on origin holds.
    shortcut: origin's branches as the last fetch left them, fetch first if a branch deleted on origin ever matters."""
    from lib import cmd_handoff  # here, because cmd_handoff imports this module
    if folder and cmd_handoff.uncommitted(Path(folder)):
        return f"{folder} holds uncommitted git changes"
    if not worktree or not Path(worktree).is_dir():
        return ""
    status = gitfiles.run(Path(worktree), "status", "--short", "--ignored", timeout=30)
    ahead = gitfiles.run(Path(worktree), "rev-list", "--max-count=1", "HEAD", "--not", "--remotes=origin", timeout=30)
    if status.returncode or ahead.returncode:
        return f"git cannot read {worktree}"
    if any(not line.startswith("!!") or placement.LOCAL_ONLY.search(line[3:]) for line in status.stdout.splitlines() if line.strip()):
        return f"{worktree} holds uncommitted changes or an ignored local file"
    if ahead.stdout.strip():
        return f"{worktree} holds a commit that no branch on origin has"
    return ""


def judge_closed(writer: str, retired: dict) -> None:
    """Return when the calls that archive the retired chat `writer` may be printed, else raise Keep. It ends no process: while one is left, it raises why."""
    if consent() is not True:
        raise Keep(f"{KEY} is not saved as true", final=True)
    app, handed_off = retired["app"], retired["wrote"]
    if newest_record(app).get("isArchived") is True:
        raise Keep(ARCHIVED, final=True)
    record, _, _ = protections(app, handed_off, {writer})
    if not idle(app):
        try:
            judge_chat(app, handed_off, {writer})
        except Keep as keep:
            if str(keep) != NO_PROCESS:
                raise
        raise Keep("its process is still running", busy=True)
    if child := nested(app):
        raise Keep(f"{child} is still nested under it")
    if why := at_risk(retired.get("folder", ""), record.get("worktreePath", "")):
        raise Keep(why, final=True)


def save_work(folders: set[str], session: str) -> list[str]:
    """Snapshot every dirty git tree of each repo among `folders`, once per repo."""
    made, covered = [], set()
    for folder in sorted(folders):
        trees = wip.trees(Path(folder)) if Path(folder).is_dir() else []
        if trees and trees[0] not in covered:
            covered |= set(trees)
            made += wip.save(Path(folder), session=session, say=False)
    return made


def replies_path(project: str) -> Path:
    """The file that holds what the last retired thread of `project` said after its handoff, in the OliverCode home (#1668)."""
    return failure_log.home() / f"handoff-replies-{project}.md"


def replies_after(path: Path, handed_off: float) -> list[str]:
    """The text of each reply the chat wrote after `handed_off`, in order. A line that is not JSON is skipped, and a file that cannot be read has none."""
    texts = []
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("type") != "assistant" or row.get("isSidechain"):
                    continue
                message = row.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                at = _when(row.get("timestamp"))
                if at is None or at <= handed_off or not isinstance(content, list):
                    continue
                texts += [b["text"].strip() for b in content
                          if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip()]
    except OSError:
        return []
    return texts


def save_replies(retired: dict, cli: str) -> int:
    """Write the replies the retired chat gave after its handoff to its project's replies file, replacing the last one, and return how many were saved.
    Nothing is saved when the record names no project, the chat replied nothing after its handoff, or a later handoff of the same project was read,
    since that handoff's file is the newer one (#1668)."""
    from lib import cmd_handoff  # here, because cmd_handoff imports this module
    project, handed_off = retired.get("project"), retired.get("wrote")
    if not project or not isinstance(handed_off, (int, float)):
        return 0
    if any(isinstance(rec, dict) and rec.get("project") == project and rec.get("wrote", 0) > handed_off for rec in cmd_handoff.stored_state()["retired"].values()):
        return 0
    path = usage_sessions.transcript(cli)
    texts = replies_after(path, handed_off) if path else []
    if texts:
        failure_log.write_private(replies_path(project), f"Replies from the last {project} thread after its handoff, saved {failure_log.stamp()}:\n\n"
                                  + "\n\n".join(texts) + "\n")
    return len(texts)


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


def end(judged: Callable[[], tuple], name: str, retired: dict | None = None) -> tuple[list[int], list[int]]:
    """Save the chat's work, judge it again since the save took time, save its replies after the handoff when `retired` is its record, end its processes
    and log it. Returns the processes still running and the ones ended."""
    _, _, folders, cli = judged()
    saved = save_work(folders, cli)
    roots, rows, _, _ = judged()
    found = tree(roots, rows)
    replies = save_replies(retired or {}, cli)
    left = stop(roots, rows)
    log(f"ended {name}: process {', '.join(map(str, sorted(roots)))} and the commands under it, {len(saved)} work snapshot(s) saved first"
        + (f", {replies} repl{'y' if replies == 1 else 'ies'} after the handoff saved" if replies else "")
        + (f". Still running: {', '.join(map(str, left))}" if left else ""))
    return left, sorted(found - set(left))


def sweep(fix: bool) -> list[tuple[str, str]]:
    """Judge each handed-off chat once, for the daily `maintain`: (state, text) for each chat it names. With `fix` a chat that can be judged is ended, else
    it is only said to be ended. States: ended, stuck (still running after the stop), would, kept (with why). A stuck chat with some processes ended also
    gets an ended line that names them (#1637). Nothing runs when the setting is off (#1636)."""
    if not enabled():
        return []
    from lib import cmd_handoff
    retired = {rec["app"]: rec for rec in cmd_handoff.stored_state()["retired"].values() if isinstance(rec, dict) and rec.get("app")}
    found = []
    for app, handed_off, names in handed_off_chats():
        if idle(app):
            continue
        name = chat_name(app)
        try:
            if not fix:
                judge_chat(app, handed_off, names)
                found.append(("would", f"{name} would be ended (run with --fix)"))
                continue
            left, ended = end(lambda: judge_chat(app, handed_off, names), name, retired.get(app))
            if not left:
                found.append(("ended", f"ended {name}"))
                continue
            found.append(("stuck", f"{name} is still running: process {', '.join(map(str, left))}"))
            if ended:
                found.append(("ended", f"ended process {', '.join(map(str, ended))} of {name}"))
        except Keep as keep:
            found.append(("kept", f"kept {name}: {keep}"))
        except Exception as exc:  # whatever fails, a chat that cannot be judged keeps running
            found.append(("kept", f"kept {name}: it cannot be judged: {type(exc).__name__}: {exc}"))
    for state, text in found:
        if state == "kept":
            log(text)
    return found


def check(writer: str) -> bool:
    """Judge the retired chat `writer` until it can be ended, a final reason keeps it or the wait runs out. True when it was ended."""
    record = retired_record(writer)
    app = record.get("app") or writer
    name = chat_name(app)
    deadline, said = monotonic() + WAIT, ""
    while True:
        try:
            return not end(lambda: judge(writer), name, record)[0]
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
    with check_lock(sys.argv[1]) as free:
        if free:
            check(sys.argv[1])
