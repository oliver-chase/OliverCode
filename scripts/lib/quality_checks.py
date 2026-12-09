"""Pattern checks the quality gate runs over the source."""

from __future__ import annotations

import re
from pathlib import Path

# a git read of main; the branch comes from agent_loop.default_branch, never a literal
GIT_READ_OF_MAIN = re.compile(
    r"(gitfiles\.run|subprocess\.run|_git)\(.*(origin/main|\"main\"|'main')")


# shortcut: one-line gitfiles.run, subprocess.run and _git calls only, so a split call passes,
# upgrade when one does
CHECKS_ON_THE_INSTALL = (
    "scripts/lib/maintain.py", "scripts/lib/main_checkout.py", "scripts/lib/health_standards.py")


def hardcoded_main(dir_: str, files: list[str]) -> list[str]:
    """Each line of the install's checks that reads git for main, not from default_branch."""
    found = []
    for rel in files:
        if rel not in CHECKS_ON_THE_INSTALL:
            continue
        text = (Path(dir_) / rel).read_text(encoding="utf-8", errors="replace")
        for n, line in enumerate(text.splitlines(), 1):
            if GIT_READ_OF_MAIN.search(line) and "default_branch" not in line:
                found.append(f"{rel}:{n}")
    return found
