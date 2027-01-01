#!/usr/bin/env python3
"""Claude Code Stop hook: catches a turn that promises work without doing it, hands the owner a step, or ends with the audit open.
Fails open on anything it cannot parse -- a hook that blocks a legitimate stop because of its own bug is worse than a missed catch.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills" / "audit" / "scripts"))
from model_guard import owner_text  # noqa: E402
from lib import cmd_found, failure_log, spend_record, usage_sessions  # noqa: E402
from lib.failure_log import failed_open  # noqa: E402
import audit  # noqa: E402

PROMISE_RE = re.compile(
    r"\b(I'?ll|I will|let me|next,? I|now I'?ll)\b[^.]{0,60}"
    r"\b(now|next|then|implement|create|write|add|run|fix|save|build|start|proceed)\b",
    re.IGNORECASE,
)
ASKS_USER_RE = re.compile(
    r"(shall i|would you like|do you want|want me to|let me know|which option|"
    r"say (go|yes|the word)|tell me|your call|if you want|waiting on you|"
    r"(once|when|after|if) you (approve|confirm|say|decide|answer|choose|pick|reply)|"
    r"on your (go|yes|approval|answer))",
    re.IGNORECASE,
)
QUOTED_RE = re.compile(r"```.*?```|`[^`\n]*`|\"[^\"\n]*\"|\u201c[^\u201d\n]*\u201d|^>.*$", re.DOTALL | re.MULTILINE)
# A closing message that hands the owner a step ("you need to run", "please open", or a sentence or bullet that
# starts "open the") needs a tool call in this session that was refused or failed, and one that ran a backticked
# command when the message names any (#550, #622). "open the" inside a sentence only describes.
OWNER_STEP_RE = re.compile(
    r"\b(you(?:'ll| will)? (?:need|have|must|should) to|please (?:run|open|click|install|add|set|paste|enter|log|sign|go|copy|restart|check|create)|"
    r"(?:run|paste|copy) (?:this|the following|these)|"
    r"you (?:can|could) (?:run|open|click|install|paste))|"
    r"(?:^[ \t]*(?:[-*]|\d+[.)])?[ \t]*|(?<=[.!?])[ \t]+)(?:open|click) (?:the|this|your) ",
    re.IGNORECASE | re.MULTILINE,
)
# Words in a Bash result that show the call was refused or failed (#622). Text the agent wrote never counts.
REFUSAL_RE = re.compile(
    r"\b(error|errno|denied|refused|failed|failure|traceback|timed out|blocked|unauthorized|forbidden|"
    r"not found|permission|exit(?:ed)? (?:code|status)? ?[1-9]|exit code: ?[1-9])\b",
    re.IGNORECASE,
)
COMMAND_RE = re.compile(r"`([^`\n]{2,})`")
TAIL_CHARS = 400
SENTENCE_BREAK_RE = re.compile(r"(?<=[.!?;])\s+|\n+")
# A promise that depends on a later event or condition leaves nothing undone in this turn.
CONDITIONAL_RE = re.compile(r"\b(if|when|whenever|unless|later)\b", re.IGNORECASE)
# A question can leave the turn through a tool call: the desktop app's next-step box
# (its `ask` field) or the question tool. The closing text then holds no question mark,
# so a turn that ended waiting on the owner read as an unkept promise.
ASK_TOOLS = ("AskUserQuestion",)
NEXT_STEP_TOOL_SUFFIX = "__wrap_up"


def _asks_by_tool(block: dict) -> bool:
    """True when a tool call puts a question to the owner, readable or not."""
    name = block.get("name", "")
    return name in ASK_TOOLS or (name.endswith(NEXT_STEP_TOOL_SUFFIX) and bool((block.get("input") or {}).get("ask")))


def _current_turn(transcript_path: Path) -> list[dict] | None:
    """The transcript entries since the owner's last message, last first, read from the end back because reading from the start cost over a second."""
    turn: list[dict] = []
    try:
        for obj in usage_sessions.rows(transcript_path, newest_first=True):
            if owner_text(obj):
                break
            turn.append(obj)
    except OSError:
        return None
    return turn


def _last_assistant_turn(turn: list[dict]) -> tuple[str, bool, bool]:
    """Return (closing text, ended with a tool call, whether a tool call asked the owner this turn)."""
    last_text = ""
    last_had_tool = False
    asked = False
    for obj in reversed(turn):
        msg = obj.get("message", obj)
        if obj.get("type") != "assistant" and msg.get("role") != "assistant":
            continue
        content = msg.get("content", [])
        if not isinstance(content, list):
            continue
        texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        tools = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
        asked = asked or any(_asks_by_tool(b) for b in tools)
        if texts or tools:
            last_text = "\n".join(texts).strip()
            last_had_tool = bool(tools)
    return last_text, last_had_tool, asked


def _closing_sentence(tail: str) -> str:
    """The last sentence or line of the tail. A promise earlier in the closing text, such as
    "I'll mention the hook now runs" before a finished summary, does not leave work undone."""
    parts = [p for p in SENTENCE_BREAK_RE.split(tail.strip()) if p.strip()]
    return parts[-1] if parts else ""


def _asks_owner(tail: str) -> bool:
    """Whether the message asks the owner something. A question mark counts when it ends the closing sentence; a mark inside
    quoted or code text, or in an earlier sentence, does not turn the check off."""
    spoken = re.sub(r"```.*?(?:```|$)", " ", tail, flags=re.DOTALL)
    spoken = QUOTED_RE.sub(" ", spoken)
    closing = _closing_sentence(spoken).rstrip(" \t)\"'\u201d*_")
    return closing.endswith("?") or bool(ASKS_USER_RE.search(spoken))


def _is_safe_path(path_str: str) -> bool:
    """Reject a transcript path outside TMPDIR/HOME -- hook input is untrusted."""
    if not path_str:
        return False
    allowed_roots = [Path(os.environ.get("TMPDIR", "/tmp")), Path.home()]
    try:
        resolved = Path(path_str).resolve()
    except OSError:
        return False
    return any(resolved.is_relative_to(root.resolve()) for root in allowed_roots)


def _refused_calls(transcript_path: Path) -> list[str] | None:
    """The command or tool name of every tool call in the session whose result was an error or refusal."""
    calls: dict[str, str] = {}
    refused: list[str] = []
    try:
        for row in usage_sessions.rows(transcript_path):
            for b in usage_sessions.blocks(row):
                if b.get("type") == "tool_use":
                    calls[b.get("id", "")] = f"{b.get('name', '')} {(b.get('input') or {}).get('command', '')}"
                elif b.get("type") == "tool_result":
                    call = calls.get(b.get("tool_use_id", ""), "")
                    # Only a Bash result's words show a refusal: text a Read returns may mention an error (#2376).
                    if b.get("is_error") or (call.startswith("Bash ") and REFUSAL_RE.search(str(b.get("content", "")))):
                        refused.append(call)
    except OSError:
        return None
    return refused


OWNER_LIST_FILE_RE = re.compile(r"(morning|owner|current_state|report|handoff)", re.IGNORECASE)


def _written_owner_lists(turn: list[dict]) -> str:
    """Text this turn wrote with Write or Edit into a morning, owner-list, report or state file (#622)."""
    found: list[str] = []
    for obj in reversed(turn):
        content = obj.get("message", obj).get("content")
        for b in content if isinstance(content, list) else ():
            i = b.get("input") if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") in ("Write", "Edit") else None
            if isinstance(i, dict) and OWNER_LIST_FILE_RE.search(str(i.get("file_path", ""))):
                found.append(str(i.get("content") or i.get("new_string") or ""))
    return "\n".join(found)


def _handoff_without_attempt(text: str, transcript_path: Path) -> bool:
    """True when `text` hands the owner a step and no tool call in this session ran it and was refused (#622)."""
    if not OWNER_STEP_RE.search(text):
        return False
    refused = _refused_calls(transcript_path)
    if refused is None:  # an unreadable transcript holds no turn
        return False
    commands = [c.strip() for c in COMMAND_RE.findall(text)]
    return not any(c in call for c in commands for call in refused) if commands else not refused


FOLLOW_RE = re.compile(r"cmd_headsdown(?:\.py)?\s+follow\b")
AUDIT_RE = re.compile(r"audit\.py\s+run\b")
TASK_ID_RE = re.compile(r"\bID: (\w+)")
TASK_END_RE = re.compile(r"<task-id>(\w+)</task-id>")


def _background_open(transcript_path: Path, command_re: re.Pattern) -> bool:
    """True when this session started a background command matching COMMAND_RE and no task notice has closed it."""
    started: dict[str, str] = {}  # tool call id -> command of a background follow
    open_ids: set[str] = set()
    try:
        for row in usage_sessions.rows(transcript_path):
            for b in usage_sessions.blocks(row):
                if b.get("type") == "tool_use":
                    command = str((b.get("input") or {}).get("command", ""))
                    if (b.get("input") or {}).get("run_in_background") and command_re.search(command):
                        started[b.get("id", "")] = command
                elif b.get("type") == "tool_result" and b.get("tool_use_id") in started and (m := TASK_ID_RE.search(str(b.get("content", "")))):
                    open_ids.add(m[1])
                elif b.get("type") == "text":
                    open_ids -= set(TASK_END_RE.findall(str(b.get("text", ""))))
            if isinstance(content := row.get("message", row).get("content"), str):
                open_ids -= set(TASK_END_RE.findall(content))
    except OSError:
        return False
    return bool(open_ids)


def _follows_live_run(transcript_path: Path) -> bool:
    """True when the heads down run is live and this session's background `follow` is still open."""
    return _background_open(transcript_path, FOLLOW_RE) and bool(spend_record.active(time.time()))


def _open_findings(session: str, transcript_path: Path) -> list[str]:
    """The session's open findings as "#ID text", none for a headless builder, a session that follows a live run, or a list that cannot be read (recorded as a hook crash)."""
    if not session or failure_log.headless():
        return []
    try:
        rows = cmd_found.open_items(session)
    except Exception as exc:  # noqa: BLE001 -- the audit and promise checks still run
        failure_log.record("hook-crash", f"early-stop-guard: found list: {exc!r}")
        return []
    return [f"#{i['id']} {i['text']}" for i in rows] if rows and not _follows_live_run(transcript_path) else []


def _block_reason(input_data: dict) -> str:
    """Why this stop is sent back to work, or "" when it may stand."""
    # Loop guard: never block twice in a row on the same stop.
    if input_data.get("stop_hook_active") is True:
        return ""
    transcript_path = input_data.get("transcript_path", "")
    if not _is_safe_path(transcript_path):
        return ""
    turn = _current_turn(Path(transcript_path))
    if turn is None:
        return ""
    last_text, last_had_tool, asked_owner = _last_assistant_turn(turn)
    # Ended with a tool call (still working) or produced no text -> not an early stop.
    if last_had_tool or not last_text:
        return ""
    tail = last_text[-TAIL_CHARS:]
    if asked_owner:
        return ""
    if _asks_owner(tail):
        return ""
    if _background_open(Path(transcript_path), AUDIT_RE):  # the audit command is still running and closes the audit itself
        return ""
    session = str(input_data.get("session_id") or "")
    left = audit.missing(session)
    held = _open_findings(session, Path(transcript_path))
    if left or held:
        return " ".join(([AUDIT_OPEN_REASON.format(steps=", ".join(left))] if left else []) + ([FOUND_OPEN_REASON.format(list="; ".join(held))] if held else []))
    closing = _closing_sentence(tail)
    promise = PROMISE_RE.search(closing) and not CONDITIONAL_RE.search(closing)
    if promise and not _follows_live_run(Path(transcript_path)):
        return PROMISE_REASON
    if _handoff_without_attempt(tail + "\n" + _written_owner_lists(turn), Path(transcript_path)):
        return HANDOFF_REASON
    return ""


PROMISE_REASON = (
    "The previous response ended by stating an intent to do work without "
    "actually doing it. Do that work now with tool calls. End the turn only "
    "when the task is complete or you are blocked on input only the user can "
    "provide."
)
AUDIT_OPEN_REASON = (
    "This session's audit is still open. Missing step(s): {steps}. Do each in order and record it with "
    "`findings.py LEDGER step --session SESSION --step NAME` (skills/audit/scripts/findings.py), then run "
    "`findings.py LEDGER report --full` until it prints \"report: complete.\" End the turn only to ask the owner a question."
)
FOUND_OPEN_REASON = (
    "This session found problems it has not filed: {list}. Close each with `olivercode found done ID --story N` after filing "
    "a story, or `olivercode found done ID --reason \"TEXT\"` when it needs none. End the turn only to ask the owner a question."
)
HANDOFF_REASON = (
    "The previous response hands the owner a step that no tool call in this session ran and saw refused. Run the "
    "step yourself first, even when an earlier list names it. If a tool refuses it, name the command and the error, "
    "then list the one step only the owner can take."
)


def main() -> int:
    try:
        input_data = json.load(sys.stdin)
    except json.JSONDecodeError:
        input_data = {}
    reason = _block_reason(input_data)
    if reason:
        print(json.dumps({"decision": "block", "reason": reason}))
        return 0

    print(json.dumps({}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 -- fail open, never block on the hook's own bug
        failed_open("early-stop-guard", exc)
        print(json.dumps({}))
        raise SystemExit(0)
