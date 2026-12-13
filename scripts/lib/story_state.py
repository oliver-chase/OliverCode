"""Where a story is and who acts next: the state names, the moves between them, and the one function that writes a move's places (docs/SYSTEM-MAP.md, "Story states")."""

from __future__ import annotations

from typing import NamedTuple

from lib import agent_loop

STATES = ("open", "claimed", "building", "checking", "landing", "close-waits", "closed", "stopped", "settled", "owner-waits")
REASONS = ("refused-landing", "reader-held", "idle", "policy-ask", "saved-work", "crashed", "usage-limit", "end-or-cap", "not-the-story",
           "close-refused", "environment", "no-validation")
NEXT = ("builder", "reader", "owner", "limit", "none")  # who acts after a stop

MOVES = frozenset({
    ("open", "claimed"), ("claimed", "building"), ("claimed", "open"), ("building", "open"),
    ("building", "checking"), ("checking", "building"), ("building", "landing"), ("checking", "landing"),
    ("landing", "close-waits"), ("close-waits", "closed"),
    ("building", "stopped"), ("checking", "stopped"), ("landing", "stopped"),
    ("stopped", "building"), ("stopped", "settled"), ("stopped", "open"), ("stopped", "owner-waits"),
    ("settled", "owner-waits"), ("owner-waits", "settled"), ("owner-waits", "open"),
} | {(state, "closed") for state in STATES if state != "closed"})


class Story(NamedTuple):
    io: object  # the drain's Io
    n: int
    state: str


class Stop(NamedTuple):
    reason: str  # one of REASONS
    next: str  # one of NEXT
    text: str = ""  # the words the story's comment and the stopped row carry


def stop_from(text: str, next: str) -> Stop:
    """A Stop for a callers' free text, until each caller names its reason.
    shortcut: only the two refusals are told apart and the rest read as end-or-cap, upgrade as each caller names its own reason."""
    reason = "refused-landing" if text.startswith("Landing refused") else "close-refused" if text.startswith("Close refused") else "end-or-cap"
    return Stop(reason, next, text)


def move(story: Story, to: str, who: str, reason: str = "", next: str = "none", text: str = "", note: str = "") -> None:
    """Move STORY to state TO as WHO, or refuse and log a move MOVES does not list. A move to stopped writes the stopped row, then the comment NOTE when given,
    then the card: Backlog while the reader or the owner acts next, else Ready."""
    io, n, was = story
    if (was, to) not in MOVES:
        agent_loop.log_stage(f"story-{n}", io.repo.name, "refused-move", reason=f"{who}: {was} to {to}")
        raise ValueError(f"story #{n} cannot move from {was} to {to}")
    if to != "stopped":
        raise NotImplementedError(f"the move to {to} is written by its caller until its stage moves it here")
    if reason not in REASONS or next not in NEXT:
        raise ValueError(f"a stop names a reason of {REASONS} and a next of {NEXT}, not {reason!r} and {next!r}")
    io.stopped(n, Stop(reason, next, text))
    if note:
        io.comment(n, note)
    io.set_card(n, {"status": "Backlog" if next in ("reader", "owner") else "Ready"})
