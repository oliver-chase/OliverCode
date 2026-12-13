#!/usr/bin/env python3
"""Claude Code PreToolUse hook helper (Bash): refuses `git reset --hard` where it could erase another session's work.

A main checkout is shared by every session, and a tree with uncommitted changes holds work that a hard reset destroys with no way back.
A clean linked worktree holds nothing to lose, so the reset is allowed there. Fails open on anything it cannot parse.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import commit_guard  # noqa: E402
from lib import gitfiles  # noqa: E402

RULES_DOC = "See docs/RULES.md, Execution."


def reason(command: str, cwd: Path) -> str:
    """The refusal for a `git reset --hard` in a main checkout or a tree with uncommitted changes, or an empty string."""
    # No raw-text prefilter here: _commits parses the shell line itself, so a verb split by
    # quoting still reaches it.
    for where, _keys, _env, args in commit_guard._commits(command, cwd, verbs=("reset",)):
        if args is None:  # an alias chain too deep to follow, refused as commit_guard refuses it
            return ("Refused: an alias chain is too deep to check for `git reset --hard`. "
                    f"Shorten it and run again. {RULES_DOC}")
        if not any(len(a) > 3 and "--hard".startswith(a) for a in args):  # git takes any unambiguous prefix
            continue
        while not where.is_dir() and where != where.parent:
            where = where.parent
        top = gitfiles.run(where, "rev-parse", "--show-toplevel", timeout=10)
        if top.returncode != 0 or not top.stdout.strip():
            continue
        root = Path(top.stdout.strip())
        if (root / ".git").is_dir():
            return f"Refused: `git reset --hard` in {root.name}'s main checkout, shared by every session. Use `git merge --ff-only origin/main`. {RULES_DOC}"
        dirty = gitfiles.run(where, "status", "--porcelain", "--untracked-files=no", timeout=10)
        if dirty.returncode == 0 and dirty.stdout.strip():
            return f"Refused: `git reset --hard` in {root.name} would erase uncommitted changes. Commit them or save them with `olivercode wip`. {RULES_DOC}"
    return ""
