#!/usr/bin/env python3
"""Claude Code PreToolUse hook helper (Agent): keeps a subagent on Sonnet unless the owner named another model.

Delegated work runs on Sonnet. The owner names another model in chat and that model then holds for the session, so the
guard reads the owner's messages in the session transcript and allows the model they mention. An Agent call with
Sonnet always passes. A general-purpose or untyped call with no model would inherit the thread's model, so it is given
Sonnet unless the owner named Opus; any other subagent type keeps its definition's model. Fails open on any error and on
an unreadable transcript.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

AGENT_TOOLS = {"Agent", "Task"}
FAMILIES = ("opus", "haiku", "fable")


def _family(model: str) -> str:
    """The model family a name stands for, such as opus for claude-opus-4-1, or the lowercased name when it is none of them."""
    name = model.strip().lower()
    return next((f for f in (*FAMILIES, "sonnet") if f in name), name)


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


def owner_text(entry) -> str:
    """What the owner typed in one transcript entry, or "" when a tool, a skill, the system or another session wrote it."""
    message = entry.get("message") if isinstance(entry, dict) else None
    if not isinstance(message, dict) or message.get("role") != "user" or entry.get("isMeta"):
        return ""  # isMeta entries are loaded skills and injected text
    content = message.get("content")
    if isinstance(content, list):
        content = [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(t for t in ([content] if isinstance(content, str) else content or []) if from_owner(t))


def owner_messages(transcript: str) -> list[str]:
    """The owner's typed messages in this session, oldest first."""
    messages = []
    with Path(transcript).open(encoding="utf-8", errors="replace") as f:
        for raw in f:
            try:
                messages.append(owner_text(json.loads(raw)))
            except json.JSONDecodeError:
                continue
    return [m for m in messages if m]


def _owner_text(transcript: str) -> str:
    """Everything the owner typed in this session."""
    return "\n".join(owner_messages(transcript))


def _owner_named(data: dict, family: str) -> bool:
    """Whether the owner mentioned this model family in the session."""
    transcript = str(data.get("transcript_path") or "")
    return bool(transcript and re.search(rf"\b{re.escape(family)}\b", _owner_text(transcript), re.I))


def default_input(data: dict) -> dict | None:
    """The input of a general-purpose or untyped Agent call with no model, with Sonnet added, or None to leave the call as it is."""
    tool_input = data.get("tool_input") or {}
    if data.get("tool_name") not in AGENT_TOOLS or tool_input.get("model"):
        return None
    if tool_input.get("subagent_type") not in (None, "", "general-purpose") or _owner_named(data, "opus"):
        return None
    return {**tool_input, "model": "sonnet"}


def reason(data: dict) -> str:
    """The refusal for an Agent call on a non-Sonnet model the owner did not name, or an empty string."""
    if data.get("tool_name") not in AGENT_TOOLS:
        return ""
    model = str((data.get("tool_input") or {}).get("model") or "")
    family = _family(model)
    if not model or family == "sonnet" or _owner_named(data, family):
        return ""
    return (f"Delegated work runs on Sonnet unless the owner names {model}. Start the subagent on Sonnet, or leave the model "
            "out. See docs/RULES.md, Execution.")
