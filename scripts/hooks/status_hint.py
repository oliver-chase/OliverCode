#!/usr/bin/env python3
"""Claude Code UserPromptSubmit hook: the owner's next prompt carries what the drain handed back and a day's spend warning.

It names each story the drain handed back (#1532): the owner's next prompt in an interactive chat gets one line per open owner-queue item that
names a story, with its number, title and stop reason, and one per open slowdown bug intake queued, with its figures and proposed fix (#1695). A marker in
the same folder keeps it to once per item.

It warns of a costly day (#1815): the first prompt the user types after the sessions on this computer record more than the daily cap at API prices since
local midnight gets one line with the total and its chat and build parts, once a day. It stops nothing.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import failure_log  # noqa: E402
from lib import cmd_owner, cmd_status, gh_budget  # noqa: E402

STOPS_PER_PROMPT = 3  # each new story costs one title read, so the rest wait for the next prompt and the hook stays inside its timeout
SPEND_SECONDS = 0.5  # the most a prompt spends reading new transcript lines for the day's spend, so the check adds under a second (#1815)
STARTED_PREFIX = "background (from the session that started this one)"  # the app opens a started session's first prompt with this
# A prompt that starts like this came from another session or the system, so the owner did not type it.
SKIP_PREFIXES = ("<cross-session-message", "[cross-session-message", "<system-notification", "[system-notification",
                 "system-notification:", "<system-reminder", "<task-notification", "<side-sessions-event", "<ci-monitor-event",
                 "[system notification", "another claude session sent a message", "<agent-message", "[subagent hand-back]",
                 "<scheduled-task", STARTED_PREFIX)


def from_owner(prompt: str) -> bool:
    """True when the owner typed the prompt: it is not a message from another session, a notification or a hand-back."""
    text = (prompt or "").lstrip().lower()
    return bool(text) and not text.startswith(SKIP_PREFIXES) and "another claude session sent a message" not in text[:300]


def interactive_session(data: dict) -> str:
    """The session's id, or '' for a headless builder or input with no id."""
    if os.environ.get("OLIVERCODE_HEADLESS") == "1":  # model.HEADLESS_ENV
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
    if os.environ.get("OLIVERCODE_HEADLESS") == "1":
        # shortcut: one line per headless prompt, never trimmed; trim by age if the file reaches megabytes
        failure_log.append_private(mark_path("build-sessions"), f"{data.get('session_id')}\n")  # a running build has no run-log row yet
        return ""
    day, marks = date.today(), failure_log.home() / "marks"  # read without making the folder
    shown = f"spend-shown-{day}"
    if not interactive_session(data) or not from_owner(str(data.get("prompt") or "")) or (marks / shown).exists():
        return ""
    from lib import intake, local_config, usage_sessions
    try:
        state = json.loads((marks / "spend-day.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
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
    builds |= {row.get("session") for row in intake.run_rows() if intake.runner(row) == "drain"}
    built = sum(dollars for session, dollars in state["sessions"].items() if session in builds)
    try:
        mark_path(shown).touch(exist_ok=False)
    except FileExistsError:  # another chat's prompt showed it first
        return ""
    money = cmd_status._dollar_words
    return (f"Tell the user in one line: today's total on this computer is {money(total)}{' (a partial total)' if partial else ''}, past the daily cap of "
            f"{money(cap)}. Chats and their helpers spent {money(total - built)} and builds {money(built)}. The figure is at API prices and is not a bill, "
            "and nothing is stopped.")


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(data, dict):
        return 0
    # stop_note comes last: it marks nothing shown if an earlier part fails.
    text = "\n".join(part for part in (spend_line(data), stop_note(data)) if part)
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 -- a broken check must never stop the owner's prompt
        print(f"status_hint failed open: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(0)
