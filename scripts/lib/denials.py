"""Closes the owner-queue lines whose check passes (#781, #787).

`resolved` closes a line once the owner ran its job command, and `story_closed` closes a question once its story closed (#1797).
It uses the standard library and three lib modules, cmd_owner, intake and settle_stopped, for the owner queue, story check and key.
"""

from __future__ import annotations

import os
import subprocess

from lib import cmd_owner, intake, settle_stopped

def _run(*args: str) -> str:
    try:
        done = subprocess.run(list(args), capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def resolved(item: dict) -> bool:
    """True when the check on a queued line shows the owner ran its command."""
    check = item.get("resolve") or {}
    if check.get("kind") == "job":
        return bool(_run("launchctl", "print", f"gui/{os.getuid()}/{check.get('label', '')}"))
    return False


def story_closed(item: dict) -> str:
    """The reason a question line about a story closes: the story has closed on GitHub. '' when it is open or cannot be read (#1797)."""
    key = settle_stopped.QUESTION_KEY.fullmatch(str(item.get("key")))
    if key and intake.epic_state(key[1], int(key[2])) == "closed":
        return f"Story #{key[2]} closed, so the question no longer waits on the owner."
    return ""


def close_resolved() -> int:
    """Close every open line whose check passes: a denied step once its command ran, a question once its story closed (#1797).
    Returns how many closed."""
    done = 0
    for item in cmd_owner.items():
        if item["status"] != "open":
            continue
        if item.get("resolve") and resolved(item):
            cmd_owner.close(item["id"])
            done += 1
        elif why := story_closed(item):
            cmd_owner.close(item["id"], why)
            done += 1
    return done
