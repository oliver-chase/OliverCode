"""`olivercode commit-check FILE_OR_TEXT`: run the commit-msg gate on a draft message and print every finding (#881)."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from lib import gitfiles, repo_gates
from lib.local_config import OC_ROOT

USAGE = "Usage: olivercode commit-check FILE_OR_TEXT  (the draft message, or the path of a file that holds it)"


def installed_hook() -> Path | None:
    """The commit-msg hook this repo runs on a commit, so the check matches it, or None when it has none."""
    found = gitfiles.out(Path.cwd(), "rev-parse", "--git-path", "hooks/commit-msg").strip()
    path = Path(found) if found else None
    return path if path and path.is_file() else None


def command_commit_check(argv: list[str]) -> int:
    if not argv:
        print(USAGE)
        return 1
    draft = " ".join(argv)
    hook = installed_hook()
    if hook is None:
        hook = repo_gates.hook_templates(OC_ROOT) / "commit-msg"
        hook = hook if hook.is_file() else None
    if hook is None:
        print("Error: no commit-msg hook found. Run `olivercode sync-hooks` first.")
        return 1
    given = Path(draft).expanduser()
    with tempfile.TemporaryDirectory(prefix="olivercode-commit-check-") as tmp:
        try:
            is_file = len(argv) == 1 and given.is_file()
        except OSError:
            is_file = False
        if is_file:
            message = given
        else:
            message = Path(tmp) / "COMMIT_EDITMSG"
            message.write_text(draft.rstrip("\n") + "\n", encoding="utf-8")
        env = {**os.environ, "OLIVERCODE_COMMIT_CHECK": "1", "OLIVERCODE_FAILURE_LOG": os.devnull}  # a draft check is not a refusal
        done = subprocess.run(["bash", str(hook), str(message)], env=env)
    return done.returncode
