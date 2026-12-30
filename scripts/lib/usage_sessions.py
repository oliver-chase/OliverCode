"""Finds the transcripts under ~/.claude/projects, for the scheduled-task spend report (#782), and sums one inside a time window for a chat landing (#1533), a timed-out headless run (#1553) and the heads down report (#1608), pricing chat replies from RATES (#1661).
It also prices each session's replies since midnight for the daily spend warning, reading only what is new (#1815)."""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

from lib.local_config import claude_dir


def transcript(cli_id: str, projects: Path | None = None) -> Path | None:
    projects = projects or claude_dir() / "projects"
    return next(projects.glob(f"*/{cli_id}.jsonl"), None) if cli_id and projects.is_dir() else None


TOKENS = {"input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_input_tokens", "cache_write": "cache_creation_input_tokens"}


RATES_DATE = "2026-12-25"  # when RATES was last checked. Check it against the published prices, since it goes stale when they change
# US dollars per million tokens: (input, output, cache read). Taken from Claude Code's changelog and, except Fable's, matched to the costs the CLI reported,
# as was the 1 hour cache write multiple. No reported cost has covered the 5 minute one.
RATES = {"claude-fable-5-2": (8, 40, 0.20), "claude-opus-5-5": (4, 20, 0.20), "claude-opus-5-6": (4, 20, 0.20), "claude-sonnet-5-5": (2, 10, 0.10), "claude-sonnet-5-6": (2, 10, 0.10), "claude-haiku-5-5": (0.10, 0.50, 0.01)}
LONG_RATES = {"claude-haiku-5-5": (100_000, (0.50, 2.50, 0.05))}  # model -> (prompt tokens, the rates of a call with a longer prompt)
WRITE_5M, WRITE_1H = 1.25, 2  # a cache write costs this many times the input rate, by how long the cache keeps it
IDLE_SECONDS = 600  # a longer gap between two replies is waiting, not work: no foreground command runs longer


def price(message: dict) -> float | None:
    """The API-price dollars of one reply's usage, its input, output, cache reads and cache writes each priced apart, or None when RATES holds no rate for it."""
    usage, model = message["usage"], message.get("model")
    used = {key: int(usage.get(field) or 0) for key, field in TOKENS.items()}
    rates = RATES.get(model)
    if not rates or usage.get("speed") not in (None, "standard"):
        return None
    longer = LONG_RATES.get(model)
    if longer and used["input"] + used["cache_read"] + used["cache_write"] > longer[0]:
        rates = longer[1]
    into, out, read = rates
    hour = int((usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0)  # a write that names no time is the 5 minute default
    writes = (used["cache_write"] - hour) * WRITE_5M + hour * WRITE_1H
    return (used["input"] * into + used["output"] * out + used["cache_read"] * read + writes * into) / 1_000_000


READ_BLOCK = 1 << 16


def _reversed_lines(f):
    f.seek(0, os.SEEK_END)
    pos, rest = f.tell(), b""
    while pos > 0:
        step = min(READ_BLOCK, pos)
        pos -= step
        f.seek(pos)
        lines = (f.read(step) + rest).split(b"\n")
        rest = lines.pop(0)
        yield from reversed(lines)
    yield rest


def json_objects(lines):
    """The JSON objects among LINES, in order. A line that is not one is skipped."""
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            yield row


def rows(path: Path, newest_first: bool = False):
    """Each JSON object line of a transcript, in order or newest first; a line still being written or of another shape is skipped. Raises OSError."""
    with path.open("rb") as f:
        yield from json_objects(_reversed_lines(f) if newest_first else f)


def messages(path: Path):
    """(time in epoch seconds, message, the folder it ran in) for each assistant line of a transcript that records usage, read a line at a time. Raises OSError."""
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if found := reply_in(line):
                yield found


def iso_epoch(text: str) -> float:
    """The epoch seconds of an ISO time whose "Z" means UTC. Raises ValueError, TypeError or AttributeError when TEXT is not one."""
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


SHAPE_ERRORS = (ValueError, KeyError, TypeError, AttributeError)  # what a row of another shape raises when read


def epoch(row: dict) -> float | None:
    """The epoch seconds of a row's time, or None when the row has none or it is not an ISO time."""
    try:
        return iso_epoch(row["timestamp"])
    except SHAPE_ERRORS:
        return None


def reply_in(line: str, chats_only: bool = False) -> tuple | None:
    """What `messages` gives for one transcript line, or None for any other line. CHATS_ONLY also drops a subagent's reply and a headless run's."""
    if '"usage"' not in line:  # most lines hold none, and parsing them all would take most of a report's time
        return None
    try:
        row = json.loads(line)
        at, message = epoch(row), row["message"]
        if at is None or row.get("type") != "assistant" or not isinstance(message["usage"], dict):
            return None
        if chats_only and (row.get("isSidechain") or row.get("entrypoint") == "sdk-cli"):
            return None
        return at, message, str(row.get("cwd") or "")
    except SHAPE_ERRORS:
        return None


def compaction(row: dict) -> tuple | None:
    """(trigger, tokens before, uuid) of a compact_boundary row, or None for any other row."""
    if row.get("type") != "system" or row.get("subtype") != "compact_boundary":
        return None
    meta = row.get("compactMetadata") or {}
    return meta.get("trigger"), meta.get("preTokens"), row.get("uuid")


def agent_events(row: dict, agents: dict, launched: dict) -> None:
    """Update AGENTS, the (description, start time) of each background agent still running by its id, from one transcript row.
    LAUNCHED keeps each description ever launched, so a resumed agent counts again."""
    attachment = row.get("attachment") or {}
    result = row.get("toolUseResult")
    at = epoch(row) or 0.0
    if isinstance(result, dict):
        if result.get("status") == "async_launched" and result.get("agentId"):
            launched[result["agentId"]] = str(result.get("description") or "")
            agents[result["agentId"]] = (launched[result["agentId"]], at)
        resumed = result.get("resumedAgentId") or (result.get("pin") or {}).get("id")
        if result.get("success") and resumed in launched:
            agents[resumed] = (launched[resumed], at)
        agents.pop(result.get("task_id"), None)  # TaskStop
    for text in (row.get("content"), attachment.get("prompt"),
                 (row.get("message") or {}).get("content")):
        if isinstance(text, str) and text.startswith("<task-notification>"):
            for ended in re.findall(r"<task-id>([^<]+)</task-id>", text):
                agents.pop(ended, None)


def typed(row: dict) -> list[str]:
    """The text of each text block of a user row that is not isMeta (a loaded skill or injected text), or [] for any other row."""
    message = row.get("message")
    if not isinstance(message, dict) or message.get("role") != "user" or row.get("isMeta"):
        return []
    if isinstance(message.get("content"), str):
        return [message["content"]]
    return [str(b.get("text") or "") for b in blocks(row) if b.get("type") == "text"]


def blocks(row: dict) -> list[dict]:
    """The content blocks of a row, dict blocks only, or [] when it has no list of them."""
    message = row.get("message", row)
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def subagents(path: Path) -> list[Path]:
    """The subagent transcripts of a session transcript: the files under its `subagents` folder, in order."""
    return sorted((path.with_suffix("") / "subagents").glob("**/*.jsonl"))


def usage_between(path: Path, start: float, end: float, counted: tuple[float, float] | None = None, seen: set | None = None) -> dict:
    """The input, output, cache_read and cache_write tokens of the assistant messages in a transcript written from START to END (epoch seconds) and outside COUNTED, a span an earlier landing summed (#1621), and the model of the last one ("" when none was summed).
    A message counts once, at the time of its first line, and one SEEN set passed across several files counts each id once."""
    total, seen, model = dict.fromkeys(TOKENS, 0), set() if seen is None else seen, ""
    try:
        for at, message, _ in messages(path):
            if message.get("id"):
                if message["id"] in seen:
                    continue
                seen.add(message["id"])
            if not start <= at <= end or (counted and counted[0] <= at <= counted[1]):
                continue
            model = message.get("model") or model
            for key, field in TOKENS.items():
                total[key] += int(message["usage"].get(field) or 0)
    except OSError:
        return {**dict.fromkeys(TOKENS, 0), "model": ""}
    return {**total, "model": model}


TEST_COMMAND = re.compile(r"\b(pytest|unittest|smoke_runner|run-tests|vitest|jest|cargo test|go test|(npm|pnpm|yarn) (run )?test|make test)\b|\btests?/")


def test_seconds(path: Path, start: float, end: float) -> tuple[int, int] | None:
    """(seconds the Bash test commands ran, active seconds) of a transcript from START to END, or None when it cannot be read.
    A command runs from its call row to its result row. Active time is the gaps between rows, less any gap over IDLE_SECONDS that is not a command's wait."""
    calls, tests, active, last = {}, 0.0, 0.0, None
    try:
        for row in rows(path):
            at = epoch(row)
            if at is None or not start <= at <= end:
                continue
            for block in blocks(row):
                if block.get("type") == "tool_use" and block.get("name") == "Bash" and TEST_COMMAND.search(str((block.get("input") or {}).get("command"))):
                    calls[block.get("id")] = at
                elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                    tests += at - calls.pop(block["tool_use_id"])
            waited = any(b.get("type") == "tool_result" for b in blocks(row))
            if last is not None and (at - last <= IDLE_SECONDS or waited):
                active += at - last
            last = at
    except OSError:
        return None
    return int(tests), int(active)


def recent(projects: Path, oldest: float, earliest: list, failed: list):
    """Each transcript under PROJECTS last written at OLDEST or later. An older one only lowers EARLIEST[0] to its write time, and a file or folder that cannot be read
    adds its error to FAILED."""
    for folder, _, names in os.walk(projects, onerror=failed.append) if projects.exists() else []:
        for path in (Path(folder) / name for name in names if name.endswith(".jsonl")):
            try:
                changed = path.stat().st_mtime
            except OSError as err:
                failed.append(err)
                continue
            if changed < oldest:
                earliest[0] = min(earliest[0], changed)
            else:
                yield path


def _window_of(windows: list[tuple[float, float]], at: float) -> int | None:
    """The index of the (start, end) window holding AT, start included and end not, or None."""
    return next((i for i, (start, end) in enumerate(windows) if start <= at < end), None)


def session_of(path: Path) -> str:
    """The session a transcript belongs to: its own name, or for a subagent the folder that holds `subagents`."""
    return path.parts[path.parts.index("subagents") - 1] if "subagents" in path.parts else path.stem


def split_in(windows: list[tuple[float, float]], logged: set[str], repo_of, projects: Path | None = None) -> tuple[list[dict], set, float | None, int]:
    """For each (start, end) window, {"chats": {repo: {"time": [], "tokens": [], "dollars": []}}, "seconds": {session: seconds}}: a chat is every session not in LOGGED, its subagents included, counted under REPO_OF(its folder), and a reply with no rate adds None to dollars.
    A LOGGED session gives its seconds only; also the sessions with a transcript written since the first window began, the earliest time the transcripts cover (None when none) and how many files or folders could not be read."""
    projects = projects or claude_dir() / "projects"
    found = [{"chats": {}, "seconds": {}} for _ in windows]
    owner, earliest, failed = {}, [float("inf")], []
    found_recent = list(recent(projects, min(start for start, _ in windows), earliest, failed))
    for path in sorted(found_recent, key=lambda p: (session_of(p) not in logged, str(p))):
        session, last = session_of(path), None
        try:
            for at, message, cwd in messages(path):
                earliest[0] = min(earliest[0], at)
                mid = message.get("id")
                first = not mid or mid not in owner
                if not first and owner[mid] != path:  # a copy another transcript already counted
                    continue
                owner[mid] = path
                at_window = _window_of(windows, at)
                gap = at - last[0] if last and last[1] == at_window and 0 <= at - last[0] <= IDLE_SECONDS else 0
                last = at, at_window
                if at_window is None:
                    continue
                if session in logged:
                    seconds = found[at_window]["seconds"]
                    seconds[session] = seconds.get(session, 0) + gap
                    continue
                used = sum(int(message["usage"].get(field) or 0) for field in TOKENS.values())
                repo = repo_of(cwd)
                if repo and used:  # a reply with no token is one the CLI wrote itself
                    part = found[at_window]["chats"].setdefault(repo, {"time": [], "tokens": [], "dollars": []})
                    part["time"].append(gap)
                    if first:
                        part["tokens"].append(used)
                        part["dollars"].append(price(message))
        except OSError as err:
            failed.append(err)
    return found, {session_of(path) for path in found_recent}, earliest[0] if earliest[0] < float("inf") else None, len(failed)


def day_spend(state: dict, since: float, seconds: float) -> tuple[dict, bool]:
    """(state, partial): STATE with the API-price dollars of each session's replies written at SINCE or later, under "sessions" (#1815); it reads only what each transcript gained since the call that made STATE, counts a message id once, and stops after SECONDS of reading.
    A STATE of another SINCE starts empty, and partial is True when it stopped early, a file or folder cannot be read or a reply has no rate, whose model STATE lists under "unpriced"."""
    projects = claude_dir() / "projects"
    if state.get("since") != since:
        state = {"since": since, "read": {}, "seen": {}, "sessions": {}, "unpriced": []}
    if not isinstance(state["unpriced"], list):  # a state saved before models were named
        state["unpriced"] = []
    failed, late = [], False
    found_recent = list(recent(projects, since, [since], failed))
    deadline = time.monotonic() + seconds
    for path in found_recent:
        key = str(path)
        try:
            done = state["read"].get(key, 0)
            if path.stat().st_size == done:
                continue
            with path.open("rb") as fh:
                fh.seek(done)
                for line in fh:
                    late = time.monotonic() >= deadline
                    if late or not line.endswith(b"\n"):  # a line with no end is still being written
                        break
                    state["read"][key] = done = done + len(line)
                    at, message, _ = reply_in(line.decode("utf-8", errors="replace")) or (None, None, None)
                    if at is None or at < since or message.get("id") in state["seen"]:
                        continue
                    if message.get("id"):
                        state["seen"][message["id"]] = 0
                    if not any(message["usage"].get(field) for field in TOKENS.values()):  # a reply with no token is one the CLI wrote itself
                        continue
                    dollars = price(message)
                    if dollars is None and message.get("model") not in state["unpriced"]:
                        state["unpriced"].append(message.get("model"))
                    session = session_of(path)
                    state["sessions"][session] = state["sessions"].get(session, 0) + (dollars or 0)
        except OSError as err:
            failed.append(err)
        if late:
            break
    return state, bool(late or failed or state["unpriced"])

