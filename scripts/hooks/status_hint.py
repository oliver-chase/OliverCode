#!/usr/bin/env python3
"""Claude Code UserPromptSubmit hook: hand-backs, warnings and a digest on the owner's prompt."""

from __future__ import annotations

import contextlib
import json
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
from lib import cmd_owner, cmd_status, failure_log, figures, gh_budget, usage_sessions  # noqa: E402
from model_guard import from_owner  # noqa: E402
import audit  # noqa: E402

STOPS_PER_PROMPT = 3  # each new story costs one title read, so the rest wait for the next prompt and the hook stays inside its timeout
SPEND_SECONDS = 0.5  # the most a prompt spends reading new transcript lines for the day's spend, so the check adds under a second (#1815)
THREAD_AGE, THREAD_REPEAT, UPTIME_LIMIT = 24 * 3600, 6 * 3600, 7 * 24 * 3600  # a long chat is named at a day old and again every 6 hours; a computer at 7 days up (#2577)
# The five wordings that start the audit for certain, with no model judgment in the way. Matched on
# the whole prompt, punctuation and case ignored, so "audit my skills" still reaches the skill's own trigger match.
AUDIT_TRIGGERS = {"audit", "run the audit", "run an audit", "run a audit", "run the olivercode audit"}


def mark_path(name: str) -> Path:
    """Where a marker goes: the `marks` folder, made when missing, so all markers together add one entry to the OliverCode home (#1726)."""
    folder = failure_log.home() / "marks"
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder / name


def first_shown(marker: Path) -> bool:
    """True for the one prompt that makes MARKER, so another chat's prompt shows nothing again."""
    with contextlib.suppress(FileExistsError):
        marker.touch(exist_ok=False)
        return True
    return False

HANDOFF_ASK = ('Reply with a short paste-ready note of the work, its state and the next step, then end with the line '
               '"Copy this, run /clear, then paste it".')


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


def handed_back(data: dict) -> list[tuple[Path, dict]]:
    """(marker, item) for each open owner-queue story or slowdown no chat has shown, or [] unless the owner typed the prompt in an interactive OliverCode
    chat (#1532, #1695)."""
    if not owner_typed(data):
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
        if not first_shown(marker):
            continue
        if item.get("slowdown"):
            lines.append("Tell the user the figures and the proposed fix of this confirmed "
                         f"slowdown: {figures.text(item.get('step'), 700)}")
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
    day, marks = date.today(), failure_log.home() / "marks"  # read without making the folder
    shown = f"spend-shown-{day}"
    if not owner_typed(data) or (marks / shown).exists():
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
    if not first_shown(mark_path(shown)):
        return ""
    money = figures.dollar_words
    return (f"Tell the user in one line: today's total on this computer is {money(total)}{' (a partial total)' if partial else ''}, past the daily cap of "
            f"{money(cap)}. Chats and their helpers spent {money(total - built)} and builds {money(built)}. The figure is at API prices and is not a bill, "
            "and nothing is stopped.")


def digest(data: dict) -> str:
    """What waits on the owner and what is slipping, for the day's first typed prompt, or ''."""
    shown = failure_log.home() / "marks" / f"digest-shown-{date.today()}"
    if shown.exists() or not owner_typed(data):
        return ""
    from lib import slowdowns, usage_sessions
    rows, since = cmd_status.kept_rows(), time.time() - 86400
    recent = [(repo, r) for repo, r in cmd_status.tag_repos(rows)
              if figures.epoch(r.get("at")) >= since]
    ended = Counter(s for *_, s in {(repo, r.get("story"), r.get("stage")) for repo, r in recent})
    yesterday = datetime.combine(date.today() - timedelta(days=1), datetime.min.time()).timestamp()
    state = failure_log.read_json(shown.with_name("spend-day.json"))  # read on before spend_line
    state, partial = usage_sessions.day_spend(state, yesterday, SPEND_SECONDS)
    waiting = [i for i in cmd_owner.open_items() if not i.get("slowdown")]  # oldest first
    slow = [line for line, one in slowdowns.confirmed(slowdowns.figure_series(rows))
            if one["what"].endswith(" minutes")]
    lines = []
    if waiting:
        oldest, kinds = waiting[0], Counter(map(cmd_owner.kind, waiting)).most_common(3)
        age = (datetime.now().astimezone() - datetime.fromisoformat(oldest["created"])).days
        named = ", ".join(f"{n} {figures.text(kind, 60)}" for kind, n in kinds)
        lines = [f"{len(waiting)} open decisions, the largest kinds {named}; the oldest, "
                 f"#{oldest['id']}, is {age} days old, recommendation: "
                 f"{figures.text(oldest.get('recommend') or 'none', 200)}"]
    lines.append(f"Stories in the last day: {ended['landed']} landed, {ended['closed']} closed.")
    if waiting or slow:
        stops = Counter(figures.stop_kind(str(r.get("reason", "")), str(r.get("code", "")))
                        for _, r in figures.usage_stops(recent))
        lines += [f"Top stop reason: {kind}, {n} time(s)." for kind, n in stops.most_common(1)]
        lines += ["Slower than usual: " + " ".join(slow)] if slow else []
    total = figures.dollar_words(sum(state["sessions"].values()))
    lines.append(f"Spend since yesterday: {total}{' (partial)' if partial else ''} at API prices.")
    text = ("\n" if waiting or slow else " ").join(lines)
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
    """Ask for a paste-ready handoff note and a /clear, for a chat auto-compacted twice or a day old (repeated every six hours) or
    a prompt of the owner's that asks for a handoff, or '' (#2577, #3090)."""
    if not (session := owner_typed(data)):
        return ""
    if re.search(r"\bhand[- ]?off\b", str(data.get("prompt") or ""), re.I):
        return HANDOFF_ASK
    count, first = 0, None
    with contextlib.suppress(OSError):
        for row in usage_sessions.rows(Path(str(data.get("transcript_path") or ""))):
            if first is None:  # a line with no readable time leaves the age unknown until one has it
                with contextlib.suppress(KeyError, ValueError, TypeError, AttributeError):
                    first = usage_sessions.iso_epoch(row["timestamp"])
            count += row.get("subtype") == "compact_boundary" and (row.get("compactMetadata") or {}).get("trigger") == "auto"
    age = now - first if first else 0
    if count < 2 and age < THREAD_AGE:
        return ""
    marker = mark_path(f"thread-{session}")
    shown = failure_log.read_json(marker)
    if shown and count <= shown.get("count", 0) and now - shown.get("at", 0) < THREAD_REPEAT:
        return ""
    failure_log.write_private(marker, json.dumps({"count": count, "at": now}))
    return (f"This chat has been summarized {count} time(s) by auto-compaction and its first entry is "
            f"{int(age // 3600)} hours old, so detail may be lost. {HANDOFF_ASK}")


def restart_note(data: dict, now: float) -> str:
    """Recommend a restart, once a day, once this computer has been up UPTIME_LIMIT or more, for a prompt the owner typed, or '' (#2577)."""
    restart = f"restart-shown-{date.today()}"
    if not owner_typed(data) or (failure_log.home() / "marks" / restart).exists() or uptime(now) < UPTIME_LIMIT:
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
    notes = [audit_trigger_note(data), digest(data), spend_line(data), handoff_note(data, now), restart_note(data, now)]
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
