#!/usr/bin/env python3
"""Claude Code PreToolUse hook helper (Bash): refuses `git reset --hard`, `git checkout .`, `git restore .` and `git clean -f` where they could erase another session's work (a reset also in a main checkout).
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


def _erases(verb: str, args: list[str]) -> bool:
    """Whether `git VERB ARGS` is a whole-tree form: a hard reset, a checkout or restore of `.`, or a forced clean that is not a dry run."""
    short = "".join(a[1:] for a in args if a[:1] == "-" and a[:2] != "--")
    if verb == "reset":
        return any(len(a) > 3 and "--hard".startswith(a) for a in args)  # git takes any unambiguous prefix
    if verb == "clean":
        return ("f" in short or "--force" in args) and "n" not in short and "--dry-run" not in args
    staged_only = verb == "restore" and ("S" in short or "--staged" in args) and "W" not in short and "--worktree" not in args
    return "." in args and not staged_only


def reason(command: str, cwd: Path) -> str:
    """The refusal for a `git reset --hard`, `checkout .`, `restore .` or `clean -f` that would erase uncommitted work (a reset also in a main checkout), or an empty string."""
    # No raw-text prefilter here: commits parses the shell line itself, so a verb split by
    # quoting still reaches it.
    for verb in ("reset", "checkout", "restore", "clean"):
        for where, _keys, _env, args in commit_guard.commits(command, cwd, verbs=(verb,)):
            if args is None:  # an alias chain too deep to follow, refused as commit_guard refuses it
                return ("Refused: an alias chain is too deep to check for `git reset --hard`. "
                        f"Shorten it and run again. {RULES_DOC}")
            if not _erases(verb, args):
                continue
            while not where.is_dir() and where != where.parent:
                where = where.parent
            top = gitfiles.run(where, "rev-parse", "--show-toplevel", timeout=10)
            if top.returncode != 0 or not top.stdout.strip():
                continue
            root = Path(top.stdout.strip())
            if verb == "reset" and (root / ".git").is_dir():
                return f"Refused: `git reset --hard` in {root.name}'s main checkout, shared by every session. Use `git merge --ff-only origin/main`. {RULES_DOC}"
            if verb == "clean":
                lost = gitfiles.run(where, "ls-files", "--others", "--exclude-standard", timeout=10)
            else:
                lost = gitfiles.run(where, "status", "--porcelain", "--untracked-files=no", timeout=10)
            if lost.returncode == 0 and lost.stdout.strip():
                what = "`git reset --hard`" if verb == "reset" else f"`git {verb}`"
                return f"Refused: {what} in {root.name} would erase uncommitted {'files' if verb == 'clean' else 'changes'}. Commit them or save them with `olivercode wip`. {RULES_DOC}"
    return ""
