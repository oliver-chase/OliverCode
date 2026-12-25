"""Where a story is and who acts next: the state names, the moves between them, and the one function that writes a move's places.

What each state means, and where it is saved:
open: Backlog or Ready, no live claim, nothing in flight (the card's Status).
claimed: one session holds it, no builder started (claims.json, a Claim comment, the card In Progress, a `claimed` run-log row).
building: a builder runs in `story/N`'s worktree (the claim, the worktree, `running` and `claim_start` in memory).
checking: a fresh reader judges a report, or a refused commit is back with the builder (the claim; `held`, `fixed`, `refused`, `fix` in memory).
landing: committed and queued, validation and the push run (the claim; `waiting` and `committed` in `drain`, a `queued` row).
close-waits: landed, and GitHub's write limit holds the close (the claim; `waiting` in memory only).
closed: on the default branch and the issue closed (the issue, the card Done, a `landed` or `closed` row).
stopped: the run ended it without landing (a `stopped` row, the story comment, the card, `stops` and `again`, STOPPED_ENV for a restarted drain).
settled: a reader judged a stopped story (`seen` and `judgements` in the run record, a `Judged` comment, the card).
owner-waits: only the owner can decide (a line in `owner-queue.jsonl` under a `kind:slug#N` key).
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import NamedTuple

from lib import agent_loop, claims, gh_budget, owner_queue

import log_action  # noqa: E402  claims puts the backlog skill's scripts on the path

STATES = ("open", "claimed", "building", "checking", "landing", "close-waits", "closed", "stopped", "settled", "owner-waits")
REASONS = ("refused-landing", "reader-held", "idle", "policy-ask", "saved-work", "crashed", "usage-limit", "end-or-cap", "not-the-story",
           "close-refused", "environment", "no-validation")
NEXT = ("builder", "reader", "owner", "limit", "none")  # who acts after a stop

MOVES = frozenset({
    ("open", "claimed"), ("claimed", "building"), ("claimed", "open"), ("building", "open"),
    ("building", "checking"), ("checking", "building"), ("building", "landing"), ("checking", "landing"),
    ("landing", "close-waits"), ("close-waits", "closed"),
    ("building", "stopped"), ("checking", "stopped"), ("landing", "stopped"), ("close-waits", "stopped"), ("open", "stopped"),
    ("stopped", "building"), ("stopped", "settled"), ("stopped", "open"), ("stopped", "owner-waits"),
    ("open", "owner-waits"),  # the groom's question about a story no one holds
    ("settled", "owner-waits"), ("owner-waits", "settled"), ("owner-waits", "open"),
    ("open", "open"),  # the groom's card and Blocked by edit on a story no one holds
    ("owner-waits", "owner-waits"),  # a judged answer that asks the owner again
} | {(state, "closed") for state in STATES if state != "closed"})
HELD = ("claimed", "building", "checking", "landing", "close-waits")  # a story's claim lasts through these and ends on a move out of them


class Story(NamedTuple):
    io: object  # the drain's Io
    n: int
    state: str


class Stop(NamedTuple):
    reason: str  # one of REASONS
    next: str  # one of NEXT
    text: str = ""  # the words the story's comment and the stopped row carry


def hold(io, n: int) -> None:
    """The writes of a move to claimed: the local claim, the card's move to In Progress, then the claim comment unless REST is held or the drain is at its write share."""
    now = time.time()
    with io.claim_lock:
        claims.write(io.slug, n, now, io.agent)
        io.claimed_at[n] = io.claim_start[n] = now
    io.set_card(n, {"status": "In Progress"})
    if n in io.noted["Claim"] or gh_budget.refusal("rest") or gh_budget.reserve_write(lane="drain"):  # a retry in this run adds no second note
        return
    try:
        log_action.post_comment(io.slug, n, io.claim_body(now), io.api)
        io.noted["Claim"].add(n)
    except RuntimeError as exc:
        print(f"#{n}'s claim comment could not be posted: {exc}", flush=True)


def release(io, n: int, landed: bool = False) -> bool:
    """The writes of a move out of a held state: the local claim dropped, and the release comment. A story this run claimed gets that comment once, when it LANDED or the run has finished, not between retries.
    When the comment cannot be posted, the local claim stays marked owed, one line says why, and the next run that takes the repo posts it. True when it was posted or is not due."""
    with io.claim_lock:
        io.claimed_at.pop(n, None)
    due = n not in io.noted["Claim"] or ((landed or io.finished) and n not in io.noted["Claim released"])
    why = (gh_budget.refusal("rest") or gh_budget.reserve_write(lane="drain")) if due else ""
    if due and not why:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            log_action.post_comment(io.slug, n, f"Claim released\n- Session: {io.agent}\n- Reason: builder finished\n- Time: {stamp}", io.api)
            io.noted["Claim released"].add(n)
        except RuntimeError as exc:
            why = str(exc)
    with io.claim_lock:
        if why:
            claims.write(io.slug, n, time.time(), io.agent, owed=True)
        else:
            claims.clear(io.slug, n)
    if why:
        print(f"#{n} keeps its claim until a later run posts Claim released: {' '.join(why.split())}", flush=True)
    return not why


def close(io, n: int, held: tuple) -> tuple[bool, str]:
    """The write of a move to closed: close through complete_story.py with HELD, (worktree, why, stage). A close the installed checkout refuses for lacking the commit is made once more after an update."""
    worktree, why, stage = held
    closed, reason = io.close_by_script(worktree, n, why, stage=stage)
    if not closed and "installed checkout" in reason and io.update_checkout():
        closed, reason = io.close_by_script(worktree, n, why, stage=stage)
    return closed, reason


def close_lines(slug: str, n: int, kinds: tuple, reason: str, answer: str) -> int:
    """The write of a move out of owner-waits: close the open owner lines keyed `kind:slug#N` for a kind in KINDS with REASON and ANSWER. Returns how many closed."""
    keys = {f"{kind}:{slug}#{n}" for kind in kinds}
    done = 0
    for item in owner_queue.open_items():
        if item.get("key") in keys:
            owner_queue.close(item["id"], reason, answer)
            done += 1
    return done


def write_body(io, n: int, body: str) -> bool:
    return not io.write(["api", "-X", "PATCH", f"repos/{io.slug}/issues/{n}", "-f", f"body={body}"]).returncode


def settle_write(story: Story, note: str, line: dict | None, body: str, card: str) -> str:
    """The writes of a settle move, in order, so a refusal stops the rest: the comment NOTE, the owner's queue LINE, the body, then the card.
    Returns '' once all are written, else 'comment' or 'body' for the write GitHub refused."""
    io, n, _ = story
    if note and io.comment(n, note) is False:
        return "comment"
    if line:
        from lib import drain_io  # it imports this module
        drain_io.queue(io, **line)
    if body and not write_body(io, n, body):
        return "body"
    if card:
        io.set_card(n, {"status": card})
    return ""


def move(story: Story, to: str, who: str, reason: str = "", next: str = "none", text: str = "", note: str = "", owner: dict | None = None, held: tuple = (),
         card: str = "", body: str = "", line: dict | None = None) -> bool | str | None:
    """Move STORY to state TO as WHO, or refuse and log a move MOVES does not list. A move to claimed writes the claim. A move to landing writes the queued row.
    A move to close-waits files HELD, (worktree, why, stage), in io.waiting for the limit's end and keeps the claim. A move to closed with HELD writes the close and returns
    the gate's refusal, or "" once it closed. A move from a held state to open or closed ends the claim and returns whether the release comment was posted. A move to stopped is the one stop function. It counts the story in the run's stopped
    stories, writes the stopped row of REASON, NEXT and TEXT, comments NOTE or else TEXT, queues the owner with OWNER when the owner acts next, moves the card
    (always to Backlog, since only a reader, the owner or the run puts a story back on Ready) and ends the claim unless the builder acts next, which keeps it for that round. It returns False, the story's closed value.
    A move out of owner-waits with a REASON or a TEXT closes the story's open owner lines with them, and a move to closed there returns how many closed.
    A move to open, settled or owner-waits from a stopped, settled, owner-waits or open story is the settle pass's, written by `settle_write`: it comments NOTE, queues LINE, writes BODY and sets CARD, and returns the refusal or ''."""
    io, n, was = story
    if (was, to) not in MOVES:
        agent_loop.log_stage(f"story-{n}", io.repo.name, "refused-move", reason=f"{who}: {was} to {to}")
        raise ValueError(f"story #{n} cannot move from {was} to {to}")
    if was == "owner-waits" and to != "owner-waits" and (reason or text):  # the owner answered, or the cause cleared
        closed = close_lines(io.slug, n, ("settle", "settle-again", "groom") if to == "closed" else ("policy-stop",), reason, text)
        if to == "closed":
            return closed
    if to in ("open", "settled", "owner-waits") and was in ("open", "stopped", "settled", "owner-waits"):
        return settle_write(story, note, line, body, card)
    if to == "claimed":
        return hold(io, n)
    if to == "landing":
        agent_loop.log_stage(f"story-{n}", io.repo.name, "queued")
        return None
    if to == "close-waits":
        io.waiting[n] = held
        return None
    if to == "closed" and held:
        closed, refusal = close(io, n, held)
        if not closed:
            return refusal
    if to == "closed" and (held or was in HELD):
        close_lines(io.slug, n, ("policy-stop",), reason or "the story closed", text)
    if to == "closed" and held:
        if was in HELD:
            io.release(n, "closed")
        return ""
    if to in ("open", "closed") and was in HELD:
        return release(io, n, was == "landing")
    if to != "stopped":
        raise NotImplementedError(f"the move to {to} is written by its caller until its stage moves it here")
    if reason not in REASONS or next not in NEXT:
        raise ValueError(f"a stop names a reason of {REASONS} and a next of {NEXT}, not {reason!r} and {next!r}")
    io.stop_rows[n] = Stop(reason, next, text)  # a story that stops twice counts once
    try:
        io.stopped(n, Stop(reason, next, text))
        io.comment(n, note or text)
        if next == "owner" and owner:
            io.queue_owner(n, owner)
    finally:
        io.set_card(n, {"status": "Backlog"})
        if next != "builder" and n in io.claimed_at:
            io.release(n)
    return False
