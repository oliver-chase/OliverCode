"""Finds the transcripts under ~/.claude/projects, for the scheduled-task spend report (#782), and sums one inside a time window for a chat landing (#1533) and a timed-out headless run (#1553),
or all of them inside each of several windows for `status usage` (#1608)."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from lib.local_config import claude_dir


def transcript(cli_id: str, projects: Path | None = None) -> Path | None:
    projects = projects or claude_dir() / "projects"
    for f in projects.glob(f"*/{cli_id}.jsonl") if cli_id and projects.is_dir() else []:
        return f
    return None


TOKENS = {"input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_input_tokens", "cache_write": "cache_creation_input_tokens"}


def messages(path: Path):
    """(time in epoch seconds, message) for each assistant line of a transcript that records usage, read a line at a time. Raises OSError."""
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"usage"' not in line:  # most lines hold none, and parsing them all would take most of a report's time
                continue
            try:
                row = json.loads(line)
                at = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
                message = row["message"]
                found = row.get("type") == "assistant" and isinstance(message["usage"], dict)
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if found:
                yield at, message


def _add(total: dict, message: dict) -> None:
    for key, field in TOKENS.items():
        total[key] += int(message["usage"].get(field) or 0)


def usage_between(path: Path, start: float, end: float, counted: tuple[float, float] | None = None, seen: set | None = None) -> dict:
    """The input, output, cache_read and cache_write tokens of the assistant messages in a transcript written from START to END (epoch seconds) and outside COUNTED, a span
    an earlier landing summed (#1621), and the model of the last one ("" when none was summed). A message counts once, at the time of its first line, so one whose later
    lines pass a window's edge is not summed again. Pass one SEEN set to count each id once across several files."""
    total, seen, model = dict.fromkeys(TOKENS, 0), set() if seen is None else seen, ""
    try:
        for at, message in messages(path):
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


def usage_in(windows: list[tuple[float, float]], projects: Path | None = None) -> tuple[list[dict], float | None, int]:
    """Every transcript on this computer summed inside each (start, end) window, start included and end not: the four token counts, each message id once across
    all files, since a resumed session copies earlier messages into its own. Also the earliest time the transcripts cover, None
    when there are none, and how many files or folders could not be read. A file last written before every window is not opened."""
    projects = projects or claude_dir() / "projects"
    totals = [dict.fromkeys(TOKENS, 0) for _ in windows]
    seen, times, failed = set(), [], []
    oldest = min(start for start, _ in windows)
    for folder, _, names in os.walk(projects, onerror=failed.append) if projects.exists() else []:
        for path in (Path(folder) / name for name in names if name.endswith(".jsonl")):
            try:
                changed = path.stat().st_mtime
                if changed < oldest:
                    times.append(changed)
                    continue
                for at, message in messages(path):
                    times.append(at)
                    total = next((t for t, (start, end) in zip(totals, windows) if start <= at < end), None)
                    if total is None or (message.get("id") and message["id"] in seen):
                        continue
                    seen.add(message.get("id"))
                    _add(total, message)
            except OSError as err:
                failed.append(err)
    return totals, min(times, default=None), len(failed)


def runner(row: dict) -> str:
    """Who wrote a run-log row: "drain" when the row has no runner field."""
    return row.get("runner") or "drain"
