#!/usr/bin/env python3
"""Claude Code PreToolUse hook helper (Bash, Monitor): refuses a watch that wakes a session on every event of a drain (#1490, #3146), and a wait that can
never end (#1614).

A Monitor, or a background Bash command, that follows the run or drain log or runs plain `olivercode watch` spends tokens on every landing. A session
waits with `olivercode watch REPO --until-exit`, which prints once, or `python3 -m lib.cmd_headsdown follow`, which prints once a question or the run's
end: as a background Bash command, since a Monitor expires at most every 30 minutes and wakes the session to restart it for nothing. A foreground
command and a one-off read pass. It matches the command's text, so it narrows the habit and does not seal it: a follower hidden in a script file passes.
Fails open on anything it cannot parse.

A `while` or `until` loop that runs `pgrep` and `sleep` is refused, foreground or background, unless it counts its attempts, reads a clock or runs in a shell under `timeout`.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import policy  # noqa: E402

RUN_LOG = "run-log"
DRAIN_LOG = re.compile(r"drain-[^/\s]+\.log")  # scripts/lib/cmd_drain.py::detach writes logs/drain-REPO.log
LOOPS = {"while", "until", "for"}
REFUSAL = ("Refused: this watch wakes the session on every drain event. Run `olivercode watch REPO --until-exit` in the background, which prints one "
           "line when the drain ends. Live updates stay in the owner's terminal. See docs/RULES.md, Execution.")
MONITOR_WAIT = ("Refused: a Monitor expires at most every 30 minutes and wakes the session to restart it, even though this command already returns on "
                "its own. Run the same command as a background Bash call instead. See docs/RULES.md, Execution.")
# A bounded loop compares something and moves it: a counter step, or a clock read. `-gt 0` on a pgrep count moves nothing.
COMPARES = re.compile(r"(?<!\S)(-(lt|le|gt|ge|eq|ne)|<|[<>=!]=)(?!\S)|(\w|\+\+|--)(<=?|[=!]=)\$?\w")
MOVES = re.compile(r"[A-Za-z_](\+\+|--)(?!\w)|\+\+[A-Za-z_]|[+-]=|\bSECONDS\b|\bdate\b|"
                   r"\b([A-Za-z_]\w*) ?= ?(?:\$[ (\[]*)?(?:expr )?(?:\$?\2 ?[+-] ?(?!0\b)\$?\w|[1-9]\d* ?\+ ?\$?\2\b)")  # `t=$((t+10))`
TESTS = re.compile(r"\(\([^;\n]*?\)\)|\[\[[^;\n]*?\]\]")  # where `>` compares and does not redirect
ENDLESS = ("Refused: this loop waits on `pgrep` with no time limit or attempt count, so it can poll for a day. Bound it: "
           "`for i in $(seq 60); do pgrep -f NAME >/dev/null || break; sleep 10; done`, or "
           "`timeout 600 bash -c 'while pgrep -f NAME >/dev/null; do sleep 10; done'`.")


def _follows(args: list[str]) -> bool:
    """True when a `tail` flag keeps it reading: -f, -F, either in a cluster, or --follow."""
    return any(a.startswith("--follow") or (a[:1] == "-" and a[1:2] != "-" and ("f" in a or "F" in a)) for a in args)


def _timed(words: list[str], args: list[str]) -> bool:
    """True when `timeout` wraps the command that `args` follow."""
    return bool({"timeout", "gtimeout"} & {os.path.basename(w) for w in words[:len(words) - len(args)]})


def _endless(command: str, depth: int = 0) -> bool:
    """True when a `while` or `until` loop runs `pgrep` and `sleep` with no bound, here or in a shell body without `timeout`."""
    # shortcut: reads the loop's words, not its logic, so a counter that never stops it passes; parse the condition if one polls for hours
    try:
        segments = list(policy.commands(TESTS.sub(lambda m: m[0].replace(">", "<"), command), policy.NESTING))  # a shell body is read below, so `timeout` can bound it
        bodies = []
        for match in policy.HEREDOC.finditer(command):
            line = command.rfind("\n", 0, match.start()) + 1
            feeding = list(policy.segments(command[line:match.start()]))
            if feeding and not _timed(feeding[-1], policy.head(feeding[-1])[1]):
                bodies += policy.shell_heredoc_bodies(command[line:match.end()])
    except ValueError:
        return False
    loops: list[tuple[str, set[str], list[str]]] = []  # each open loop's keyword, command names and words
    for words in segments:
        stepped = words[:len(words) - len(policy.unwrap(words)[1])]
        name, args = policy.head(words)
        loops += [(w, set(), []) for w in [*stepped, name] if w in LOOPS]  # `while ((...))` leaves the keyword alone
        for _, names, seen in loops:
            names.add(name)
            seen.extend(words)
        if "done" in stepped and loops:
            keyword, names, seen = loops.pop()
            text = " ".join(seen)
            if keyword != "for" and {"pgrep", "sleep"} <= names and not (COMPARES.search(text) and MOVES.search(text)):
                return True
        if _timed(words, args):
            continue
        if name == "eval":
            bodies.append(" ".join(args))
        elif name in policy.SHELLS:
            bodies += [body for flag, body in zip(args, args[1:]) if flag[:1] == "-" and flag[1:2] != "-" and "c" in flag][:1]
    return depth < 2 and any(_endless(body, depth + 1) for body in bodies)


def _resolved(name: str, args: list[str]) -> tuple[str, list[str]]:
    """The real command and its arguments, unwrapped from `python3 script.py ...` or `python3 -m module.path ...`."""
    if not (name.startswith("python") and args):
        return name, args
    if args[0] == "-m" and len(args) > 1:
        return args[1].rsplit(".", 1)[-1], args[2:]
    return os.path.basename(args[0]), args[1:]


def reason(data: dict) -> str:
    """The refusal for a Bash or Monitor call that waits with no end, for a Monitor that waits on a command which already returns by itself (the heads
    down follow, or the watch that prints once), or for a Monitor or background Bash call that follows the run or drain log or runs plain
    `olivercode watch`, or an empty string."""
    tool, tool_input = data.get("tool_name"), data.get("tool_input") or {}
    command = str(tool_input.get("command") or "")
    if tool in ("Bash", "Monitor") and _endless(command):
        return ENDLESS
    if not (tool == "Monitor" or (tool == "Bash" and tool_input.get("run_in_background"))):
        return ""
    logged = any(RUN_LOG in w or DRAIN_LOG.search(w) for words in policy.commands(command) for w in words)  # also a path held in a variable
    for stepped, _, name, args in policy.commands_with_env(command):
        looped = bool(LOOPS & {*stepped, name})
        name, args = _resolved(name, args)
        if tool == "Monitor" and ((name == "olivercode" and args[:1] == ["watch"] and "--until-exit" in args) or
                                   (name == "cmd_headsdown" and args[:1] == ["follow"])):
            return MONITOR_WAIT
        if name == "olivercode" and args[:1] == ["watch"] and "--until-exit" not in args:
            return REFUSAL
        if logged and (looped or (name == "tail" and _follows(args))):
            return REFUSAL
    return ""
