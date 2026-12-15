#!/usr/bin/env python3
"""Claude Code PreToolUse hook helper (Bash): refuses a `gh` command while the shared GitHub limit holds.

Any agent that hit the limit was recorded by gh_watch.py, so the others stop before they spend more of
the account's budget. `gh api rate_limit` is free and always allowed. Each write a command holds is counted against
the hourly cap, and a command whose number of writes cannot be read is refused. Fails open on anything it cannot parse.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

from lib import failure_log, gh_budget, gh_cost, gitfiles, policy
from lib.policy import gh_steps, gh_uses, gh_words, step_writes, uses_gh



def _script_word(words: list[str]) -> tuple[str, bool] | None:
    """(the file a command runs, whether a shell was named to read it), or None when it runs no file."""
    if os.path.basename(words[0]) not in policy.SHELLS and words[0] not in ("source", "."):
        return (words[0], False) if "/" in words[0] else None
    options, args = policy.shell_options(words[1:])
    if any(re.fullmatch(r"-[a-z]*n[a-z]*", o) for o in options):  # `bash -n` checks the syntax and runs nothing
        return None
    return (args[0], True) if args else None


def _writes_by_untracked_script(words: list[str], command: str, cwd: Path, depth: int) -> bool:
    """A command that runs a shell script holding a gh write, where no git checkout tracks the script. A script the
    same command writes through a heredoc is read from the heredoc, as its file is not written yet.
    shortcut: a path built from a variable the command sets is not followed, resolve those if scripts slip through."""
    found = _script_word(words)
    if not found:
        return False
    word, by_shell = found
    path = cwd / os.path.expanduser(os.path.expandvars(word))
    text = None
    for m in policy.HEREDOC.finditer(command):
        opening, _, rest = m.group(0).partition("\n")
        line = command[command.rfind("\n", 0, m.start()) + 1:m.start()] + opening
        if any(word in policy._write_targets(*policy.head(words), True) for words in policy.write_segments(line)):
            text = rest.rsplit("\n", 1)[0]
    try:
        exists = path.is_file()
        if text is None:
            if not exists or path.stat().st_size > 1_000_000:
                return False
            text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if not by_shell:
        first = text.split("\n", 1)[0]
        shell = re.match(r"#!.*\b(ba|z|da|k)?sh\b", first) if first.startswith("#!") else word.endswith((".sh", ".bash", ".zsh"))
        if not shell:
            return False
    if count_writes(text, str(cwd), depth + 1) == 0:
        return False
    if not exists:
        return True
    real = path.resolve()
    # 1 is an untracked file and 128 a folder outside any checkout. A git that did not finish refuses nothing.
    return gitfiles.run(real.parent, "ls-files", "--error-unmatch", "--", real.name, timeout=5).returncode in (1, 128)


def count_writes(command: str, cwd: str = "", depth: int = 0, steps: list | None = None) -> int | None:
    """How many writes to GitHub a command sends, or None when the number cannot be read: a write in a loop, run by
    xargs, or in a shell script that git does not track. `steps` is the command's gh_steps when the caller built them."""
    here, total = Path(cwd or "."), 0
    steps = list(gh_steps(command)) if steps is None else steps
    every = [w for words in policy.commands(command, spell=True) for w in words]
    for raw, words, repeated in steps:
        if raw[0] == "cd" and raw[1:]:
            here = here / os.path.expanduser(os.path.expandvars(raw[-1]))
        if depth < 2 and _writes_by_untracked_script(raw, command, here, depth):
            return None
        if step_writes(words, every):
            if repeated:
                return None
            total += 1
    return total


ONE_PER_COMMAND = ("The GitHub writes in this command cannot be counted: one runs in a loop, through xargs or from a shell script git "
                   "does not track. Send one write per command. See docs/RULES.md, Execution.")
# A step that starts with one of these is part of a compound command, so replacing it would break the shell syntax.
COMPOUND_WORDS = policy.KEYWORDS | {"for", "select", "case", "function"}


def refusal(command: str, session: str = "", cwd: str = "", steps: list | None = None) -> str:
    """Why a `gh` command is refused, or '' when it may run. Each write of a command that passes the other checks is counted.
    `steps` is the command's gh_steps when the caller built them."""
    steps = list(gh_steps(command)) if steps is None else steps
    # Counted before the gh test: `bash w.sh` shows no gh until its script is read.
    writes = count_writes(command, cwd, steps=steps)
    if writes is None:
        return ONE_PER_COMMAND
    uses = gh_uses(steps)
    if not uses:
        return ""
    points = "points" in uses
    why = gh_budget.refusal("graphql" if points else "rest") or (points and (gh_budget.points_refusal() or gh_cost.share_refusal(session))) or ""
    if not why and any(os.path.basename(w[0]) == "gh" and gh_words(w)[:2] == ["project", "item-edit"] for _, w, _ in steps):  # one field of one card, about five points each
        why = ("A per-field `gh project item-edit` spends about five points a card. Put every card and field in one input "
               "file for skills/backlog/scripts/batch_project.py. See docs/RULES.md, Execution.")
    lane = "drain" if failure_log.headless() else ""  # a runner's session spends the drain's share
    return why or gh_budget.reserve_call() or (gh_budget.reserve_write(lane=lane, count=writes) if writes else "")


def check(data: dict) -> str:
    """The refusal for one hook payload, or '' when the call may run. A gh call that may run is costed: the GraphQL points
    and REST requests left before it are noted, and gh_watch.py logs the drop afterwards."""
    command = (data.get("tool_input") or {}).get("command") or ""
    steps = list(gh_steps(command))
    why = refusal(command, data.get("session_id") or "", data.get("cwd") or "", steps)
    if not why and data.get("tool_use_id") and gh_uses(steps):
        gh_cost.note_before(data["tool_use_id"])
    return why


def top_level_steps(command: str) -> list[tuple[str, str]] | None:
    """The command as (step, separator) pairs split on `&&`, `;` and newlines outside quotes, or None when it holds
    anything the split cannot keep whole: a pipe, `||`, a substitution, a subshell, a group or a heredoc."""
    steps, buf, quote, i = [], "", "", 0
    while i < len(command):
        c = command[i]
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c in "|`(){<>" or command.startswith("$(", i):
            if c not in "<>" or command.startswith("<<", i):
                return None
        elif c in ";\n" or command.startswith("&&", i):
            sep = "&&" if c == "&" else c
            steps.append((buf, sep))
            buf, i = "", i + len(sep)
            continue
        buf += c
        i += 1
    return None if quote else steps + [(buf, "")]


def hold_only_gh(command: str, why: str) -> str | None:
    """A command with a git step and a gh step, rewritten so each gh step prints the refusal and fails while the git
    steps run as written. None when the command holds no git step or cannot be split safely, which includes a loop or a
    condition, and a command whose writes cannot be counted."""
    steps = top_level_steps(command)
    if why == ONE_PER_COMMAND or not steps or any(COMPOUND_WORDS.intersection(s.split()[:1]) for s, _ in steps):
        return None
    if not any(name == "git" for s, _ in steps for _, _, name, _ in policy.commands_with_env(s)):
        return None
    stub = f"{{ echo {shlex.quote(why)} >&2; false; }}"
    # The stub fails, so a step joined to it by `&&` is skipped and steps after `;` or a newline still run.
    return "".join(f"{stub}{sep}" if uses_gh(s) else f"{s}{sep}" for s, sep in steps)
