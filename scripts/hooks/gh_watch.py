#!/usr/bin/env python3
"""Claude Code PostToolUse and PostToolUseFailure hook (Bash): records a GitHub rate limit that gh or its API reports.

The record is what gh_guard.py reads, so one agent hitting the limit holds every other agent's gh calls.
Fails open on anything it cannot parse.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import gh_budget, gh_cost  # noqa: E402
from gh_guard import count_writes, gh_steps, uses_gh  # noqa: E402
from session_check import failed_open  # noqa: E402


# Programs that only move between folders or read and print text, with the shell words that join them.
READERS = {"cd", "pushd", "popd", "pwd", "ls", "cat", "tac", "nl", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "sed",
           "awk", "cut", "sort", "uniq", "tr", "column", "diff", "jq", "echo", "printf", "read", "test", "[", "[[", "true", "false",
           "for", "done", "fi"}
GIT_READERS = {"diff", "show", "log", "status", "blame", "grep"}
# The readers that print a file's lines as the file holds them.
PRINTERS = {"cat", "tac", "head", "tail", "grep", "egrep", "fgrep", "rg", "sed", "awk", "cut", "sort", "uniq", "column", "jq"}
NO_LINES = re.compile(r"-[A-Za-z]*[clLq][A-Za-z]*|--(?:count|quiet|silent|files-with(?:out)?-match(?:es)?)")
OWN = r"(?:gh: |GraphQL: |HTTP (?:403|429)\b)"
# A line that is an error from gh or its API: gh's own line, also straight after the response body it ends, or the
# error response `gh api` prints.
GH_ERROR = re.compile(rf'(?:(?:\{{.*)?\}}(?=gh: ))?{OWN}|\{{\s*"errors"\s*:|\{{\s*"(?=(?:message|documentation_url)").*"documentation_url"')
# gh's line after the words of the action that failed, as a script prints it. Those words may quote something, such as
# a query, but a line of code, a diff or gh's line inside a quote is none.
AFTER_WORDS = re.compile(rf"""[^\s#>|+\-"'`](?:[^"'`]|"[^"]*"|'[^']*')*?(?:: | \(){OWN}""")


def _reads(words: list[str]) -> bool:
    head = os.path.basename(words[0])
    if head != "git":
        return head in READERS
    rest = words[1:]
    while rest and rest[0].startswith("-"):
        rest = rest[2 if rest[0] in ("-C", "-c") else 1:]
    return bool(rest) and rest[0] in GIT_READERS


def _shown(words: list[str], lines: list[str]) -> list[str]:
    """The lines of one file that a printing step puts in the output."""
    name, args = os.path.basename(words[0]), words[1:]
    if any(re.match(r"1?>", a) for a in args) or (name.endswith(("grep", "rg")) and any(map(NO_LINES.fullmatch, args))):
        return []
    if name in ("head", "tail"):
        given = re.search(r" (?:-n ?|--lines[= ]|-(?=\d))([+-]?\d+)", " " + " ".join(args))
        count = given.group(1) if given else "10"
        n = abs(int(count))
        if name == "head":
            return lines[:-n or None] if count.startswith("-") else lines[:n]
        return lines[max(n - 1 if count.startswith("+") else len(lines) - n, 0):]
    if name == "sed" and "-n" in args:
        for found in filter(None, (re.fullmatch(r"(\d+)(?:,(\d+|\$))?p", a) for a in args)):
            first, last = int(found[1]), found[2] or found[1]
            return lines[first - 1:None if last == "$" else int(last)]
    return lines


def _printed(command: str, cwd: str) -> Counter:
    """The file lines the printing steps put in the output.
    shortcut: a file named through a glob, a folder search, `git show rev:path` or a variable the command sets is not
    found, and a pipe or a filter such as a grep pattern that holds lines back still counts them. Resolve the one that
    starts or hides a hold."""
    start = here = Path(cwd or ".")
    lines: Counter = Counter()
    loops: dict[str, list[str]] = {}
    for _, words, _ in gh_steps(command):
        words = [os.path.expanduser(os.path.expandvars(w)) for w in words]
        if words[0] == "cd" and words[1:]:
            here = here / words[-1]
        elif words[0] == "for" and words[2:3] == ["in"]:
            loops[f"${words[1]}"] = loops[f"${{{words[1]}}}"] = words[3:]
        elif os.path.basename(words[0]) in PRINTERS:
            for word in (name for w in words[1:] for name in loops.get(w, [w])):
                try:
                    # the payload's folder may already be the one a `cd` moved to
                    path = next((p for p in (here / word, start / word) if p.is_file()), None)
                    if path and path.stat().st_size <= 1_000_000:
                        lines.update(_shown(words, path.read_text(encoding="utf-8", errors="replace").splitlines()))
                except OSError:
                    continue
    return lines


def saw_limit(command: str, output: str, cwd: str = "") -> str:
    """The output lines that are a limit refusal from gh or its API, "" when none is. A command that only reads and
    prints reports none, whatever it prints. A script, or a command that writes, may put words before gh's line, while
    a gh read may not, since its titles and comments can quote one. A line a printed file holds is dropped once for
    each time the file holds it, so gh's own line still counts when it repeats one."""
    steps = [words for _, words, _ in gh_steps(command)]
    if all(_reads(w) for w in steps):
        return ""
    read_only_gh = all(_reads(w) or os.path.basename(w[0]) == "gh" for w in steps) and count_writes(command) == 0
    found = [line for line in output.splitlines() if gh_budget.is_limit(line)
             and (GH_ERROR.match(line) or (not read_only_gh and AFTER_WORDS.match(line)))]
    if found:
        printed = _printed(command, cwd)
        found = list((Counter(found) - printed).elements())
    return "\n".join(found)


def main() -> int:
    try:
        data = json.load(sys.stdin)
        command = (data.get("tool_input") or {}).get("command") or ""
        session, key = data.get("session_id") or "", data.get("tool_use_id") or ""
        cwd = data.get("cwd") or ""
        response = data.get("tool_response") or data.get("error") or ""  # a failed call passes its output as `error`
        output = "\n".join(str(v) for v in response.values()) if isinstance(response, dict) else str(response)
    except (json.JSONDecodeError, AttributeError):
        return 0
    refused = saw_limit(command, output, cwd)
    if refused:
        gh_budget.note_limit(who="gh_watch", resources=gh_budget.limit_resources(command, refused))
    if key and uses_gh(command):
        gh_cost.note_after(key, session, command)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 -- fail open with a stderr note (docs/RULES.md)
        failed_open("gh_watch", exc)
        raise SystemExit(0)
