#!/usr/bin/env python3
"""Claude Code PreToolUse hook helper (Bash, Edit, Write): enforces the repo's .olivercode/policy.json
and refuses a new code comment with contrast framing.

A command or path outside the policy is denied with the rule that applies, and a trigger (a push,
a mass delete) asks first. Each decision is written to the
failure log. A repo with no policy, and a folder outside any repo, get the headless download rule and the comment check. Fails open on anything it cannot parse, because
a guard that blocks a legitimate action on its own bug costs more than the case it misses.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from lib import policy, repo_checks, repo_gates  # noqa: E402


def contrast_comment(tool_input: dict, path: Path) -> policy.Decision | None:
    """The refusal for a comment or docstring line with contrast framing that this Write or Edit adds."""
    # shortcut: only the suffixes the style gate reads, so add one when its comments need the check
    if path.suffix not in repo_checks.CODE_SUFFIXES:
        return None
    sys.path.append(str(HERE.parents[1] / "skills" / "audit" / "scripts"))
    from fleet_check import CONTRAST, QUOTED  # here, so a missing audit skill fails this check alone

    before = path.read_text(encoding="utf-8") if path.is_file() else ""
    after = tool_input.get("content")
    if after is None:
        after = before
        for edit in tool_input.get("edits") or [tool_input]:
            after = after.replace(edit.get("old_string", ""), edit.get("new_string", ""), -1 if edit.get("replace_all") else 1)

    def comments(text: str) -> list[tuple[int, str]]:
        spans = repo_checks._py_spans(text) if path.suffix == ".py" else repo_checks._braced_spans(text, path.name)
        return [(n, line.strip()) for n, line in spans[0]]

    kept = {line for _, line in comments(before)}
    for n, line in comments(after):
        if line not in kept and CONTRAST.search(QUOTED.sub("", line.replace('"""', ""))):
            return policy.Decision("deny", "comment.contrast", f"Line {n} adds a comment with contrast framing: {line[:120]!r}. "
                                   "State what the code does and what it is for.")
    return None


def decide(data: dict) -> tuple[policy.Decision | None, str]:
    cwd = Path(data.get("cwd") or ".")
    tool_input = data.get("tool_input") or {}
    file_path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    command = tool_input.get("command") or ""
    base = Path(file_path).parent if file_path and Path(file_path).is_absolute() else cwd
    via, aimed = policy.command_dir(command) if command and not file_path else ("", "")
    if aimed:  # the command acts on the repo it names
        base = cwd / Path(aimed).expanduser()
    # A write into a folder that does not exist yet belongs to the repo of its nearest existing folder.
    while not base.is_dir() and base != base.parent:
        base = base.parent
    root = repo_gates.repo_root(base) or (repo_gates.repo_root(cwd) if aimed else None)  # a folder outside any repo leaves the cwd repo's policy in force
    repo = root.name if root else ""
    rules = policy.load(root) if root else None
    if file_path:
        denied = None if rules is None else policy.evaluate_path(rules, root, file_path)
        return denied or contrast_comment(tool_input, cwd / file_path), repo
    if rules is None:  # a policy file holding {} still gets the built-in denials
        return (policy.headless_download(command) if command else None), repo
    return (policy.evaluate_bash(rules, command, str(cwd if via == "-C" else root), root) if command else None), repo
