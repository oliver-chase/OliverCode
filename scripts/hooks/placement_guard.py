#!/usr/bin/env python3
"""Claude Code PreToolUse hook helper (Bash): refuses a clone, worktree or `gh repo create` made outside its home, and a scratch file (out-*, scratch-*, tmp-*, *-copy, *-backup*) written into the session folder, ~/Documents or the worktrees folder.
The Write and Edit tools are checked by pretool_guard through placement_gate.write_violation.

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
    try:
        for words in policy.write_segments(command):
            words = policy.unwrap(words)[1]  # the command that runs, so `echo git clone x` names no clone
            here = cwd  # the folder this command runs in; a later one runs where `cd` moved
            cwd = Path(policy.after_cd(str(cwd), *policy.head(words)))
            why = (placement_gate.violation(words, here) if words[:1] == ["git"] else "") or (
                placement_gate.repo_create_violation(words, here) if words[:1] == ["gh"] else "")
            why = why or placement_gate.scratch_violation(words, here, request=request)
            if why:
                return why
    except ValueError:
        return ""
    return ""
