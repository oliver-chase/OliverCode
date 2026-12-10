"""Closes the owner-queue lines whose check passes.

`story_closed` closes a question once its story closed. It uses three lib modules,
cmd_owner, intake and settle_stopped, for the owner queue, story check and key.
"""

from __future__ import annotations

from lib import cmd_owner, intake, settle_stopped


def story_closed(item: dict) -> str:
    """The reason a question line about a story closes: the story has closed on GitHub. '' when it is open or cannot be read (#1797)."""
    key = settle_stopped.QUESTION_KEY.fullmatch(str(item.get("key")))
    if key and intake.epic_state(key[1], int(key[2])) == "closed":
        return f"Story #{key[2]} closed, so the question no longer waits on the owner."
    return ""


def close_resolved() -> int:
    """Close every open question whose story closed. Returns how many closed."""
    done = 0
    for item in cmd_owner.items():
        if item["status"] != "open":
            continue
        if why := story_closed(item):
            cmd_owner.close(item["id"], why)
            done += 1
    return done
