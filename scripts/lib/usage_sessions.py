"""Finds the transcripts under ~/.claude/projects, for the scheduled-task spend report (#782), and sums one inside a time window for a chat landing (#1533) and a timed-out headless run (#1553),
or all of them inside each of several windows for `status usage` (#1608). For a window's split it prices chat replies from RATES and times each session (#1661).
It also prices each session's replies since midnight for the daily spend warning, reading only what is new (#1815), and counts each window's chat steps
and summaries for `status usage` (#1817)."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

from lib.local_config import claude_dir


def transcript(cli_id: str, projects: Path | None = None) -> Path | None:
    projects = projects or claude_dir() / "projects"
    for f in projects.glob(f"*/{cli_id}.jsonl") if cli_id and projects.is_dir() else []:
        return f
    return None


TOKENS = {"input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_input_tokens", "cache_write": "cache_creation_input_tokens"}


RATES_DATE = "2026-11-29"  # when RATES was last checked. Check it against the published prices, since it goes stale when they change
# US dollars per million tokens: (input, output, cache read). Taken from Claude Code's changelog and, except Fable's, matched to the costs the CLI reported,
# as was the 1 hour cache write multiple. No reported cost has covered the 5 minute one.
RATES = {"claude-fable-5-2": (8, 40, 0.20), "claude-opus-5-5": (4, 20, 0.20), "claude-sonnet-5-5": (2, 10, 0.10), "claude-haiku-5-5": (0.10, 0.50, 0.01)}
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


def messages(path: Path):
    """(time in epoch seconds, message, the folder it ran in) for each assistant line of a transcript that records usage, read a line at a time. Raises OSError."""
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if found := _reply_in(line):
                yield found


def iso_epoch(text: str) -> float:
    """The epoch seconds of an ISO time whose "Z" means UTC. Raises ValueError, TypeError or AttributeError when TEXT is not one."""
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _reply_in(line: str) -> tuple | None:
    """What `messages` gives for one transcript line, or None for any other line."""
    if '"usage"' not in line:  # most lines hold none, and parsing them all would take most of a report's time
        return None
    try:
        row = json.loads(line)
        at = iso_epoch(row["timestamp"])
        message = row["message"]
        found = row.get("type") == "assistant" and isinstance(message["usage"], dict)
        return (at, message, str(row.get("cwd") or "")) if found else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def _add(total: dict, message: dict) -> None:
    for key, field in TOKENS.items():
        total[key] += int(message["usage"].get(field) or 0)


def usage_between(path: Path, start: float, end: float, counted: tuple[float, float] | None = None, seen: set | None = None) -> dict:
    """The input, output, cache_read and cache_write tokens of the assistant messages in a transcript written from START to END (epoch seconds) and outside COUNTED, a span
    an earlier landing summed (#1621), and the model of the last one ("" when none was summed). A message counts once, at the time of its first line, so one whose later
    lines pass a window's edge is not summed again. Pass one SEEN set to count each id once across several files."""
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
            _add(total, message)
    except OSError:
        return {**dict.fromkeys(TOKENS, 0), "model": ""}
    return {**total, "model": model}


def _recent(projects: Path, oldest: float, earliest: list, failed: list):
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


def summaries(path: Path) -> list[float]:
    """The time of each summary Claude Code wrote into a transcript in place of older messages: its compact boundary lines (#1817). Raises OSError."""
    times = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"compact_boundary"' in line:
                try:
                    times.append(iso_epoch(json.loads(line)["timestamp"]))
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
    return times


def _window_of(windows: list[tuple[float, float]], at: float) -> int | None:
    """The index of the (start, end) window holding AT, start included and end not, or None."""
    return next((i for i, (start, end) in enumerate(windows) if start <= at < end), None)


def usage_in(windows: list[tuple[float, float]], projects: Path | None = None, logged: set | frozenset = frozenset()) -> tuple[list[dict], list[dict], float | None, int]:
    """Every transcript on this computer summed inside each (start, end) window, start included and end not: the four token counts, each message id once across
    all files, since a resumed session copies earlier messages into its own. Also each window's chat figures, for the sessions not in LOGGED (the builders):
    {"steps": replies that record tokens, "priced": those with a rate, "dollars": their API-price dollars, "summaries": compact boundaries (#1817)}. Also the
    earliest time the transcripts cover, None when there are none, and how many files or folders could not be read. A file last written before every window
    is not opened. A builder's copy of a message is counted first, so a chat holding the same message adds nothing."""
    projects = projects or claude_dir() / "projects"
    totals = [dict.fromkeys(TOKENS, 0) for _ in windows]
    chats = [{"steps": 0, "priced": 0, "dollars": 0.0, "summaries": 0} for _ in windows]
    seen, earliest, failed = set(), [float("inf")], []
    for path in sorted(_recent(projects, min(start for start, _ in windows), earliest, failed), key=lambda p: _session(p) not in logged):
        builder = _session(path) in logged
        try:
            for at, message, _ in messages(path):
                earliest[0] = min(earliest[0], at)
                i = _window_of(windows, at)
                if i is None or (message.get("id") and message["id"] in seen):
                    continue
                seen.add(message.get("id"))
                _add(totals[i], message)
                if not builder and any(message["usage"].get(field) for field in TOKENS.values()):  # a reply with no token is one the CLI wrote itself
                    chat, dollars = chats[i], price(message)
                    chat["steps"] += 1
                    if dollars is not None:
                        chat["priced"], chat["dollars"] = chat["priced"] + 1, chat["dollars"] + dollars
            for at in () if builder else summaries(path):
                i = _window_of(windows, at)
                if i is not None:
                    chats[i]["summaries"] += 1
        except OSError as err:
            failed.append(err)
    return totals, chats, earliest[0] if earliest[0] < float("inf") else None, len(failed)


def _session(path: Path) -> str:
    """The session a transcript belongs to: its own name, or for a subagent the folder that holds `subagents`."""
    return path.parts[path.parts.index("subagents") - 1] if "subagents" in path.parts else path.stem


def split_in(windows: list[tuple[float, float]], logged: set[str], repo_of, projects: Path | None = None) -> tuple[list[dict], set, float | None, int]:
    """For each (start, end) window, {"chats": {repo: {"time": [], "tokens": [], "dollars": []}}, "seconds": {session: seconds}}. A chat is every session not in
    LOGGED, its subagents included. Each of its replies counts under REPO_OF(its folder), and one in no repo is left out; a reply with no rate adds None to
    dollars. A LOGGED session gives its seconds only, since the run log holds its tokens and cost. Seconds are the gaps between a transcript's replies up to
    IDLE_SECONDS. A message counts once, under a LOGGED session when one holds it. Also the sessions with a transcript written since the first window began, then
    the time and failures
    that usage_in returns."""
    projects = projects or claude_dir() / "projects"
    found = [{"chats": {}, "seconds": {}} for _ in windows]
    owner, earliest, failed = {}, [float("inf")], []
    recent = list(_recent(projects, min(start for start, _ in windows), earliest, failed))
    for path in sorted(recent, key=lambda p: (_session(p) not in logged, str(p))):
        session, last = _session(path), None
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
    return found, {_session(path) for path in recent}, earliest[0] if earliest[0] < float("inf") else None, len(failed)


def day_spend(state: dict, since: float, seconds: float, projects: Path | None = None) -> tuple[dict, bool]:
    """(state, partial): STATE with the API-price dollars of each session's replies written at SINCE or later, under "sessions" (#1815). It reads only what each
    transcript gained since the call that made STATE, counts a message id once, and stops after SECONDS of reading, so the next call goes on from there. A STATE of
    another SINCE starts empty. Partial when it stopped early, a file or folder cannot be read or a reply has no rate."""
    projects = projects or claude_dir() / "projects"
    if state.get("since") != since:
        state = {"since": since, "read": {}, "seen": {}, "sessions": {}, "unpriced": False}
    failed, late = [], False
    recent = list(_recent(projects, since, [], failed))
    deadline = time.monotonic() + seconds
    for path in recent:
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
                    at, message, _ = _reply_in(line.decode("utf-8", errors="replace")) or (None, None, None)
                    if at is None or at < since or message.get("id") in state["seen"]:
                        continue
                    if message.get("id"):
                        state["seen"][message["id"]] = 0
                    if not any(message["usage"].get(field) for field in TOKENS.values()):  # a reply with no token is one the CLI wrote itself
                        continue
                    dollars = price(message)
                    state["unpriced"] |= dollars is None
                    session = _session(path)
                    state["sessions"][session] = state["sessions"].get(session, 0) + (dollars or 0)
        except OSError as err:
            failed.append(err)
        if late:
            break
    return state, bool(late or failed or state["unpriced"])

