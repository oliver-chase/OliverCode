"""Chat-size checks: the auto-compact window, how large chats start and get, and the memory files every chat loads."""

from __future__ import annotations

import json
import os
import re
import statistics
import time
from datetime import date
from pathlib import Path

from lib import claude_settings as _claude_settings
from lib import failure_log, local_config, saved_state
from lib.health_report import row
from lib.repo_state import Problem
from lib.health_standards import MANAGED_SETTINGS
from lib import usage_sessions
from lib.usage_sessions import TOKENS


AUTO_COMPACT_KEY = "autoCompactWindow"  # Claude Code's setting for the context size it summarizes a chat against (#1749)
AUTO_COMPACT_WINDOW = 250_000  # the baseline in local_config.DEFAULTS, summarized near 217,000; a chat restarts at about 100,000 to 118,000 tokens, so less leaves no room (#3507)
AUTO_COMPACT_RECORD = "auto-compact.json"  # in the OliverCode home: the window install set and when
COMPACT_BUFFER = 33_000  # tokens Claude Code keeps free: a chat is summarized near the window minus this
LARGE_CONTEXT = 300_000  # tokens: with the window install sets, no chat should get this long unsummarized (#1758)
START_WINDOW = 7 * 86400  # seconds: the recent chats whose starting size health measures (#1756)
START_SHARE = 0.4  # a median first call past this share of the compact point means a chat starts heavy (#1756)
EARLY_CALLS = 20  # a summary by this many calls in is an early one (#1756)


def auto_compact_record() -> dict:
    """{"window": tokens, "at": epoch seconds} when install set the auto-compact window, else {}."""
    data = saved_state.read(failure_log.home_path() / AUTO_COMPACT_RECORD)
    try:
        return {"window": int(data["window"]), "at": float(data["at"])}
    except (ValueError, KeyError, TypeError):
        return {}


def compaction_choices(claude_dir: Path, user: dict | None = None) -> list[str]:
    """Each thing that already sets Claude Code's auto-compact window or turns auto-compaction off, by name, in the user's settings,
    the managed settings and the environment. `user` is settings.json already read. Raises OSError or ValueError for user settings
    that cannot be read."""
    user = _claude_settings._read(claude_dir / "settings.json") if user is None else user
    both = (user, saved_state.read(MANAGED_SETTINGS))
    found = []
    for settings in both:
        if AUTO_COMPACT_KEY in settings:
            found.append(f"{AUTO_COMPACT_KEY} {json.dumps(settings[AUTO_COMPACT_KEY])}")
        models = settings.get("modelSettings")
        found += [f"modelSettings.{name}.{AUTO_COMPACT_KEY} {json.dumps(model[AUTO_COMPACT_KEY])}"
                  for name, model in (models.items() if isinstance(models, dict) else ())
                  if isinstance(model, dict) and AUTO_COMPACT_KEY in model]
    envs = [os.environ, *(s["env"] for s in both if isinstance(s.get("env"), dict))]
    if any(e.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") for e in envs):
        found.append("CLAUDE_CODE_AUTO_COMPACT_WINDOW")
    found += [name for name in ("DISABLE_AUTO_COMPACT", "DISABLE_COMPACT")
              if any(str(e.get(name, "")).lower() not in ("", "0", "false", "no", "off") for e in envs)]
    # Claude Code still reads the switch from ~/.claude.json when the settings do not name it.
    legacy = {} if "autoCompactEnabled" in user else saved_state.read(claude_dir.parent / ".claude.json")
    if any(s.get("autoCompactEnabled") is False for s in (*both, legacy)):
        found.append("autoCompactEnabled false")
    return found


def wanted_window() -> int:
    """The autoCompactWindow the user saved in olivercode.local.json, else the baseline (#3507)."""
    saved = local_config.setting("autoCompactWindow")
    return saved if isinstance(saved, int) and saved >= 100_000 else AUTO_COMPACT_WINDOW


def low_window(claude_dir: Path) -> int | None:
    """The window the user's settings set when it is under the wanted one and nothing else sets a window or turns auto-compaction
    off, else None. Health and install both use it (#1816)."""
    try:
        user = _claude_settings._read(claude_dir / "settings.json")
        choices = compaction_choices(claude_dir, user)
    except (OSError, ValueError):
        return None
    value = user.get(AUTO_COMPACT_KEY)
    if isinstance(value, int) and 0 < value < wanted_window() and choices == [f"{AUTO_COMPACT_KEY} {value}"]:
        return value
    return None


def low_window_note(window: int) -> str:
    """The note health warns with and install keeps a lower window under: both numbers, and the fix (#1816)."""
    return (f"{AUTO_COMPACT_KEY} {window} in ~/.claude/settings.json is below the {wanted_window()} that install sets, so long chats "
            f"are summarized more often. To fix it, delete the {AUTO_COMPACT_KEY} line from ~/.claude/settings.json, then run olivercode install")


def _chat_calls(projects: Path, since: float, cap: int | None = None):
    """(path, cwd, kind, size, trigger, at) for each counted line of each local chat written after `since`. kind is "call" for an assistant reply,
    with its input and cache tokens as size, or "summary" for a compaction marker, with the tokens it summarized and its trigger. Reads
    compaction markers and context sizes only. A subagent's transcript sits deeper and a headless run is no chat, so neither counts.
    `cap` stops each chat's read after that many calls (#1886)."""
    seen: set[str] = set()  # a resumed chat copies earlier lines into its own file, and one reply spans several lines: each id counts once
    for path in sorted(usage_sessions.recent(projects, since, [0.0], [])):
        if path.parent.parent != projects:
            continue
        calls = 0
        try:
            with path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        found = usage_sessions.reply_in(line, chats_only=True)
                        if found:
                            at, message, cwd = found
                            key, kind, trigger = message.get("id"), "call", None
                            size = sum(int(message["usage"].get(TOKENS[k]) or 0) for k in ("input", "cache_read", "cache_write"))
                        elif '"compact_boundary"' in line:
                            row = next(usage_sessions.json_objects([line]), {})
                            marker = usage_sessions.compaction(row)
                            at, cwd = usage_sessions.epoch(row), row.get("cwd")
                            if not marker or at is None or row.get("isSidechain") or row.get("entrypoint") == "sdk-cli":
                                continue
                            (trigger, size, key), kind = marker, "summary"
                            size = int(size)
                        else:
                            continue
                    except usage_sessions.SHAPE_ERRORS:
                        continue
                    if at < since or (key and key in seen):
                        continue
                    if key:
                        seen.add(key)
                    yield path, cwd or None, kind, size, trigger, at
                    if kind == "call":
                        calls += 1
                        if cap and calls >= cap:
                            break
        except OSError:
            continue


def _chat_summaries(projects: Path, since: float, window: int) -> tuple[int, int, int, int]:
    """(chats summarized automatically, chats that passed LARGE_CONTEXT unsummarized, chats summarized in the last day under three quarters
    of the compact point, the smallest such size) in lines written after `since`."""
    early, over, summarized, old = set(), set(), set(), {}  # shortcut: every transcript written since is read on each run, seconds per week of heavy use; save counts when health feels slow
    recent, floor = time.time() - 86400, 0.75 * (window - COMPACT_BUFFER)
    for path, _, kind, size, trigger, at in _chat_calls(projects, since):
        if kind == "call" and size > LARGE_CONTEXT:
            over.add(path)
        if kind == "summary":
            summarized.add(path)
        # a summary the user asked for proves nothing about the window
        if kind == "summary" and trigger == "auto":
            if size <= LARGE_CONTEXT:
                early.add(path)
            if at >= recent and size < floor:
                old[path] = min(size, old.get(path, size))
    over -= summarized  # a chat that was summarized has no missing summary (#1886)
    return len(early - old.keys()), len(over), len(old), min(old.values(), default=0)


def _chat_starts(projects: Path, since: float) -> tuple[list[tuple[int, str | None]], int]:
    """([(first call's tokens, cwd)] for each chat with a call after `since`, chats summarized automatically within EARLY_CALLS calls)."""
    first: dict[Path, tuple[int, str | None]] = {}
    calls: dict[Path, int] = {}
    early = set()
    for path, cwd, kind, size, trigger, _ in _chat_calls(projects, since, EARLY_CALLS + 1):  # a later call or summary changes nothing here (#1886)
        if kind == "call":
            calls[path] = calls.get(path, 0) + 1
            first.setdefault(path, (size, cwd))
        elif trigger == "auto" and calls.get(path, 0) <= EARLY_CALLS:
            early.add(path)
    return list(first.values()), len(early)


def _tool_servers(claude_dir: Path, cwds: set[str]) -> list[str]:
    """Names of the tool servers a chat in these folders connects: user-level ones and each folder's own in ~/.claude.json, and each
    folder's .mcp.json. Reads only, and returns names only."""
    def servers(data) -> dict:
        found = data.get("mcpServers") if isinstance(data, dict) else None
        return found if isinstance(found, dict) else {}

    config = saved_state.read(claude_dir.parent / ".claude.json")
    projects = config.get("projects") if isinstance(config.get("projects"), dict) else {}
    names = set(servers(config))
    for cwd in cwds:
        names |= set(servers(projects.get(cwd)))
        names |= set(servers(saved_state.read(Path(cwd) / ".mcp.json")))
    return sorted(names)


def _check_chat_start(claude_dir: Path, since: float | None = None) -> list[Problem]:
    """The median tokens a recent chat starts at, and a warning when it passes START_SHARE of the compact point, with the tool servers
    that load with it (#1756). Prints counts and server names, never chat text."""
    starts, early = _chat_starts(claude_dir / "projects", time.time() - START_WINDOW if since is None else since)
    if not starts:
        return [row("INFO", f"no starting size is measured yet: no local chat in the last {START_WINDOW // 86400} days")]
    median = int(statistics.median(size for size, _ in starts))
    found = [row("INFO", f"the median chat starts at {median:,} tokens over {len(starts)} recent chat(s)")]
    if early:
        found.append(row("INFO", f"{early} chat(s) summarized within their first {EARLY_CALLS} calls"))
    set_now = saved_state.read(claude_dir / "settings.json").get(AUTO_COMPACT_KEY)  # the window that applies, else the one install set
    point = set_now if isinstance(set_now, int) and set_now > 0 else auto_compact_record().get("window")
    if point is None:
        return found
    if median <= START_SHARE * point:
        return found + [row("OK", f"the median start is under {START_SHARE:.0%} of the {point:,}-token auto-compact point")]
    servers = _tool_servers(claude_dir, {cwd for _, cwd in starts if cwd})
    return found + [row("WARN", f"the median chat starts at {median:,} tokens, past {START_SHARE:.0%} of the {point:,}-token auto-compact point, "
                        f"so it is summarized soon after it starts. Tool servers it connects: {', '.join(servers) or 'none found'}. "
                        "To turn one off for a chat, run `/mcp` in that chat and disable it there")]


def _check_auto_compact(claude_dir: Path) -> list[Problem]:
    """Once install set the auto-compact window: whether a chat has been summarized since, and a warning that counts the chats that
    passed LARGE_CONTEXT with no summary (#1749). Prints counts, never chat text. A lower window warns with its fix (#1816)."""
    low = low_window(claude_dir)
    record = auto_compact_record()
    if low is None and not record:
        return []
    if low is not None:
        return [row("WARN", low_window_note(low))]
    mine = f"{AUTO_COMPACT_KEY} {record['window']}"
    try:
        choices = compaction_choices(claude_dir)
    except (OSError, ValueError):
        return [row("WARN", "~/.claude/settings.json cannot be read, so chat summaries were not checked")]
    if choices != [mine]:  # shortcut: one model's own window stops the check for every model; count by model when users set them
        return [row("INFO", f"install set {mine}, and what is set now is {', '.join(choices) or 'no window'}, so chat summaries are not checked")]
    summarized, over, old, smallest = _chat_summaries(claude_dir / "projects", record["at"], record["window"])
    since = f"since install set {mine} on {date.fromtimestamp(record['at'])}"
    if summarized:
        found = [row("OK", f"{summarized} chat(s) summarized automatically {since}")]
    elif old:
        found = []
    elif over:
        found = [row("INFO", f"no chat has been summarized early {since}")]
    else:
        found = [row("INFO", f"no chat has grown long enough to be summarized yet {since}")]
    if old:
        found.append(row("WARN", f"{old} chat(s) were summarized automatically in the last day, the smallest at {smallest:,} tokens, below the "
                         f"{record['window'] - COMPACT_BUFFER:,} that {mine} sets, so they still hold an older limit. Quit and reopen Claude: /clear keeps the old limit"))
    if over:
        found.append(row("WARN", f"{over} chat(s) passed {LARGE_CONTEXT:,} tokens {since} with no summary. A chat that was already running may need a restart"))
    return found


def _check_memory_link(oc_root: Path) -> list[Problem]:
    """A checkout with no memory or state folder, while the main checkout of its repo has one, names the gap and the command that links it (#1575)."""
    from lib import placement

    main = placement.main_checkout(oc_root)
    gaps = [name for name in ("state", ".claude-optimization/memory") if main and (main / name).is_dir() and not (oc_root / name).exists() and not (oc_root / name).is_symlink()]
    if not gaps:
        return [row("OK", "memory and state folders are linked or not needed here")]
    return [row("WARN", f"{', '.join(gaps)} is missing from {oc_root} and the main checkout {main} holds it (nothing was copied). Run `olivercode install` from this checkout to link it")]


MEMORY_WORDS = 5000  # the budget for all memory files together, in words


def _check_memory(oc_root: Path) -> list[Problem]:
    """The memory files stay within MEMORY_WORDS words, and an entry that names a gone path is stale.

    Stale entries are listed and never deleted: the owner decides what to drop.
    """
    folder = oc_root / ".claude-optimization" / "memory"
    files = sorted(folder.glob("*.md")) if folder.is_dir() else []
    if not files:
        return [row("INFO", "no memory files on this machine, so memory is not checked")]
    words = {f.name: len(f.read_text(encoding="utf-8").split()) for f in files}
    total = sum(words.values())
    if total > MEMORY_WORDS:
        largest = ", ".join(f"{n} ({w})" for n, w in sorted(words.items(), key=lambda x: -x[1])[:3])
        size = row("FAIL", f"memory holds {total} words, over the {MEMORY_WORDS} budget by {total - MEMORY_WORDS}. Largest: {largest}")
    else:
        size = row("OK", f"memory holds {total} words of {MEMORY_WORDS}")
    stale = []
    for f in files:
        for ref in sorted(set(re.findall(r"`([~\w./-]+/[\w./-]+|[\w-]+\.(?:md|py|sh|json))`", f.read_text(encoding="utf-8")))):
            # A ~/ path names a home path whatever the base, so it is expanded before any join.
            candidates = [Path(ref).expanduser()] if ref.startswith("~") else [base / ref for base in (oc_root, Path.home())]
            if not any(c.exists() for c in candidates):
                stale.append(f"{f.name}: {ref}")
    if not stale:
        return [size, row("OK", "no memory entry names a missing path")]
    listed = "".join(f"\n         {line}" for line in stale[:10])
    return [size, row("WARN", f"stale memory entries name a path that is gone from here (nothing was deleted):{listed}")]
