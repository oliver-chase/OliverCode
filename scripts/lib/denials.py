"""Closes the owner-queue lines whose check passes.

`story_closed` closes a question once its story closed. It uses three lib modules,
cmd_owner, intake and settle_stopped, for the owner queue, story check and key.
"""

from __future__ import annotations

from lib import cmd_owner, intake, settle_stopped


def story_closed(item: dict) -> bool:
    """True when a question about a story should close because the story has closed on GitHub,
    excluding after-landing step questions which the owner runs after the story closes."""
    if "After-landing step pending" in str(item.get("step", "")):
        return False
    key = settle_stopped.QUESTION_KEY.fullmatch(str(item.get("key")))
    if key and intake.epic_state(key[1], int(key[2])) == "closed":
        return True
    return False


def close_resolved() -> int:
    """Close every open question whose story closed. Returns how many closed."""
    done = 0
    for item in cmd_owner.items():
        if item["status"] != "open":
            continue
        if story_closed(item):
            cmd_owner.close(item["id"], answer="Closed: the story it waits on is closed")
            done += 1
    return done
