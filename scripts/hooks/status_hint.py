#!/usr/bin/env python3
"""Claude Code UserPromptSubmit hook: the owner's next prompt carries what the drain handed back and a day's spend warning.

It names each story the drain handed back (#1532): the owner's next prompt in an interactive chat gets one line per open owner-queue item that
names a story, with its number, title and stop reason, and one per open slowdown bug intake queued, with its figures and proposed fix (#1695). A marker in
the same folder keeps it to once per item.

It warns of a costly day (#1815): the first prompt the user types after the sessions on this computer record more than the daily cap at API prices since
local midnight gets one line with the total and its chat and build parts, once a day. It stops nothing.

It names a long chat and a long uptime (#2577): a prompt in a chat with 2 or more auto-compaction summaries or a first entry a day old gets one line
recommending a handoff, again after each further summary and every 6 hours, and one in a computer up 7 days gets a restart line, once a day.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import cmd_owner, cmd_status, failure_log, gh_budget  # noqa: E402
from model_guard import from_owner  # noqa: E402

STOPS_PER_PROMPT = 3  # each new story costs one title read, so the rest wait for the next prompt and the hook stays inside its timeout
SPEND_SECONDS = 0.5  # the most a prompt spends reading new transcript lines for the day's spend, so the check adds under a second (#1815)
THREAD_AGE, THREAD_REPEAT, UPTIME_LIMIT = 24 * 3600, 6 * 3600, 7 * 24 * 3600  # a long chat is named at a day old and again every 6 hours; a computer at 7 days up (#2577)


def interactive_session(data: dict) -> str:
    """The session's id, or '' for a headless builder or input with no id."""
    if failure_log.headless():
        return ""
    return re.sub(r"[^\w-]", "", str(data.get("session_id") or ""))


def mark_path(name: str) -> Path:
    """Where a marker goes: the `marks` folder, made when missing, so all markers together add one entry to the OliverCode home (#1726)."""
    folder = failure_log.home() / "marks"
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder / name


def handed_back(data: dict) -> list[tuple[Path, dict]]:
    """(marker, item) for each open owner-queue story or slowdown no chat has shown, or [] unless the owner typed the prompt in an interactive OliverCode
    chat (#1532, #1695)."""
    session = interactive_session(data)
    if not session or not from_owner(str(data.get("prompt") or "")):
        return []
    marked = ((mark_path(f"owner-shown-{item['id']}"), item) for item in cmd_owner.open_items() if item.get("story") or item.get("slowdown"))
    new = [(marker, item) for marker, item in marked if not marker.exists()]
    return new[:STOPS_PER_PROMPT]


def story_title(item: dict) -> str:
    """The story's title, read over REST from the repo the item's key names, or '' when it cannot be read."""
    slug = re.search(r":([\w.-]+/[\w.-]+)#\d+$", str(item.get("key") or ""))
    if not slug or gh_budget.refusal("rest"):
        return ""
    try:
        done = subprocess.run(["gh", "api", f"repos/{slug[1]}/issues/{item['story']}", "--jq", ".title"], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def stop_note(data: dict) -> str:
    """One line per newly handed-back story or slowdown, each marked shown, or ''."""
    found = [(marker, item, story_title(item) if item.get("story") else "") for marker, item in handed_back(data)]
    lines = []
    for marker, item, title in found:  # marked after every title read, so a hook cut off during a read marks nothing
        try:
            marker.touch(exist_ok=False)
        except FileExistsError:  # another chat's prompt showed it first
            continue
        if item.get("slowdown"):
            lines.append(f"Tell the user the figures and the proposed fix of this confirmed slowdown: {cmd_status._text(item.get('step'), 700)}")
            continue
        reason = str(item.get("step") or "").removeprefix(f"Story #{item['story']} waits on you: ")
        named = f'"{cmd_status._text(title)}"' if title else "(title not read)"
        lines.append(f"Tell the owner the drain handed back story #{item['story']} {named}. Stop reason: {cmd_status._text(reason, 300)}")
    return "\n".join(lines)


def spend_line(data: dict) -> str:
    """The day's one spend warning for a prompt the user typed in a chat, or '' (#1815). A headless session's prompt records it as a build's."""
    if failure_log.headless():
        # shortcut: one line per headless prompt, never trimmed; trim by age if the file reaches megabytes
        failure_log.append_private(mark_path("build-sessions"), f"{data.get('session_id')}\n")  # a running build has no run-log row yet
        return ""
    day, marks = date.today(), failure_log.home() / "marks"  # read without making the folder
    shown = f"spend-shown-{day}"
    if not interactive_session(data) or not from_owner(str(data.get("prompt") or "")) or (marks / shown).exists():
        return ""
    from lib import agent_loop, intake, local_config, usage_sessions
    state = failure_log.read_json(marks / "spend-day.json")
    state, partial = usage_sessions.day_spend(state, datetime.combine(day, datetime.min.time()).timestamp(), SPEND_SECONDS)
    if state["read"]:
        failure_log.write_private(mark_path("spend-day.json"), json.dumps(state))
    total, cap = sum(state["sessions"].values()), local_config.daily_cap()
    if total <= cap:
        return ""
    try:
        builds = set((marks / "build-sessions").read_text(encoding="utf-8").split())
    except OSError:
        builds = set()
    builds |= {row.get("session") for row in agent_loop.run_log_rows() if intake.runner(row) == "drain"}
    built = sum(dollars for session, dollars in state["sessions"].items() if session in builds)
    try:
        mark_path(shown).touch(exist_ok=False)
    except FileExistsError:  # another chat's prompt showed it first
        return ""
    money = cmd_status._dollar_words
    return (f"Tell the user in one line: today's total on this computer is {money(total)}{' (a partial total)' if partial else ''}, past the daily cap of "
            f"{money(cap)}. Chats and their helpers spent {money(total - built)} and builds {money(built)}. The figure is at API prices and is not a bill, "
            "and nothing is stopped.")


def uptime(now: float) -> float:
    """Seconds this computer has been up: /proc/uptime on Linux, then sysctl's
    kern.boottime on macOS. 0 when neither can say."""
    try:
        boot = Path("/proc/uptime")
        if boot.exists():
            return float(boot.read_text(encoding="utf-8").split()[0])
        out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True,
                             text=True, timeout=2).stdout
        return now - int(re.search(r"sec = (\d+)", out)[1])
    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError, IndexError):
        return 0


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(data, dict):
        return 0
    notes, session, now = [spend_line(data)], interactive_session(data), time.time()
    if session and from_owner(str(data.get("prompt") or "")):  # a headless chat's lines wait for the next prompt a person types (#2577)
        count, first = 0, None
        try:
            with open(str(data.get("transcript_path") or ""), encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if first is None and '"timestamp"' in line:
                        try:
                            first = datetime.fromisoformat(json.loads(line)["timestamp"].replace("Z", "+00:00")).timestamp()
                        except (ValueError, KeyError, TypeError, AttributeError):
                            pass
                    count += '"compact_boundary"' in line and '"auto"' in line
        except OSError:
            pass
        age = now - first if first else 0
        marker = mark_path(f"thread-{session}") if count >= 2 or age >= THREAD_AGE else None
        shown = failure_log.read_json(marker) if marker else {}
        if marker and not (shown and count <= shown.get("count", 0) and now - shown.get("at", 0) < THREAD_REPEAT):
            failure_log.write_private(marker, json.dumps({"count": count, "at": now}))
            notes.append(f"Tell the user in one line: this chat has been summarized {count} time(s) by auto-compaction and its first entry is "
                         f"{int(age // 3600)} hours old, so detail may be lost. Recommend a handoff to a new thread.")
        restart = f"restart-shown-{date.today()}"
        if not (failure_log.home() / "marks" / restart).exists() and uptime(now) >= UPTIME_LIMIT:
            try:
                mark_path(restart).touch(exist_ok=False)
                notes.append("Tell the user in one line: this computer has been up 7 days or more, so recommend a restart between drains.")
            except FileExistsError:  # another chat's prompt showed it first
                pass
    # stop_note comes last: it marks nothing shown if an earlier part fails.
    text = "\n".join(part for part in (*notes, stop_note(data)) if part)
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 -- a broken check must never stop the owner's prompt
        print(f"status_hint failed open: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(0)
