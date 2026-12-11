#!/usr/bin/env python3
"""Claude Code PreToolUse hook helper (Bash): refuses a clone, worktree or `gh repo create` made outside its home, and a scratch file (out-*, scratch-*, tmp-*, *-copy, *-backup*) written into the session folder, ~/Documents or the worktrees folder.

Repos live under repoRoot and worktrees under repoRoot/_worktrees.noindex (scripts/lib/placement_gate.py).
The hook reads every simple command in the line and refuses `git clone` and `git worktree add`
whose destination falls outside. Fails open on anything it cannot parse, because a guard that
blocks a legitimate command on its own bug costs more than the case it misses.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from lib import placement_gate, policy  # noqa: E402


def reason(command: str, cwd: Path, request: Callable[[], str] = lambda: "") -> str:
    scratch = ">" in command or any(w in command for w in ("touch", "tee", "cp", "mv", "mkdir"))
    clone = "git" in command and ("clone" in command or "worktree" in command)
    create = "gh" in command and "create" in command
    if not (clone or create or scratch):
        return ""
    try:
        for words in policy.lex(policy.read_line(command, bodies=True)):
            words = policy.unwrap(words)[1]  # the command that runs, so `echo git clone x` names no clone
            why = (placement_gate.violation(words, cwd) if clone and words[:1] == ["git"] else "") or (
                placement_gate.repo_create_violation(words, cwd) if create and words[:1] == ["gh"] else "")
            why = why or (placement_gate.scratch_violation(words, cwd, request=request) if scratch else "")
            if why:
                return why
    except ValueError:
        return ""
    return ""
