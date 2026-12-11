#!/usr/bin/env python3
"""Claude Code PreToolUse hook helper (Bash, Monitor): refuses a watch that wakes a session on every event of a drain (#1490), and a wait that can never end (#1614).

A Monitor, or a background Bash command, that follows the run log or runs plain `olivercode watch` spends tokens on every landing. A session waits with
`olivercode watch REPO --until-exit`, which prints once. A foreground command and a one-off read pass. It matches the command's text, so it narrows the
habit and does not seal it: a follower hidden in a script file passes. Fails open on anything it cannot parse.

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
LOOPS = {"while", "until", "for"}
KEYWORDS = LOOPS | {"do", "then", "else", "elif", "if", "!", "{", "time"}  # a shell word that can stand before the command it runs
REFUSAL = ("Refused: this watch wakes the session on every drain event. Run `olivercode watch REPO --until-exit` in the background, which prints one "
           "line when the drain ends. Live updates stay in the owner's terminal. See docs/RULES.md, Execution.")
# A bounded loop compares something and moves it: a counter step, or a clock read. `-gt 0` on a pgrep count moves nothing.
COMPARES = re.compile(r"(?<!\S)(-(lt|le|gt|ge|eq|ne)|<|[<>=!]=)(?!\S)|(\w|\+\+|--)(<=?|[=!]=)\$?\w")
MOVES = re.compile(r"[A-Za-z_](\+\+|--)(?!\w)|\+\+[A-Za-z_]|[+-]=|\bSECONDS\b|\bdate\b|"
                   r"\b([A-Za-z_]\w*) ?= ?(?:\$[ (\[]*)?(?:expr )?(?:\$?\2 ?[+-] ?(?!0\b)\$?\w|[1-9]\d* ?\+ ?\$?\2\b)")  # `t=$((t+10))`
TESTS = re.compile(r"\(\([^;\n]*?\)\)|\[\[[^;\n]*?\]\]")  # where `>` compares and does not redirect
SUBSTITUTION = re.compile(r"(?:\$\(|`)([^`]*)")  # a quoted one stays inside its word
ENDLESS = ("Refused: this loop waits on `pgrep` with no time limit or attempt count, so it can poll for a day. Bound it: "
           "`for i in $(seq 60); do pgrep -f NAME >/dev/null || break; sleep 10; done`, or "
           "`timeout 600 bash -c 'while pgrep -f NAME >/dev/null; do sleep 10; done'`.")


def _follows(args: list[str]) -> bool:
    """True when a `tail` flag keeps it reading: -f, -F, either in a cluster, or --follow."""
    return any(a.startswith("--follow") or (a[:1] == "-" and a[1:2] != "-" and ("f" in a or "F" in a)) for a in args)


def _timed(words: list[str], args: list[str]) -> bool:
    """True when `timeout` wraps the command that `args` follow."""
    return bool({"timeout", "gtimeout"} & {os.path.basename(w) for w in words[:len(words) - len(args)]})


def _substituted(word: str) -> set[str]:
    """The names of the commands a word substitutes."""
    try:
        return {policy.head(words)[0] for body in SUBSTITUTION.findall(word)
                for words in policy.segments(body)}
    except ValueError:
        return set()


def _endless(command: str, depth: int = 0) -> bool:
    """True when a `while` or `until` loop runs `pgrep` and `sleep` with no bound, here or in a shell body without `timeout`."""
    # shortcut: reads the loop's words, not its logic, so a counter that never stops it passes; parse the condition if one polls for hours
    try:
        segments = list(policy.segments(TESTS.sub(lambda m: m[0].replace(">", "<"), command)))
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
        name, args = policy.head(words)
        while name in KEYWORDS:
            if name in LOOPS:  # `while ((...))` leaves the keyword alone in its segment
                loops.append((name, set(), []))
            name, args = policy.head(args)
        for _, names, seen in loops:
            names.update({name}, *map(_substituted, words))
            seen.extend(words)
        if name == "done" and loops:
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


def reason(data: dict) -> str:
    """The refusal for a Bash or Monitor call that waits with no end, or for a Monitor or background Bash call that follows the run log or runs
    plain `olivercode watch`, or an empty string."""
    tool, tool_input = data.get("tool_name"), data.get("tool_input") or {}
    command = str(tool_input.get("command") or "")
    if tool in ("Bash", "Monitor") and _endless(command):
        return ENDLESS
    if not (tool == "Monitor" or (tool == "Bash" and tool_input.get("run_in_background"))):
        return ""
    for _, name, args in policy.commands_with_env(command):
        looped = name in LOOPS
        while name in KEYWORDS and args:
            words = policy.unwrap(args)[1]
            name, args = (os.path.basename(words[0]), words[1:]) if words else ("", [])
        if name.startswith("python") and args:
            name, args = os.path.basename(args[0]), args[1:]
        if name == "olivercode" and args[:1] == ["watch"] and "--until-exit" not in args:
            return REFUSAL
        if RUN_LOG in command and (looped or (name == "tail" and _follows(args))):
            return REFUSAL
    return ""
