#!/usr/bin/env python3
"""Claude Code PreToolUse hook helper (Edit, Write, MultiEdit, Bash): refuses a write that puts a rule into memory.

Rules belong in a skill, a check or a story. Memory holds the owner's preferences and session state, so an entry written
into .claude-optimization/memory that states a rule is refused, whatever story number or path it cites. Auto-memory under
~/.claude/projects is never written. A MEMORY.md line that only adds a pointer link is exempt. A shell write is read from the
parsed command words, so a quoted path or a comment names no target, and a deletion (`rm`, `sed -i` with only `d` commands) is exempt. Fails open on any error.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

MEMORY_PATH = re.compile(r"(?:\.claude-optimization/memory/|\.claude/projects/[^/\s'\"]+/memory/)")
AUTO_MEMORY = re.compile(r"\.claude/projects/[^/\s'\"]+/memory/")
RULE = re.compile(r"\b(?:always|never|must|should|shall|rule|whenever|do not|don'?t|before (?:you|each|every|any)|from now on)\b", re.IGNORECASE)
POINTER_LINE = re.compile(r"^\s*(?:[-*]\s*)?\[[^\]]+\]\([^)]+\)(?:\s*[-:—].*)?$")
DELETE_ONLY = re.compile(r"(?:\s*(?:\d+|\$|/[^/]*/)?(?:,(?:\d+|\$|/[^/]*/))?\s*d\s*;?)+")  # a sed script of only `d` commands

REFUSAL = ("Refused: this write puts a rule into memory, and auto-memory under ~/.claude/projects is never written. Rules belong "
           "in the skill, check or story. See docs/RULES.md, Documents.")


def _written(tool_input: dict) -> str:
    """The text a file tool adds to its target."""
    edits = [e.get("new_string") or "" for e in tool_input.get("edits") or [] if isinstance(e, dict)]
    return "\n".join([tool_input.get("content") or "", tool_input.get("new_string") or "", *edits])


def _only_pointers(path: str, text: str) -> bool:
    lines = [line for line in text.splitlines() if line.strip()]
    return Path(path).name == "MEMORY.md" and bool(lines) and all(POINTER_LINE.match(line) for line in lines)


def _shell_targets(command: str) -> list[str]:
    """The memory paths a parsed shell command writes: redirect, tee, cp, mv and `sed -i` targets."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from lib import policy
    found, here = [], ""
    for words in policy.write_segments(command):
        name, rest = policy.head(words)
        if name == "cd" and rest:
            here = rest[-1]
            continue
        if name == "rm" or (name == "sed" and DELETE_ONLY.fullmatch(next((w for w in rest if not w.startswith("-")), ""))):
            continue  # a deletion writes no rule
        targets = [os.path.join(here, t) if here and not os.path.isabs(t) else t for t in policy._write_targets(name, rest)]
        found += [t for t in targets if MEMORY_PATH.search(t.replace("\\", "/"))]
    return found


def reason(data: dict) -> str:
    """The refusal for a memory write that states a rule or lands in auto-memory, or an empty string."""
    tool_input = data.get("tool_input") or {}
    path = tool_input.get("file_path") or ""
    if path:
        if not MEMORY_PATH.search(path.replace("\\", "/")):
            return ""
        if AUTO_MEMORY.search(path.replace("\\", "/")):
            return REFUSAL
        text = _written(tool_input)
        if _only_pointers(path, text):
            return ""
        targets = [path]
    else:
        text = tool_input.get("command") or ""
        try:
            targets = _shell_targets(text)
        except ValueError:
            return ""
        if not targets:
            return ""
    if any(AUTO_MEMORY.search(t.replace("\\", "/")) for t in targets):
        return REFUSAL
    return REFUSAL if RULE.search(text) else ""
