#!/usr/bin/env python3
"""Claude Code PreToolUse hook helper (Bash, Edit, Write): enforces the repo's .olivercode/policy.json.

A command or path outside the policy is denied with the rule that applies, and a trigger (a push,
a mass delete) asks first. Each decision is written to the
failure log. A repo with no policy, and a folder outside any repo, get the headless download rule only. Fails open on anything it cannot parse, because
a guard that blocks a legitimate action on its own bug costs more than the case it misses.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from lib import policy, repo_gates  # noqa: E402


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
    if rules is None:  # a policy file holding {} still gets the built-in denials
        return (policy.headless_download(command) if command else None), repo
    if file_path:
        return policy.evaluate_path(rules, root, file_path), repo
    return (policy.evaluate_bash(rules, command, str(cwd if via == "-C" else root), root) if command else None), repo
