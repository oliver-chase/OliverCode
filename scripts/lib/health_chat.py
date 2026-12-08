"""Chat-size checks: the auto-compact window, how large chats start and get, and the memory files every chat loads.

`cmd_health.py` and install import these names. Every check returns (passed, failed, skipped), and one that prints [WARN] adds warned as a fourth value, for the launcher's tally.
"""

from __future__ import annotations

import json
import os
import re
import statistics
import time
from datetime import date, datetime
from pathlib import Path

from lib import claude_settings as _claude_settings
from lib import failure_log
from lib.health_standards import MANAGED_SETTINGS
from lib.usage_sessions import TOKENS


AUTO_COMPACT_KEY = "autoCompactWindow"  # Claude Code's setting for the context size it summarizes a chat against (#1749)
AUTO_COMPACT_WINDOW = 283_000  # Claude Code summarizes about 33,000 tokens under the window, so near 250,000 (#1749, #1758)
AUTO_COMPACT_RECORD = "auto-compact.json"  # in the OliverCode home: the window install set and when
LARGE_CONTEXT = 300_000  # tokens: with the window install sets, no chat should get this long unsummarized (#1758)
START_WINDOW = 7 * 86400  # seconds: the recent chats whose starting size health measures (#1756)
START_SHARE = 0.4  # a median first call past this share of the compact point means a chat starts heavy (#1756)
EARLY_CALLS = 20  # a summary by this many calls in is an early one (#1756)


def auto_compact_record() -> dict:
    """{"window": tokens, "at": epoch seconds} when install set the auto-compact window, else {}."""
    try:
        data = json.loads((failure_log.home_path() / AUTO_COMPACT_RECORD).read_text())
        return {"window": int(data["window"]), "at": float(data["at"])}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def user_settings(claude_dir: Path) -> dict:
    """The user's settings.json, or {} when it cannot be read or parsed."""
    try:
        return _claude_settings._read(claude_dir / "settings.json")
    except (OSError, ValueError):
        return {}


def compaction_choices(claude_dir: Path, user: dict | None = None) -> list[str]:
    """Each thing that already sets Claude Code's auto-compact window or turns auto-compaction off, by name, in the user's settings,
    the managed settings and the environment. `user` is settings.json already read. Raises OSError or ValueError for user settings
    that cannot be read."""
    user = _claude_settings._read(claude_dir / "settings.json") if user is None else user
    both = (user, _read_json(MANAGED_SETTINGS))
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
    legacy = {} if "autoCompactEnabled" in user else _read_json(claude_dir.parent / ".claude.json")
    if any(s.get("autoCompactEnabled") is False for s in (*both, legacy)):
        found.append("autoCompactEnabled false")
    return found


def low_window(claude_dir: Path) -> int | None:
    """The window the user's settings set when it is under AUTO_COMPACT_WINDOW and nothing else sets a window or turns auto-compaction
    off, else None. Health and install both use it (#1816)."""
    try:
        user = _claude_settings._read(claude_dir / "settings.json")
        choices = compaction_choices(claude_dir, user)
    except (OSError, ValueError):
        return None
    value = user.get(AUTO_COMPACT_KEY)
    if isinstance(value, int) and 0 < value < AUTO_COMPACT_WINDOW and choices == [f"{AUTO_COMPACT_KEY} {value}"]:
        return value
    return None


def low_window_note(window: int) -> str:
    """The note health warns with and install keeps a lower window under: both numbers, and the fix (#1816)."""
    return (f"{AUTO_COMPACT_KEY} {window} in ~/.claude/settings.json is below the {AUTO_COMPACT_WINDOW} that install sets, so long chats "
            f"are summarized more often. To fix it, delete the {AUTO_COMPACT_KEY} line from ~/.claude/settings.json, then run olivercode install")


def _read_json(path: Path) -> dict:
    """The JSON object in `path`, or {} when it is absent, unreadable or not an object."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _chat_calls(projects: Path, since: float, cap: int | None = None):
    """(path, cwd, kind, size, trigger) for each counted line of each local chat written after `since`. kind is "call" for an assistant reply,
    with its input and cache tokens as size, or "summary" for a compaction marker, with the tokens it summarized and its trigger. Reads
    compaction markers and context sizes only. A subagent's transcript sits deeper and a headless run is no chat, so neither counts.
    `cap` stops each chat's read after that many calls (#1886)."""
    seen: set[str] = set()  # a resumed chat copies earlier lines into its own file, and one reply spans several lines: each id counts once
    for path in sorted(projects.glob("*/*.jsonl")):
        calls = 0
        try:
            if path.stat().st_mtime < since:
                continue
            with path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"compact_boundary"' not in line and '"usage"' not in line:
                        continue
                    try:
                        row = json.loads(line)
                        if row.get("isSidechain") or row.get("entrypoint") == "sdk-cli" \
                                or datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp() < since:
                            continue
                        marker = row.get("type") == "system" and row.get("subtype") == "compact_boundary"
                        if marker:
                            key, size = row.get("uuid"), int(row["compactMetadata"]["preTokens"])
                            kind, trigger = "summary", row["compactMetadata"].get("trigger")
                        elif row.get("type") == "assistant":
                            usage = row["message"]["usage"]
                            key = row["message"].get("id")
                            size = sum(int(usage.get(TOKENS[k]) or 0) for k in ("input", "cache_read", "cache_write"))
                            kind, trigger = "call", None
                        else:
                            continue
                        if key:
                            if key in seen:
                                continue
                            seen.add(key)
                        yield path, row.get("cwd"), kind, size, trigger
                        if kind == "call":
                            calls += 1
                            if cap and calls >= cap:
                                break
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
        except OSError:
            continue


def _chat_summaries(projects: Path, since: float) -> tuple[int, int]:
    """(chats summarized automatically, chats that passed LARGE_CONTEXT unsummarized) in lines written after `since`."""
    early, over, summarized = set(), set(), set()  # shortcut: every transcript written since is read on each run, seconds per week of heavy use; save counts when health feels slow
    for path, _, kind, size, trigger in _chat_calls(projects, since):
        if kind == "call" and size > LARGE_CONTEXT:
            over.add(path)
        if kind == "summary":
            summarized.add(path)
        # a summary the user asked for proves nothing about the window
        if kind == "summary" and trigger == "auto" and size <= LARGE_CONTEXT:
            early.add(path)
    over -= summarized  # a chat that was summarized has no missing summary (#1886)
    return len(early), len(over)


def _chat_starts(projects: Path, since: float) -> tuple[list[tuple[int, str | None]], int]:
    """([(first call's tokens, cwd)] for each chat with a call after `since`, chats summarized automatically within EARLY_CALLS calls)."""
    first: dict[Path, tuple[int, str | None]] = {}
    calls: dict[Path, int] = {}
    early = set()
    for path, cwd, kind, size, trigger in _chat_calls(projects, since, EARLY_CALLS + 1):  # a later call or summary changes nothing here (#1886)
        if kind == "call":
            calls[path] = calls.get(path, 0) + 1
            first.setdefault(path, (size, cwd))
        elif trigger == "auto" and calls.get(path, 0) <= EARLY_CALLS:
            early.add(path)
    return list(first.values()), len(early)


def _compact_point(claude_dir: Path) -> int | None:
    """The auto-compact window the user's settings set, else the one install set, in tokens; None when neither is set."""
    value = user_settings(claude_dir).get(AUTO_COMPACT_KEY)
    if isinstance(value, int) and value > 0:
        return value
    return auto_compact_record().get("window")


def _tool_servers(claude_dir: Path, cwds: set[str]) -> list[str]:
    """Names of the tool servers a chat in these folders connects: user-level ones and each folder's own in ~/.claude.json, and each
    folder's .mcp.json. Reads only, and returns names only."""
    def servers(data) -> dict:
        found = data.get("mcpServers") if isinstance(data, dict) else None
        return found if isinstance(found, dict) else {}

    config = _read_json(claude_dir.parent / ".claude.json")
    projects = config.get("projects") if isinstance(config.get("projects"), dict) else {}
    names = set(servers(config))
    for cwd in cwds:
        names |= set(servers(projects.get(cwd)))
        names |= set(servers(_read_json(Path(cwd) / ".mcp.json")))
    return sorted(names)


def _check_chat_start(claude_dir: Path, since: float | None = None) -> tuple[int, ...]:
    """The median tokens a recent chat starts at, and a warning when it passes START_SHARE of the compact point, with the tool servers
    that load with it (#1756). Prints counts and server names, never chat text."""
    starts, early = _chat_starts(claude_dir / "projects", time.time() - START_WINDOW if since is None else since)
    print("\nChat starts:")
    if not starts:
        print(f"  [INFO] no starting size is measured yet: no local chat in the last {START_WINDOW // 86400} days")
        return 0, 0, 0
    median = int(statistics.median(size for size, _ in starts))
    print(f"  [INFO] the median chat starts at {median:,} tokens over {len(starts)} recent chat(s)")
    if early:
        print(f"  [INFO] {early} chat(s) summarized within their first {EARLY_CALLS} calls")
    point = _compact_point(claude_dir)
    if point is None:
        return 0, 0, 0
    if median <= START_SHARE * point:
        print(f"  [OK] the median start is under {START_SHARE:.0%} of the {point:,}-token auto-compact point")
        return 1, 0, 0
    servers = _tool_servers(claude_dir, {cwd for _, cwd in starts if cwd})
    print(f"  [WARN] the median chat starts at {median:,} tokens, past {START_SHARE:.0%} of the {point:,}-token auto-compact point, "
          f"so it is summarized soon after it starts. Tool servers it connects: {', '.join(servers) or 'none found'}. "
          "To turn one off for a chat, run `/mcp` in that chat and disable it there")
    return 0, 0, 0, 1


def _check_auto_compact(claude_dir: Path) -> tuple[int, ...]:
    """Once install set the auto-compact window: whether a chat has been summarized since, and a warning that counts the chats that
    passed LARGE_CONTEXT with no summary (#1749). Prints counts, never chat text. A lower window warns with its fix (#1816)."""
    low = low_window(claude_dir)
    if low is not None:
        print("\nChat summaries:")
        print(f"  [WARN] {low_window_note(low)}")
        return 0, 0, 0, 1
    record = auto_compact_record()
    if not record:
        return 0, 0, 0
    print("\nChat summaries:")
    mine = f"{AUTO_COMPACT_KEY} {record['window']}"
    try:
        choices = compaction_choices(claude_dir)
    except (OSError, ValueError):
        print("  [WARN] ~/.claude/settings.json cannot be read, so chat summaries were not checked")
        return 0, 0, 0, 1
    if choices != [mine]:  # shortcut: one model's own window stops the check for every model; count by model when users set them
        print(f"  [INFO] install set {mine}, and what is set now is {', '.join(choices) or 'no window'}, so chat summaries are not checked")
        return 0, 0, 0
    summarized, over = _chat_summaries(claude_dir / "projects", record["at"])
    since = f"since install set {mine} on {date.fromtimestamp(record['at'])}"
    if summarized:
        print(f"  [OK] {summarized} chat(s) summarized automatically {since}")
    elif over:
        print(f"  [INFO] no chat has been summarized early {since}")
    else:
        print(f"  [INFO] no chat has grown long enough to be summarized yet {since}")
    if over:
        print(f"  [WARN] {over} chat(s) passed {LARGE_CONTEXT:,} tokens {since} with no summary. A chat that was already running may need a restart")
    return int(bool(summarized) and not over), 0, 0, int(bool(over))


def _check_memory_link(oc_root: Path) -> tuple[int, ...]:
    """A checkout with no memory or state folder, while the main checkout of its repo has one, names the gap and the command that links it (#1575)."""
    from lib import placement

    main = placement.main_checkout(oc_root)
    gaps = [name for name in ("state", ".claude-optimization/memory") if main and (main / name).is_dir() and not (oc_root / name).exists() and not (oc_root / name).is_symlink()]
    if not gaps:
        print("  [OK] memory and state folders are linked or not needed here")
        return 1, 0, 0
    print(f"  [WARN] {', '.join(gaps)} is missing from {oc_root} and the main checkout {main} holds it (nothing was copied). Run `olivercode install` from this checkout to link it")
    return 0, 0, 0, 1


MEMORY_WORDS = 5000  # the budget for all memory files together, in words


def _check_memory(oc_root: Path) -> tuple[int, ...]:
    """The memory files stay within MEMORY_WORDS words, and an entry that names a gone path is stale.

    Stale entries are listed and never deleted: the owner decides what to drop.
    """
    folder = oc_root / ".claude-optimization" / "memory"
    files = sorted(folder.glob("*.md")) if folder.is_dir() else []
    if not files:
        print("  [INFO] no memory files on this machine, so memory is not checked")
        return 0, 0, 0
    passed = failed = warned = 0
    words = {f.name: len(f.read_text(encoding="utf-8").split()) for f in files}
    total = sum(words.values())
    if total > MEMORY_WORDS:
        failed += 1
        largest = ", ".join(f"{n} ({w})" for n, w in sorted(words.items(), key=lambda x: -x[1])[:3])
        print(f"  [FAIL] memory holds {total} words, over the {MEMORY_WORDS} budget by {total - MEMORY_WORDS}. Largest: {largest}")
    else:
        passed += 1
        print(f"  [OK] memory holds {total} words of {MEMORY_WORDS}")
    stale = []
    for f in files:
        for ref in sorted(set(re.findall(r"`([~\w./-]+/[\w./-]+|[\w-]+\.(?:md|py|sh|json))`", f.read_text(encoding="utf-8")))):
            # A ~/ path names a home path whatever the base, so it is expanded before any join.
            candidates = [Path(ref).expanduser()] if ref.startswith("~") else [base / ref for base in (oc_root, Path.home())]
            if not any(c.exists() for c in candidates):
                stale.append(f"{f.name}: {ref}")
    if stale:
        warned += 1
        print("  [WARN] stale memory entries name a path that is gone from here (nothing was deleted):")
        for line in stale[:10]:
            print(f"         {line}")
    else:
        passed += 1
        print("  [OK] no memory entry names a missing path")
    return passed, failed, 0, warned
