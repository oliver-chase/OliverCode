#!/usr/bin/env python3
"""Claude Code UserPromptSubmit hook: hand-backs, warnings and a digest on the owner's prompt."""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills" / "audit" / "scripts"))
from lib import cmd_owner, cmd_status, failure_log, figures, gh_budget, owner_queue, saved_state, usage_sessions  # noqa: E402
from model_guard import from_owner  # noqa: E402
import audit  # noqa: E402

STOPS_PER_PROMPT = 3  # each new story costs one title read, so the rest wait for the next prompt and the hook stays inside its timeout
SPEND_SECONDS = 0.5  # the most a prompt spends reading new transcript lines for the day's spend, so the check adds under a second (#1815)
SPEND_WALK_EVERY = 300  # seconds between walks of the session folder; a prompt between them uses the saved total
THREAD_AGE, THREAD_REPEAT, UPTIME_LIMIT = 24 * 3600, 6 * 3600, 7 * 24 * 3600  # a long chat is named at a day old and again every 6 hours; a computer at 7 days up (#2577)
# The five wordings that start the audit for certain, with no model judgment in the way. Matched on
# the whole prompt, punctuation and case ignored, so "audit my skills" still reaches the skill's own trigger match.
AUDIT_TRIGGERS = {"audit", "run the audit", "run an audit", "run a audit", "run the olivercode audit"}


def mark_path(name: str) -> Path:
    """Where a marker goes: the `marks` folder, made when missing, so all markers together add one entry to the OliverCode home (#1726)."""
    path = saved_state.path(f"marks/{name}")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    return path


def first_shown(marker: Path) -> bool:
    """True for the one prompt that makes MARKER, so another chat's prompt shows nothing again."""
    with contextlib.suppress(FileExistsError):
        marker.touch(exist_ok=False)
        return True
    return False

HANDOFF_ASK = ('Reply with a short paste-ready note of the work, its state and the next step, then end with the line '
               '"Copy this, run /clear, then paste it".')
# a request: a verb of asking before the word in one sentence, "please" after it, or the word opening the prompt
HANDOFF_REQUEST_MAX = 200
HANDOFF_REQUEST = re.compile(r"\b(write|give|make|draft|create|prepare|need|want)\b[^.?!]*\bhand[- ]?off\b|\bhand[- ]?off\b[^.?!]*\bplease\b|^\s*hand[- ]?off\b", re.I)


def owner_typed(data: dict) -> str:
    """The session id, for a prompt the owner typed in an interactive OliverCode chat, or '' for a headless build, a message the owner
    did not type, or input with no session (#1532)."""
    session = "" if failure_log.headless() else re.sub(r"[^\w-]", "", str(data.get("session_id") or ""))
    return session if session and from_owner(str(data.get("prompt") or "")) else ""


def audit_trigger_note(data: dict) -> str:
    """Opens the audit for this session and tells it to load the skill and send its opening message first, for a
    prompt the owner typed that is one of the five audit wordings, word for word, punctuation and case aside."""
    if not (session := owner_typed(data)):
        return ""
    prompt = re.sub(r"[^\w\s]", "", str(data.get("prompt") or "")).strip().lower()
    prompt = re.sub(r"\s+", " ", prompt)
    if prompt not in AUDIT_TRIGGERS:
        return ""
    audit.open_audit(session)
    return "Load the audit skill and send its opening message first, exactly as SKILL.md gives it, in one turn with no other line."


def heads_down_note(data: dict) -> str:
    """Tells the chat, for an owner-typed message holding "heads down" or "drain to 0", to start or join the run, follow it and end its turn."""
    if owner_typed(data) and re.search(r"\bheads[- ]down\b|\bdrain to (0|zero)\b", str(data.get("prompt") or ""), re.I):
        return "If this asks for a heads down run, load the backlog skill's references/heads-down.md, start or join the run, follow it and end your turn."
    return ""


def handed_back(data: dict) -> list[tuple[Path, dict]]:
    """(marker, item) for each open owner-queue story no chat has shown, or [] for a headless build or a message the owner did not type. A story whose repo a live run holds is left for that run, and stays unmarked. A prompt with no session id still counts: the marker is shared by every chat (#1532, #3321)."""
    if failure_log.headless() or not from_owner(str(data.get("prompt") or "")):
        return []
    now = time.time()
    held = lambda item: (m := re.search(r":([\w.-]+/[\w.-]+)#\d+$", str(item.get("key") or ""))) and cmd_status.live_run(m[1], now)
    marked = ((mark_path(f"owner-shown-{item['id']}"), item) for item in owner_queue.open_items() if item.get("story") and not held(item))
    new = [(marker, item) for marker, item in marked if not marker.exists()]
    return new[:STOPS_PER_PROMPT]


def story_title(item: dict) -> str:
    """The story's title, read over REST from the repo the item's key names, or '' when it cannot be read."""
    slug = re.search(r":([\w.-]+/[\w.-]+)#\d+$", str(item.get("key") or ""))
    if not slug or gh_budget.refusal("rest"):
        return ""
    done = gh_budget.run(["api", f"repos/{slug[1]}/issues/{item['story']}", "--jq", ".title"], timeout=2)
    return done.stdout.strip() if done.returncode == 0 else ""


def stop_note(data: dict) -> str:
    """One line per newly handed-back story, each marked shown, or ''."""
    found = [(marker, item, story_title(item) if item.get("story") else "") for marker, item in handed_back(data)]
    lines = []
    for marker, item, title in found:  # marked after every title read, so a hook cut off during a read marks nothing
        if not first_shown(marker):
            continue
        reason = str(item.get("step") or "").removeprefix(f"Story #{item['story']} waits on you: ")
        named = f'"{figures.text(title)}"' if title else "(title not read)"
        lines.append(f"Tell the owner the drain handed back story #{item['story']} {named}. "
                     f"Stop reason: {figures.text(reason, 300)}")
    return "\n".join(lines)


def spend_line(data: dict) -> str:
    """The day's one spend warning for a prompt the user typed in a chat, or '' (#1815). A headless session's prompt records it as a build's."""
    if failure_log.headless():
        # shortcut: one line per headless prompt, never trimmed; trim by age if the file reaches megabytes
        failure_log.append_private(mark_path("build-sessions"), f"{data.get('session_id')}\n")  # a running build has no run-log row yet
        return ""
    day, shown = date.today(), f"spend-shown-{date.today()}"
    if not owner_typed(data) or saved_state.path(f"marks/{shown}").exists():  # read without making the folder
        return ""
    from lib import agent_loop, intake, local_config, usage_sessions
    since = datetime.combine(day, datetime.min.time()).timestamp()
    state = saved_state.read(saved_state.path("marks/spend-day.json"))
    if state.get("since") == since and time.time() - state.get("walked", 0) < SPEND_WALK_EVERY:  # the folder was walked a few minutes ago
        partial = state.get("partial", False)
    else:
        state, partial = usage_sessions.day_spend(state, since, SPEND_SECONDS)
        state.update(walked=time.time(), partial=partial)
        saved_state.write(mark_path("spend-day.json"), state)
    total, cap = sum(state["sessions"].values()), local_config.daily_cap()
    if total <= cap:
        return ""
    try:
        builds = set(saved_state.path("marks/build-sessions").read_text(encoding="utf-8").split())
    except OSError:
        builds = set()
    builds |= {row.get("session") for row in agent_loop.run_log_rows() if intake.runner(row) == "drain"}
    built = sum(dollars for session, dollars in state["sessions"].items() if session in builds)
    if not first_shown(mark_path(shown)):
        return ""
    money = figures.dollar_words
    left = ", ".join(str(m) for m in state["unpriced"])
    return (f"Tell the user in one line: today's total on this computer is {money(total)}{' (a partial total' + (f", leaving out {left}, which has no price" if left else "") + ')' if partial else ''}, past the daily cap of "
            f"{money(cap)}. Chats and their helpers spent {money(total - built)} and builds {money(built)}. The figure is at API prices and is not a bill, "
            "and nothing is stopped.")


def digest(data: dict) -> str:
    """What waits on the owner, for the day's first typed prompt, or ''."""
    shown = saved_state.path(f"marks/digest-shown-{date.today()}")
    if shown.exists() or not owner_typed(data):
        return ""
    from lib import usage_sessions
    rows, since = cmd_status.kept_rows(), time.time() - 86400
    recent = [(repo, r) for repo, r in cmd_status.tag_repos(rows)
              if figures.epoch(r.get("at")) >= since]
    ended = Counter(s for *_, s in {(repo, r.get("story"), r.get("stage")) for repo, r in recent})
    yesterday = datetime.combine(date.today() - timedelta(days=1), datetime.min.time()).timestamp()
    state = saved_state.read(shown.with_name("spend-day.json"))  # read on before spend_line
    state, partial = usage_sessions.day_spend(state, yesterday, SPEND_SECONDS)
    waiting = owner_queue.open_items()  # oldest first
    lines = []
    if waiting:
        oldest, kinds = waiting[0], Counter(map(cmd_owner.kind, waiting)).most_common(3)
        age = (datetime.now().astimezone() - datetime.fromisoformat(oldest["created"])).days
        named = ", ".join(f"{n} {figures.text(kind, 60)}" for kind, n in kinds)
        lines = [f"{len(waiting)} open decisions, the largest kinds {named}; the oldest, "
                 f"#{oldest['id']}, is {age} days old, recommendation: "
                 f"{figures.text(oldest.get('recommend') or 'none', 200)}"]
    lines.append(f"Stories in the last day: {ended['landed']} landed, {ended['closed']} closed.")
    if waiting:
        stops = Counter(figures.stop_kind(str(r.get("reason", "")), str(r.get("code", "")))
                        for _, r in figures.usage_stops(recent))
        lines += [f"Top stop reason: {kind}, {n} time(s)." for kind, n in stops.most_common(1)]
    total = figures.dollar_words(sum(state["sessions"].values()))
    lines.append(f"Spend since yesterday: {total}{' (partial)' if partial else ''} at API prices.")
    text = ("\n" if waiting else " ").join(lines)
    return f"Tell the owner this daily digest. {text}" if first_shown(mark_path(shown.name)) else ""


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


def handoff_note(data: dict, now: float) -> str:
    """Ask for a paste-ready handoff note and a /clear, for a chat auto-compacted handoffSummaries times or a day old (repeated every six hours) or
    a prompt of the owner's that asks for a handoff, or '' (#2577, #3090)."""
    if not (session := owner_typed(data)):
        return ""
    prompt = str(data.get("prompt") or "")
    if len(prompt) <= HANDOFF_REQUEST_MAX and HANDOFF_REQUEST.search(prompt):  # a summary or pasted note is long
        return HANDOFF_ASK
    marker = mark_path(f"thread-{session}")
    shown, transcript = saved_state.read(marker), str(data.get("transcript_path") or "")
    if shown.get("path") != transcript:  # another transcript starts the count again
        shown = {"path": transcript, "offset": 0, "count": 0, "first": None, "at": shown.get("at", 0)}
    count, first, offset = shown["count"], shown["first"], shown["offset"]
    with contextlib.suppress(OSError), open(transcript, "rb") as fh:
        if os.fstat(fh.fileno()).st_size < offset:  # a transcript rewritten shorter is read again from its start
            count, first, offset = 0, None, 0
        fh.seek(offset)
        for line in fh:
            if not line.endswith(b"\n"):  # a line still being written
                break
            offset += len(line)
            for row in usage_sessions.json_objects([line]):
                if first is None:  # a line with no readable time leaves the age unknown until one has it
                    first = usage_sessions.epoch(row)
                count += (usage_sessions.compaction(row) or (None,))[0] == "auto"
    if offset != shown["offset"]:
        shown.update(offset=offset, count=count, first=first)
        saved_state.write(marker, shown)
    age = now - first if first else 0
    from lib import local_config
    if count < local_config.setting("handoffSummaries") and age < THREAD_AGE:
        return ""
    if now - shown.get("at", 0) < THREAD_REPEAT:
        return ""
    saved_state.write(marker, {**shown, "at": now})
    return (f"This chat has been summarized {count} time(s) by auto-compaction and its first entry is "
            f"{int(age // 3600)} hours old, so detail may be lost. {HANDOFF_ASK}")


def restart_note(data: dict, now: float) -> str:
    """Recommend a restart, once a day, once this computer has been up UPTIME_LIMIT or more, for a prompt the owner typed, or '' (#2577)."""
    restart = f"restart-shown-{date.today()}"
    if not owner_typed(data) or saved_state.path(f"marks/{restart}").exists() or uptime(now) < UPTIME_LIMIT:
        return ""
    return ("Tell the user in one line: this computer has been up 7 days or more, "
            "so recommend a restart between drains.") if first_shown(mark_path(restart)) else ""


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(data, dict):
        return 0
    now = time.time()
    notes = [audit_trigger_note(data), heads_down_note(data), digest(data), spend_line(data), handoff_note(data, now), restart_note(data, now)]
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
