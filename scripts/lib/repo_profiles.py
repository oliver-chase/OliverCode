"""Whether a repo runs its own git hooks, and the hook names git runs on a commit or a push.

The stopped-hook check in health uses own_hooks_path. Validation and the default branch are read by agent_loop.
"""

from __future__ import annotations

import subprocess
from pathlib import Path


# The client-side hooks a repo's own hooks folder runs on a commit or a push.
GIT_HOOKS = ("pre-commit", "commit-msg", "prepare-commit-msg", "pre-push", "pre-merge-commit", "post-commit")


def own_hooks_path(root: Path) -> str:
    """The repo's own hooks folder, such as .husky, when core.hooksPath names a relative folder inside the repo other than .githooks that holds
    a git hook file, else "".

    Such a repo already runs its own hooks, so sync-hooks leaves the setting alone. A folder with no hook file, such as scripts or an
    empty .husky, runs no hook at all, so health still reports the stopped gates."""
    try:
        out = subprocess.run(["git", "-C", str(root), "config", "--get", "core.hooksPath"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    configured = out.stdout.strip()
    if not configured or Path(configured).expanduser().is_absolute():
        return ""
    folder = (root / configured).resolve()
    inside = root.resolve() in folder.parents and ".git" not in folder.relative_to(root.resolve()).parts
    has_hook = folder.is_dir() and any((folder / name).is_file() for name in GIT_HOOKS)
    return configured if inside and folder != (root / ".githooks").resolve() and has_hook else ""

