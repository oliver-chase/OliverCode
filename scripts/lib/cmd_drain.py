"""Launcher command `drain`: `olivercode drain REPO` works a repo's open stories until none remain."""

from __future__ import annotations

import functools
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from lib import agent_loop, backlog_setup, claims, cli, cmd_status, drain_io, figures, owner_queue, saved_state, slowdowns, standard
from lib import gh_budget, intake, limits, local_config, run_lock, run_scope, spend_record, storage
from lib.drain_io import NO_AREA, REFUSED, START_GAP, Io, resolve_repo, skip_reason
from lib.drain_story import (AGAIN, WAYS_OUT, CloseRefused, at_cap, blamed, limited, close_held, finish,
                             limit_stop, past_end, put_back, restart_hold, stops_out, work_story)
from lib.drain_story import land_batch
from lib.open_issues import owner_gated, priority, rank
from lib.local_config import BACKLOG_CONFIG, LOCAL_BACKLOG_CONFIG, OC_ROOT, backlog_config
from lib.story_state import Stop, Story, move

_FIX = "validate-failed|unplanned-file|dirty-worktree"
REDO = re.compile(rf"RESULT ({_FIX})\b|{REFUSED} ({_FIX}|rebase-conflict|weakened-test)\b|{re.escape(standard.DIRTY)}")

MOST = 1_000_000  # the largest number an option takes, so no end time overflows a date and no cap is endless
WAIT_FIRST, WAIT_MAX = 60, 3600  # the first of a repeated wait in seconds, and the longest: a GitHub hold that ends within WAIT_MAX is waited out instead of ending the run
RECHECK = 240  # seconds between picks while stories build or land, so a newly Ready story is claimed within five minutes
OPEN_SHOWN = 10  # the open stories the drain lists, highest priority first
BATCH_HOLD = 180  # seconds a committed story waits for the builders still running, so their stories validate together
HEARTBEAT = 600  # seconds without a notification before a live run says where it stands
END_ENV = "OLIVERCODE_DRAIN_END_FILE"  # names the file that holds a drain's end time, such as 2026-11-29T18:00, in the owner's zone unless it names one
OWNER_STOPPED = "The owner stopped the run."  # in the run-end row's reason too
END_REACHED = "The end time was reached."  # in the run-end row's reason, which `watch --until-exit` reads
STOPPED_ENV = "OLIVERCODE_DRAIN_STOPPED"  # hands a restarted drain its stopped stories, as JSON of number to [text mark, reason, next, text]
SPEND_ENV = "OLIVERCODE_DRAIN_SPEND"  # hands a restarted drain when the first one started and the spend recorded since, as JSON


def clear_leftovers(io, say=print) -> None:
    """Remove what runs leave, say what was removed, and in one line why a removal failed. A failure changes nothing else about the run."""
    try:
        problems = io.clear_leftovers()
    except Exception as exc:  # noqa: BLE001 -- a cleanup never changes a run's result
        say(f"Cleanup failed: {' '.join(f'{type(exc).__name__}: {exc}'.split())}")
        return
    say(f"Cleanup removed {'; '.join(p.removed for p in problems if p.removed) or 'nothing'}.")
    if failed := [p.text for p in problems if not p.fixed]:
        say(f"Cleanup failed: {' '.join('; '.join(failed).split())}")


def ensure_room(io, state: dict, say=print) -> str:
    """The free space, such as '4.2 GB', while it is under DISK_FLOOR, else "". The first time a run finds it so, the removals run once and the space
    is read again. A read that fails counts as room."""
    free = io.free_space()
    if free is not None and free < storage.DISK_FLOOR and not state.get("disk_cleared"):
        state["disk_cleared"] = True
        clear_leftovers(io, say)
        free = io.free_space()
    return storage.readable(free) if free is not None and free < storage.DISK_FLOOR else ""


def new_state() -> dict:
    return {"closed": [], "stops": {}, "carried": {}, "sessions": 0, "tokens": 0, "skipped": {}, "why": {}}


def waiting_line(state: dict) -> str:
    """Which landed stories still wait on GitHub's write limit and until when, or "". It names no story and calls none failed."""
    held = len(state.get("waiting", {}))
    until = gh_budget.blocked_until("rest")
    if not held:
        return ""
    when = f" until about {time.strftime('%-I:%M %p', time.localtime(until))}" if until else ""
    return f" {held} of them {'waits' if held == 1 else 'wait'} on GitHub's write limit{when} and {'closes' if held == 1 else 'close'} in order after it."


def skipped_summary(skipped: dict, repo: str) -> str:
    """The run-end sentences naming how many stories the run did not start for each kind of reason and where each reason is read, or '' when it started every one it met. `skipped` maps a story number to its kind."""
    labels = {"blocker": "blocked by an open story", "owner": "owner-gated", "claimed": "already claimed", "capped": "out of spend", "other": "not ready to build"}
    counts = [f"{n} {labels[k]}" for k in labels if (n := sum(1 for v in skipped.values() if v == k))]
    return f" Not started: {', '.join(counts)}. `olivercode watch {repo} --until-exit` says why." if counts else ""


def run_end_reason(io, state: dict, code: int) -> str:
    """Why the run ended, for the run-end log row, with any GitHub hold, end time or cap folded in. "" when the run closed every story it met."""
    why = (f"The run stopped for the usage limit: {agent_loop.USAGE_LIMIT_REASON}." if limited(state)
           else f"The run stopped: {state['held']}." if state.get("held")
           else "The run stopped: validation calls a command that is gone." if state.get("gone")
           else OWNER_STOPPED if state.get("owner_stopped")
           else "The run was interrupted." if code == 130
           else "The run crashed." if sys.exc_info()[0]
           else f"The run stopped: {getattr(io, 'unread', '') or 'the open stories were not read'}." if code
           else f"The run stopped: {stops_out(state)}" if stops_out(state) else f"The run stopped: the disk is nearly full, with {state['disk']} free." if state.get("disk")
           else f"Routine stories wait because staging fails validation: {state['red']}." if state.get("red")
           else f"Stories wait because the base branch fails validation: {next(iter(state['base'].values()))}." if state.get("base")
           else "")
    why = " ".join(filter(None, (why, getattr(io, "hold_told", ""), END_REACHED if past_end(io, state) else "")))  # the end time stands beside any other reason, so the next step never says to start the drain again
    return f"{at_cap(state)} {why}".strip()  # the cap goes first, since the run log cuts a long reason


def close_waiting_in_qa(io, issues: list, say=print, closed: list | None = None) -> None:
    """On an engine repo, close each open `issues` card that waits in QA or Ready and whose commit is on the engine branch, through the close a fresh landing gets, and add it to `closed`.
    A QA story with no commit there, or not on the board, stays open and is named; nothing closes while the installed checkout is blocked, since the close would be refused."""
    if not io.staged():
        return
    for issue in issues:
        n = issue["number"]
        if issue.get("status") not in ("QA", "Ready") or issue.get("state_reason") == "reopened" or owner_gated(issue):  # a reopen or an owner gate is the owner's hold
            continue
        if not issue.get("on_board", True):
            say(f"Left open #{n}: it is not on the project board.")
            continue
        if not io.landed(n):
            if issue["status"] == "QA":
                say(f"Left open #{n}: its card is in QA and no commit for it is on the engine branch.")
            continue
        if blocker := io.checkout_blocker():  # asks the owner once; the next board read tries again
            say(f"Put off closing #{n}: {blocker}.")
            return
        try:
            finish(io, io.repo, n, "already on the engine branch", stage="closed", was="open")
        except CloseRefused as exc:  # finish has commented and logged the refusal
            say(f"Left open #{n}: {exc}")
        else:
            if closed is not None:
                closed.append(n)


def stop_builders(io, running: dict, reasons: dict) -> None:
    """Stop each story this run was building, which puts its card on Backlog, and release its claim, so a stopped run strands no claim. Each effect is tried on its own."""
    for issue in running.values():
        n = issue["number"]
        why = reasons.get(n, "drain was stopped before the builder landed")
        attempt(lambda: io.keep_open(n, "end-or-cap", "builder", why, note=f"Builder stopped without landing: {why}"), lambda: io.release(n, "open"))


def _stop_signal(mute: bool = False):
    """A handler that ends a run the way Ctrl-C does, so the run releases its claims and lock on the way out.
    `mute` is for SIGHUP: a closing terminal can hang up twice, and the second must not cut the cleanup short by writing to it."""
    terminal = [name for name in ("stdout", "stderr") if getattr(sys, name).isatty()] if mute else ()  # read now: a closed terminal may no longer say it is one

    def stop(signum, frame):
        if mute:
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
            for name in terminal:  # a write to a closed terminal raises, which would skip the cleanup
                setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
        raise KeyboardInterrupt

    return stop


def log_queue(io, state: dict, stories: list[dict]) -> None:
    """Log a queue row when the stories this run can still start have changed, in the order it takes them, with the full number waiting beyond the OPEN_SHOWN listed. `status` and `watch` name the next Ready story
    from the latest row, so they never read the board themselves."""
    io.ready = [i["number"] for i in stories]  # the ones a drought names
    # each story as the next Ready line shows it: its priority, number and title cut to 90 characters
    ready = [[i["number"], f"{priority(i) + ' ' if priority(i) else ''}#{i.get('number')} {textwrap.shorten(str(i.get('title') or ''), 90, placeholder='...')}"]
             for i in stories[:OPEN_SHOWN]]
    if (ready, len(stories)) != (state.get("ready"), state.get("left")):
        state["ready"], state["left"] = ready, len(stories)
        agent_loop.log_stage(f"run-{io.repo.name}", io.repo.name, "queue", slug=io.slug, ready=ready, waiting=len(stories))


def releasing(run):
    """A drain that ends holds no claim on a story it did not settle, so the next drain
    does not skip it. A landed story the write limit holds keeps its claim for its close."""
    @functools.wraps(run)
    def ended(io, state, *args, **kwargs):
        io.finished = False
        try:
            return run(io, state, *args, **kwargs)
        finally:
            io.finished = True
            for n in sorted({*io.claimed_at, *io.noted["Claim"] - io.noted["Claim released"]} - set(state.get("waiting", ()))):  # a story released between retries gets its note now
                attempt(lambda: io.release(n))
    return ended


def wait_seconds(n: int, now: float, end: float = 0) -> float:
    """Seconds of the wait that follows n earlier ones: a minute, doubling to an hour and staying there, and never past `end` (0 for none)."""
    seconds = min(WAIT_MAX, WAIT_FIRST * 2 ** min(n, 6))
    return max(0.0, min(seconds, end - now)) if end else seconds


@releasing
def drain(io, state: dict, sleep=time.sleep, say=print) -> int:
    """Run the loop until no story is left to start; returns 0 when it ended and 1 when it stops early (blocked checkout, GitHub's hold after its reset, or unreadable open stories).
    A stop releases the claims of the stories it was building; none starts after the checkout leaves its head (`state['moved']`), a gone command, the end time, the spend cap or a nearly full disk (`state['disk']`)."""
    if blocker := io.checkout_blocker():  # nothing builds until the checkout can take a landing
        agent_loop.log_stage(f"run-{io.repo.name}", io.repo.name, "stopped", reason=blocker)
        say(f"Drain stopped: {blocker}.")
        return 1
    if fault := io.fence_failure():  # a builder that cannot commit would spend its cap on rounds that change nothing
        agent_loop.log_stage(f"run-{io.repo.name}", io.repo.name, "stopped", reason=fault)
        say(f"Drain stopped: {fault}")
        drain_io.notify(cmd_status.banner(time.time(), time.time(), (0, 0, 0), [], f"No builder starts: {fault}"))
        return 1
    running: dict = {}
    pool = ThreadPoolExecutor(max_workers=max(1, io.limit()))
    lander = ThreadPoolExecutor(max_workers=1)  # one batch validates and lands at a time, so validation load stays bounded
    waiting: deque = deque()  # committed stories the queue has not taken yet
    committed: dict = {}  # number -> issue of each story committed and not yet settled by the landing queue
    landing: dict = {}  # the one batch in flight: its future -> its stories
    waits, filled, mismatched = 0, set(), set()
    reported = state.setdefault("reported", set())  # in the run's state, so a later pass of this run stays silent about a skip it already named
    skipped = state["skipped"]  # story number -> the kind of reason the run did not start it
    reasons = state["why"]  # story number -> that reason in words, which the run-end row keeps
    stopped = False
    io.halts = {}
    seen_building: set[int] = set()
    io.stop_rows = state["stops"]  # a stop through move records its story in the run's state
    io.waiting = state.setdefault("waiting", {})  # a move to close-waits files the landed story here
    hold_waited = False
    hold_end = 0.0  # when the oldest waiting story's batch hold ends
    checked, base_red, told = (None, 0), "", ""  # closed and base-held counts at the last base check, its failing line, the red lines last said
    low = ""  # the free space at the last pick, when a nearly full disk held it back
    state.setdefault("head", io.code_head())  # the code this run started on
    due = time.monotonic() + RECHECK  # when the next pick during a build or landing reads the board again
    open_now = 0  # the open stories at the last read
    names, began = drain_io.titles, time.time()  # story number -> its title, from every read; when this run started
    drain_io.last_notice = time.monotonic()  # this run's quiet starts now

    def halted() -> bool:
        """True once no new story may start. The first call that finds a gone command tells the owner."""
        head = io.code_head()
        if head and state["head"] and head != state["head"]:
            state["moved"] = head
        if state.get("gone") and not state.get("gone_told"):  # kept in the state, so a second pass for a queued story says nothing again
            state["gone_told"] = True
            say(f"No new story starts: validation calls a command that is gone: {next(iter(state['gone'].values()))}")
            drain_io.announce("Validation calls a command that no longer exists, so no new story starts.")
        if getattr(io, "checkout_held", False):  # a close was refused for the checkout: nothing starts until it is clean, and a clean one is updated
            if io.checkout_blocker():
                return True
            io.checkout_held = False
        ended = past_end(io, state, say)
        if ended and not state.get("end_told"):
            state["end_told"] = True
            say(f"No new story starts. {END_REACHED}")
        stopped = run_lock.stopping(io.slug, os.getpid())  # `stop` marked this drain's lock
        if stopped and not state.get("stop_told"):
            state["stop_told"] = True
            say("No new story starts. The drain was stopped.")
        return bool(at_cap(state, say) or stops_out(state, say) or ended or stopped or state.get("moved") or state.get("gone"))

    def skip_once(n: int, key, why: str, kind: str = "") -> None:
        """Record why the run did not start story `n`, under `kind` for its run-end row, and say the reason once per drain, keyed so a changed cause, such as new blockers, says it again."""
        if kind:
            skipped[n], reasons[n] = kind, why
        if key not in reported:
            reported.add(key)
            say(f"Skipped #{n}: {why}.")

    def enqueue(issue: dict, worktree: Path) -> None:
        nonlocal hold_end
        committed[issue["number"]] = issue
        if not waiting:
            hold_end = time.monotonic() + BATCH_HOLD
        waiting.append((issue, worktree))
        move(Story(io, issue["number"], "building"), "landing", "the drain")

    def retry(issue: dict, brief: str) -> bool:
        """Start a stopped story's builder once more in this run, still claimed, with `brief` as its note. False when it had its one retry or no story may start."""
        n = issue["number"]
        if n in state.setdefault("refused", []) or halted():
            return False
        state["refused"].append(n)
        state["stops"].pop(n, None)  # its stop counted, and its retry may land
        state.setdefault("fix", {})[n] = brief
        io.saved.discard(n)
        seen_building.discard(n)
        io.set_card(n, {"status": "In Progress"})  # its stop moved the card to Backlog, and the retry claims again
        io.halts[n] = threading.Event()
        running[pool.submit(work_story, io, issue, state, enqueue)] = issue
        return True

    def settle(fut) -> None:
        batch = landing.pop(fut)
        try:
            rows = fut.result()
        except Exception as exc:  # a crashed queue blocks the stories it held and the run goes on
            say(f"The landing queue crashed: {exc!r}")
            rows = [(issue, "crashed", repr(exc)) for issue, _ in batch]
        for issue, status, note in rows:
            n = issue["number"]
            committed.pop(n, None)
            if status == "failed":  # the first landing that fails on the builder's work goes back to it with the reason
                weak = f"{REFUSED} weakened-test" in note
                stop = note.partition("\n\n")[2] if weak else note  # a weakened-test refusal's gate text follows its first line
                if REDO.search(note) and retry(issue, f"{WAYS_OUT if weak else AGAIN}\n\n{stop}"):
                    continue
            if status == "closed":
                state["closed"].append(n)
                told_landed(n)
            elif status == "waits":
                move(Story(io, n, "landing"), "close-waits", "the drain", held=note)
            elif status == "blameless":
                attempt(lambda: put_back(io, state, n, note))
            if status in ("failed", "crashed"):  # no builder restarts for a landing, so the story stops with the reason
                why = note if status == "failed" else f"the landing queue crashed with {note}."
                attempt(lambda: io.keep_open(n, "refused-landing" if status == "failed" else "crashed", "reader" if n in io.saved else "builder", f"Drain blocked: {why}"))  # saved work waits for a split, and a refused landing for a fix, not a rebuild
            if status not in ("waits", "closed") and (status not in ("failed", "crashed") or n in io.claimed_at):  # a landed story that waits on the limit keeps its claim until its close, a close ended it, and a stop the reader or owner acts on released it already
                attempt(lambda: io.release(n))

    def holding() -> bool:
        """True while a builder that has not committed still runs and the oldest waiting story is under BATCH_HOLD old."""
        return bool(waiting) and time.monotonic() < hold_end and any(i["number"] not in committed for i in running.values())

    def start_batch() -> None:
        """Hand every committed story that waits to the queue, when no batch is in flight and no hold is open."""
        if waiting and not landing and not holding():
            batch = [waiting.popleft() for _ in range(len(waiting))]
            landing[lander.submit(land_batch, io, batch, say)] = batch

    def step() -> None:
        """Wait for a builder or the batch to finish, at most until the next recheck is due or START_GAP has passed since the last start, and take in what finished."""
        nonlocal due
        now, gap_over = time.monotonic(), io.last_start + START_GAP
        end = min(due, gap_over) if gap_over > now else due
        if holding():
            end = min(end, hold_end)
        done, _ = wait([*running, *landing], timeout=max(0.0, end - now), return_when=FIRST_COMPLETED)
        io.reread = time.monotonic() >= due  # a deadline, so builders that finish often never put the live read off
        if io.reread:
            due = time.monotonic() + RECHECK
        reap([f for f in done if f in running])
        for fut in [f for f in done if f in landing]:
            settle(fut)
        io.beat([i["number"] for i in running.values()])
        pulse()

    def announce(lead: str = "") -> None:
        """Tell the owner where the run stands, in the one text banner builds. LEAD says what the run waits for or that it ended, and with none the owner's open
        steps come first, then whether the longest story is stuck or running long."""
        now, log = time.time(), cmd_status.run_log()
        building = []
        for issue in [*running.values(), *committed.values()]:
            n = issue["number"]
            claimed = io.claim_start.get(n, began)
            seen = [figures.epoch(r.get("at")) for r in cmd_status.own_rows(log, io.slug, str(n)) if r.get("story") == f"story-{n}"]
            building.append((issue["title"], claimed, max([claimed, *seen])))
        needs = [i["step"] for i in owner_queue.open_items()]
        lead = lead or (f"Needs you: {needs[0]}" + (f" and {len(needs) - 1} more." if len(needs) > 1 else "") if needs else "")
        left = open_now - len(running) - len(committed)
        drain_io.notify(cmd_status.banner(now, began, (len(state["closed"]), len(blamed(state)), max(0, left)), building, lead))

    drain_io.announcer = announce

    def told_landed(n: int) -> None:
        announce(f"Landed: {figures.short_title(names.get(n, 'a story'))}.")

    def pulse(waiting_on: str = "") -> None:
        """After HEARTBEAT quiet seconds, tell the owner where a live run stands."""
        if time.monotonic() - drain_io.last_notice >= HEARTBEAT:
            announce(waiting_on)

    def reap(finished) -> None:
        for fut in finished:
            issue = running.pop(fut)
            io.halts.pop(issue["number"], None)
            try:
                closed, used = fut.result()
            except Exception as exc:  # one crashed worker blocks its own story and the run goes on
                closed, used = False, 0
                n = issue["number"]
                say(f"Story #{n} crashed: {exc!r}")
                attempt(lambda: io.keep_open(n, "crashed", "builder", f"Drain blocked: the worker crashed with {exc!r}."))  # work_story's finally has released the claim already
            state["tokens"] += used
            if closed is None:  # committed: its slot is free and the landing queue has the story
                continue
            if brief := state.get("again", {}).pop(issue["number"], ""):  # work_story kept the claim for this retry
                if retry(issue, brief):
                    continue
                attempt(lambda: io.release(issue["number"]))
            if closed:
                state["closed"].append(issue["number"])
                told_landed(issue["number"])
        io.beat([i["number"] for i in running.values()])

    try:
        while True:
            start_batch()  # before any hold or read failure ends the loop, so a committed story is never left waiting
            if halted():  # the stories in flight finish, then the run ends
                hand = getattr(io, "hand_off", None)
                if state.get("moved") and running and hand and not state.get("handed"):
                    held = {i["number"] for i in running.values()} | set(committed) | set(state.get("waiting", ()))
                    state["handed"] = hand(state, held)  # the drain on the new code takes the free slots
                if running or landing:
                    step()
                    continue
                break
            until = gh_budget.blocked_until()
            if until and until - time.time() <= WAIT_MAX:  # a hold that ends within the hour is waited out, once
                if running or landing:  # builders and the batch in flight finish first, and their board writes are already queued by the hold
                    step()
                    continue
                reset = time.strftime("%H:%M", time.localtime(until))
                if hold_waited:
                    state["held"] = f"GitHub's rate-limit hold was still on after the reset it named, about {reset}"
                    agent_loop.log_stage(f"run-{io.repo.name}", io.repo.name, "stopped", reason=state["held"])
                    say(f"Drain stopped: {state['held']}.")
                    drain_io.announce("Stopped at GitHub's limit, which is still on. Start it again later.")
                    return 1
                hold_waited = True
                announce(f"Waiting until about {time.strftime('%-I:%M', time.localtime(until))}: GitHub's limit.")
                agent_loop.log_stage(f"run-{io.repo.name}", io.repo.name, "waiting", reason=f"GitHub's rate-limit hold lasts until about {reset}")
                say(f"Waiting for GitHub's rate-limit reset at about {reset}.{waiting_line(state)}")
                for _ in range(-(-int(max(0.0, until - time.time()) + 1) // HEARTBEAT)):  # woken each HEARTBEAT to say what it waits on
                    sleep(min(HEARTBEAT, max(0.0, until - time.time()) + 1))
                    pulse(f"Waiting until about {reset}: GitHub's limit.")
                gh_budget.replay()  # the writes queued during the hold go first
                continue
            hold_waited = False
            close_held(io, state, say)
            fresh = getattr(io, "reread", False)
            issues = io.list_open()
            if fresh and issues is not None:  # a live read only: the shared copy can be ten minutes old and still show a card this run just moved
                on_board = {i["number"]: i.get("status") for i in issues}
                seen_building.update(n for n, s in on_board.items() if s == "In Progress")
                for n in [i["number"] for i in running.values() if on_board.get(i["number"], "closed") != "In Progress" and (i["number"] in seen_building or i["number"] not in on_board)]:  # a card never read In Progress may still wait on the claim's queued write
                    io.halts[n].set()  # its builder's call ends and no round follows, and work_story saves the work
            if issues is None:
                if running or landing:  # builders and the batch in flight settle first, so no committed story is left claimed
                    step()
                    continue
                if unread := getattr(io, "unread", ""):
                    agent_loop.log_stage(f"run-{io.repo.name}", io.repo.name, "stopped", reason=unread)
                    say(f"Drain stopped: {unread}.")
                    return 1
                say("Drain stopped: the open stories were not read.")
                return 1
            close_waiting_in_qa(io, issues, say, state["closed"])  # every read, so a close the checkout refused is retried
            names.update({i["number"]: i["title"] for i in issues})
            issues = [i for i in issues if i["number"] not in state["closed"]]
            titles = {i["number"]: i["title"] for i in issues}
            open_now = len(issues)
            for n in io.newly_gated([i for i in issues if not intake.is_epic(i)]):  # every open story, so a label added to a story this run holds is told too
                drain_io.announce(f"Needs you: {titles[n]}")  # the title is the thing to do
            from lib import settle_stopped  # it imports this module
            for issue in issues:  # a story edited since an earlier drain of this run stopped it is built again
                if (n := issue["number"]) in state.get("carried", {}) and state["carried"][n] != settle_stopped.text_mark(issue):
                    del state["carried"][n]
                    state["stops"].pop(n, None)
            skip = set(state["closed"]) | set(state["stops"]) | set(state.get("base", ())) | set(state.get("waiting", ())) | {i["number"] for i in running.values()} | set(committed)
            skip |= set(run_lock.finisher(io.slug).get("stories", ()))  # an earlier drain still holds these
            todo, still_open = [], {i["number"] for i in issues}
            for issue in sorted((i for i in issues if i["number"] not in skip and not intake.is_epic(i)), key=rank):
                kind, why = skip_reason(issue, io.repo)
                if why == NO_AREA and issue["number"] not in filled:  # a Ready story gets its Files area once per drain, just before it builds
                    filled.add(issue["number"])
                    if io.add_files_area(issue):
                        kind, why = skip_reason(issue, io.repo)
                    else:
                        why += " and none could be found"
                if why:  # each skipped story is named once per drain, with the reason
                    skip_once(issue["number"], (issue["number"], why), why, "owner" if owner_gated(issue) else kind)
                    continue
                if intake.SIZE_LINE.search(issue.get("body") or "") and (text_size := intake.size_of(issue)) != str(issue["size"]).strip().upper() and issue["number"] not in mismatched:
                    mismatched.add(issue["number"])
                    say(f"#{issue['number']}: its card says Size {issue['size']} but its text says {text_size}; the card is set to {text_size}.")
                    io.set_card(issue["number"], {"size": text_size})
                if held := io.blockers(issue, still_open):  # a story waits until every blocker is closed, and the skip names the blocker
                    skip_once(issue["number"], (issue["number"], tuple(held)), f"it is blocked by open {', '.join(f'#{b}' for b in held)}", "blocker")
                    continue
                if skipped.get(issue["number"]) != "claimed":  # a claim is read again below, and only its end clears that reason
                    skipped.pop(issue["number"], None)
                    reasons.pop(issue["number"], None)
                todo.append(issue)
            state.pop("red", None)  # set again below while a red staging holds a routine story, so the run-end row can say so
            state.pop("disk", None)  # and this one while a nearly full disk holds the picks
            held_since = len(state.get("base", ())) > checked[1]  # a held story leaves `todo`, and its base still needs the check and a fix story
            if (todo or held_since) and (free := ensure_room(io, state, say)):
                state["disk"] = free
                if not low:
                    say(f"No builder starts: the disk that holds the worktrees has {free} free, under {storage.readable(storage.DISK_FLOOR)}.")
            low = state.get("disk", "")
            if (todo or held_since) and not low:  # a base check writes a worktree, so a nearly full disk gets none
                counts = len(state["closed"]), len(state.get("base", ()))
                if checked != counts:  # the base is checked once per run and again after each landing or story it held, then afresh
                    base_red = io.base_failure(fresh=counts[1] > checked[1])
                    checked = counts
                    try:
                        filed = base_red and io.fix_story(base_red, [i for i in issues if not intake.is_epic(i)])
                    except Exception as exc:  # noqa: BLE001 -- a filing that breaks never ends the drain
                        say(f"No fix story was filed for the failing base: {type(exc).__name__}: {exc}.")
                        filed = None
                    if filed:
                        io.reread = True  # the new card is read live, so this pick can take the story
                        continue
                red = "; ".join(filter(None, (base_red, io.ci_failure())))  # CI ends on its own time, so each batch of picks reads it
                if red and red != told:
                    say(f"Staging fails validation: {red}. Only P0 stories build until it passes.")
                    if not told:
                        drain_io.announce(f"Staging fails validation ({red}). Routine stories wait until staging passes.")
                told = red
                if red:
                    if any(intake.priority_of(i) != "P0" for i in todo):
                        state["red"] = red
                    todo = [i for i in todo if intake.priority_of(i) == "P0"]
            busy = [intake.files_area(i.get("body") or "") for i in [*running.values(), *committed.values()]]  # a story building, validating or landing holds its files; one overlap rule, shared with the planner
            stopped_for_restart = restart_hold(io, state, say)  # none starts while a restart of the computer is required
            started, taken, free = False, set(), None  # `free`: the capacity the pick got, which the end-of-pass check reuses, as a second ask counts this run as waiting; `taken`: the stories another session claims, which this run cannot start
            for issue in todo:
                if low or stopped_for_restart or limited(state) or (state.get("waiting") and gh_budget.blocked_until("rest")) or halted() or len(running) >= (free := io.capacity(len(running))):  # no builder starts on a nearly full disk, once one has hit the usage limit, while a landed story waits on the write limit or once the run is halted
                    break
                areas = intake.files_area(issue.get("body") or "")
                if any(intake.overlaps(areas, b) for b in busy):
                    continue
                if claim := io.claimed(issue):
                    taken.add(issue["number"])
                    skip_once(issue["number"], (issue["number"], "claimed"), f"it is {claim}", "claimed")  # once per drain, though a renewed claim changes its time
                    continue
                if agent_loop.capped(issue["number"], io.slug):  # a claim would only stop again
                    skip_once(issue["number"], (issue["number"], "capped"), "it spent its cap", "capped")
                    continue
                skipped.pop(issue["number"], None)  # a story that starts was not skipped at the run's end
                reasons.pop(issue["number"], None)
                io.claim(issue["number"], issue.get("size") or "")
                seen_building.discard(issue["number"])  # a new claim forgets an earlier In Progress reading
                state.setdefault("texts", {})[issue["number"]] = settle_stopped.text_mark(issue)  # the text its builder was given
                io.halts[issue["number"]] = threading.Event()
                running[pool.submit(work_story, io, issue, state, enqueue)] = issue
                io.last_start = time.monotonic()
                busy.append(areas)
                started = True
            if started:
                waits = 0
            log_queue(io, state, [i for i in todo if i["number"] not in taken | {r["number"] for r in running.values()}])
            start_batch()
            io.beat([i["number"] for i in running.values()])
            if not running and not landing:
                if todo and not started and (io.capacity(0) if free is None else free) == 0 and not low and not stopped_for_restart and not limited(state):
                    if not waits:  # said again after a story started
                        why = "for a builder held by another repo's run, checking for a free one each minute" + (" (the base-fix story starts first)" if base_red else "")
                        agent_loop.log_stage(f"run-{io.repo.name}", io.repo.name, "waiting", reason=why)
                        say(f"Waiting {why}.")
                    past_end(io, state, say)  # reads the end time into `state`
                    left = wait_seconds(waits, io.now(), state.get("end", 0))
                    while left > 0:  # local files only: a freed builder ends the wait within a minute, with no board read
                        nap = min(WAIT_FIRST, left)
                        sleep(nap)
                        left -= nap
                        if io.capacity(0) > 0:
                            break
                    waits += 1
                    pulse("waiting for a builder held by another repo's run")
                    continue
                break
            step()
    except BaseException:  # Ctrl-C, SIGTERM or SIGHUP: the stories in flight go to Backlog and their claims go, then the stop goes on
        stopped = True
        unfinished = {i["number"]: i for i in [*running.values(), *committed.values()]}
        reasons = {}
        for fut, batch in landing.items():  # the batch in flight is waited for, so a story it lands is not put back on Ready
            try:
                rows = fut.result()
            except BaseException:
                rows = [(issue, "crashed", "") for issue, _ in batch]
            for issue, status, _ in rows:
                if status == "refused":
                    reasons[issue["number"]] = "its landing was refused"
                if status == "closed":
                    state["closed"].append(issue["number"])
                    unfinished.pop(issue["number"], None)
        stop_builders(io, unfinished, reasons)
        say(f"Drain stopped: {len(unfinished)} building stories released to Backlog. Their builders are not waited for.")
        raise
    finally:
        pool.shutdown(wait=not stopped)
        lander.shutdown(wait=not stopped)
    if state.get("stuck") and io.agent != "headsdown":  # a heads down run settles its own stopped stories between drains
        attempt(lambda: settle_stuck(io, state, say))
    if limited(state):
        say(f"Drain stopped for the usage limit: {agent_loop.USAGE_LIMIT_REASON}, so no new builder started.")
    say(f"Drain done: {len(state['closed'])} stories closed, {len(state['stops'])} blocked, {state['sessions']} sessions, {state['tokens']:,} tokens.")
    if not state["sessions"] and not state["closed"]:
        waits_on = " ".join(filter(None, (run_end_reason(io, state, 0), skipped_summary({n: k for n, k in skipped.items() if n not in state["closed"]}, io.repo.name).strip())))
        say(f"Idle pass: no session started. {waits_on or 'No open story is ready to build.'}")
    return 0


def settle_stuck(io, state: dict, say) -> None:
    """Have a second reviewer settle each story this run stopped as stuck, as a heads down run settles a stopped story. The run's other stopped stories are marked seen, so none is judged."""
    from lib import settle_stopped  # it imports this module
    since = min(state["stuck"].values())
    repo = {"name": io.repo.name, "path": str(io.repo), "slug": io.slug}
    repo["seen"] = {str(n): rows[-1].get("at") for n, rows in settle_stopped.stopped_stories(repo, since).items() if n not in state["stuck"]}
    settle_stopped.settle({"start": since, "repos": [repo]}, repo, io, lambda *_: not (past_end(io, state) or at_cap(state)), say=say)


def attempt(*effects) -> None:
    """Run each best-effort effect in order, so one that fails never stops the next."""
    for effect in effects:
        try:
            effect()
        except Exception:
            pass


def local_claims(slug: str) -> list[int]:
    """The story numbers of `slug` that hold a runner's local claim: each is a claim a runner's process left behind, or one whose release comment is still to be posted.
    Any other claim under another agent is a chat session's, which only ages out."""
    prefix = f"{slug}#"
    return sorted(int(key[len(prefix):]) for key, mine in claims.read_claims().items()
                  if key.startswith(prefix) and key[len(prefix):].isdigit() and (mine.get("agent") == "drain" or mine.get("release")))


def take_run(io, slug: str, who: str, say=print) -> bool | None:
    """Take the repo's run lock, or join the run that holds it; True when this process now holds the run, and a live holder is named with nothing started.
    A dead holder's lock is taken over, its claims released and its In Progress cards returned to Ready, in one line; None when OliverCode may write nothing in the repo, with one line saying why."""
    if why := run_lock.stop_refusal(slug):
        say(why)
        return None
    if why := io.write_refusal():
        say(f"Refused: no run starts for {slug}: {why}.")
        return None
    now = time.time()
    held, taken, why = run_lock.acquire(slug, who, now)
    if held:
        say(f"No second run starts for {slug}: {run_lock.describe(held, now)} It reads the board each pass, so every open story joins its queue in priority order.")
        return False
    said = [f"Took over the run lock for {slug} from {taken.get('who')}, because {why}. The queue resumes from the board."] if taken else []
    # no live run holds the repo, so every claim a runner left is stale,
    # unless the run that handed over still finishes its stories
    left = {*(taken.get("building") or []), *local_claims(slug)}
    stale = [] if (finishing := run_lock.finisher(slug)) else sorted(left)
    if released := [n for n in stale if io.release(n) is not False]:  # a release that cannot be posted says so itself
        said.append(f"Released the claims no run holds: {', '.join(f'#{n}' for n in released)}.")
    back = [] if finishing else [i["number"] for i in io.list_open() or [] if i.get("status") == "In Progress" and not io.claimed(i)]  # the dead run's cards
    for n in back:
        io.set_card(n, {"status": "Ready"})
    if back:
        io.send_cards()
        said.append(f"Returned the cards no run builds to Ready: {', '.join(f'#{n}' for n in back)}.")
    if said:
        say(" ".join(said))
    if not run_lock.building_elsewhere(slug):  # another repo's live run keeps its levels
        limits.state_file().unlink(missing_ok=True)  # this run starts from the pins
    return True


def slug_of(repo: Path) -> str:
    """The repo whose issues are read: a fork inherits upstream's config file, so the origin remote names it (#754, #1012)."""
    cfg = backlog_config(repo)
    slug = f"{cfg['repoOwner']}/{cfg['repoName']}"
    origin = backlog_setup.origin_owner_name(repo)
    if origin and f"{origin[0]}/{origin[1]}".lower() != slug.lower():
        return f"{origin[0]}/{origin[1]}"
    return slug


def is_engine(repo) -> bool:
    """True when the runner must refuse `repo`: any OliverCode checkout, unless this machine's settings name an engineBranch (#1278, #1293)."""
    return not local_config.is_maintainer() and agent_loop.is_engine_repo(repo)


ENGINE_REFUSAL = "Refused: this is the OliverCode engine repository. Engine changes are the owner's and land on staging."


def detach(argv: list[str], repo: Path, spawn=subprocess.Popen, env: dict | None = None) -> int:
    """Start this drain again as its own session with its output in a log, so it outlives the chat or terminal that started it.
    Python runs unbuffered, so a line is in the log as soon as the drain says it."""
    log = saved_state.path(f"logs/drain-{repo.name}.log")
    log.parent.mkdir(mode=0o700, exist_ok=True)
    agent_loop.roll(log)
    with open(log, "a", encoding="utf-8") as out:
        spawn([sys.executable, "-u", str(OC_ROOT / "scripts" / "olivercode"), "drain", *argv, "--foreground"], stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True, env=env)
    print(f"Drain started for {repo.name} in its own process. Log: {out.name}. Ask where are we, or run `olivercode where {repo.name}`.")
    return 0


def parse_args(argv: list[str]) -> dict | None:
    """The options of a `drain` command, or None when it would print its use: a plain drain of one repo, a heads down run of one or more repos with `--hours`, or `--stop` with an optional `--now`.
    `repos` holds the repos in the order named, and each option given sits under its name without the dashes."""
    if argv.count("--stop") == 1:  # `--stop`, or `REPO --stop`, each with an optional `--now`
        named = [a for a in argv if a not in ("--stop", "--now")]
        if len(named) <= 1 and argv.count("--now") <= 1 and not any(a.startswith("-") for a in named):
            return {"repos": named, "stop": True, "now": "--now" in argv}
    args, options = list(argv), {"repos": []}
    while args:
        arg = args.pop(0)
        if not arg.startswith("-"):
            options["repos"].append(arg)
        elif arg in ("--foreground", "--no-cap"):
            options[arg[2:].replace("-", "_")] = True
        elif arg not in ("--parallel", "--hours", "--cap", "--goal") or not args or args[0].startswith("--"):
            return None
        elif arg == "--goal":
            options["goal"] = args.pop(0)
        else:
            try:
                number = (int if arg == "--parallel" else float)(args.pop(0))
            except ValueError:
                return None
            if not 0 < number <= MOST:  # also refuses nan
                return None
            options[arg[2:]] = number
    if "goal" in options or "hours" in options:  # a goal alone is a drain to zero, with no end time
        options.setdefault("hours", None)
        options.setdefault("cap", None)
        fits = options["repos"] and not options.keys() & {"parallel", "foreground"} and not ("no_cap" in options and options["cap"])
    else:
        fits = len(options["repos"]) == 1 and "no_cap" not in options
    return options if fits else None


def command_drain(argv: list[str], io_factory=Io, sleep=time.sleep, exit_now=os._exit, spawn=subprocess.Popen) -> int:
    """`drain REPO` works the repo's open stories with headless builders, or hands several repos to a heads down run with `--hours`."""
    if (options := parse_args(argv)) is None:
        print(f"Usage: {cli.usage_line('drain')}")
        return 2
    from lib import cmd_headsdown  # it imports this module, so the import waits until a drain command runs
    if "stop" not in options and (why := run_lock.stop_refusal()):
        print(why)
        return 1
    if "stop" in options or "hours" in options:
        run = cmd_headsdown.Io()
        run.spawn = spawn
        if "stop" in options:
            repo = resolve_repo(options["repos"][0]) if options["repos"] else None
            if options["repos"] and not repo:
                print(f"Refused: {options['repos'][0]} is not a repo with docs/backlog-config.json.")
                return 1
            return cmd_headsdown.stop(run, options["now"], slug_of(repo) if repo else "")
        return cmd_headsdown.start(options["repos"], options["hours"], options["cap"], options.get("goal", ""), io=run, no_cap=options.get("no_cap", False))
    name = options["repos"][0]
    repo = resolve_repo(name)
    if repo is None:
        print(f"Refused: {name} is not a repo with docs/backlog-config.json.")
        return 1
    if is_engine(repo):
        print(ENGINE_REFUSAL)
        return 1
    by_run = os.environ.get(END_ENV) == str(cmd_headsdown.end_path())  # the heads down run started this drain
    config = repo / BACKLOG_CONFIG
    # shortcut: a repo with a local config is not checked, check the two merged when placeholders are seen to get past one.
    if not by_run and config.is_file() and not (repo / LOCAL_BACKLOG_CONFIG).is_file():
        try:
            unset = not (backlog_setup.load_config(config) or {}).get("projectId")
        except backlog_setup.SetupError as error:
            print(f"Refused: {error}")
            return 1
        if unset:
            print(f"Refused: {name} has no board yet, because {BACKLOG_CONFIG} names no Project or still holds the example's placeholders. "
                  f"Run `olivercode backlog-setup {shlex.quote(str(repo))} --apply`, then drain it again.")
            return 1
    slug = slug_of(repo)
    if not by_run and any(r["slug"] == slug for r in cmd_headsdown.active(time.time()).get("repos", [])):
        print(f"Refused: the heads down run in progress names {slug} and starts that repo's drains itself. Stop the run with `olivercode drain --stop`.")
        return 1
    if "foreground" not in options:
        return detach(argv, repo, spawn)
    io, pid = io_factory(repo, slug, parallel=options.get("parallel")), os.getpid()
    on_main = threading.current_thread() is threading.main_thread()  # signal handlers can only be set on the main thread
    previous = {signal.SIGTERM: signal.signal(signal.SIGTERM, _stop_signal())} if on_main else {}
    if on_main and signal.getsignal(signal.SIGHUP) == signal.SIG_DFL:  # nohup's ignore stays
        previous[signal.SIGHUP] = signal.signal(signal.SIGHUP, _stop_signal(mute=True))
    code, state, ran, restart, began = 0, new_state(), False, False, time.time()
    state["end_file"] = os.environ.pop(END_ENV, "")  # taken out, so no builder or validation this run starts inherits it
    carried_stops = {int(n): row for n, row in json.loads(os.environ.pop(STOPPED_ENV, "{}")).items()}
    state["carried"] = {n: mark for n, (mark, *_) in carried_stops.items()}
    state["stops"], state["texts"] = {n: Stop(*stop) for n, (_, *stop) in carried_stops.items()}, dict(state["carried"])
    carried = json.loads(os.environ.pop(SPEND_ENV, "{}"))
    if not by_run:
        state["spend"] = {"repos": [{"slug": slug}], "start": carried.get("start", time.time()), "spent": 0.0, "partial": False,
                          "cap": options.get("cap", cli.SPEND_CAP)}
        state["counted"] = set()
        spend_record.read_spend(state["spend"], state["counted"])
        state["spend"]["spent"] = max(state["spend"]["spent"], carried.get("spent", 0.0))  # a row the run log rolled away stays counted
    try:
        if not (taken := take_run(io, slug, f"drain {repo.name}")):
            return 1 if taken is None else 0
        ran = True
        io.hand_off = lambda st, held: hand_off(argv, repo, slug, pid, st, spawn, held)
        with run_lock.Heartbeat(slug, pid, also=getattr(io, "refresh_claims", None)):
            code = drain(io, state, sleep=sleep)
            while code == 0 and run_lock.release(slug, pid):  # a story another thread queued as this run ended is worked before the lock goes
                code = drain(io, state, sleep=sleep)
            # a new run would only meet the usage limit again or start nothing, and a handed run
            # started its own
            restart = (code == 0 and bool(state.get("moved")) and not limited(state)
                       and not past_end(io, state) and not at_cap(state) and not run_lock.stopping(slug, pid)
                       and not state.get("handed"))
    except KeyboardInterrupt:  # drain has released its claims and said so; the lock goes in the finally below
        code = 130
    finally:
        state["owner_stopped"] = run_lock.stopping(slug, pid)  # read before the lock goes
        run_lock.release(slug, pid)
        if ran:
            if restart or state.get("handed"):  # before the run-end row, where `watch` stops
                agent_loop.log_stage(f"run-{repo.name}", repo.name, "restarting",
                                     reason=f"OliverCode moved from {state['head'][:8]} to {state['moved'][:8]}, so the drain starts again on the new code.")
            why = run_end_reason(io, state, code)  # `watch --until-exit` prints it
            left = {n: text for n, text in state["why"].items() if n not in state["closed"]}
            limit = {"usage_limit": True, **({"reset": state["reset"]} if "reset" in state else {})} if limited(state) else {}
            pace = slowdowns.run_pace(len(state["closed"]), began, slug, state["sessions"])
            agent_loop.log_stage(f"run-{repo.name}", repo.name, "run-end", slug=slug, **pace,
                                landed=len(state["closed"]), stopped=len(blamed(state)),
                                **({"waiting": len(state["waiting"])} if state.get("waiting") else {}),
                                **({"reason": why} if why else {}), **({"skipped": left} if left else {}), **limit,
                                **({"carried": len(state["carried"])} if state["carried"] else {}))
            # the new drain claims at once, and the drain that ends without a restart runs both
            if not restart and not state.get("handed"):
                if code != 130 and not sys.exc_info()[0]:  # a stopped or crashed run leaves it to the daily job
                    clear_leftovers(io)
            landed, retry = len(state["closed"]) + len(state.get("waiting", ())), len(blamed(state)) + len(state.get("base", ()))
            count = f"{landed} {'story' if landed == 1 else 'stories'} landed.{waiting_line(state)}"
            stops = " ".join(filter(None, (limit_stop(state) if limited(state) else "", state.get("capped"))))
            ended = f"{stops} {count}" if stops else f"Done: {count} {retry} will try again."
            if state.get("disk"):
                ended += f" The disk is nearly full: {state['disk']} free."
            ended += slowdowns.pace_said(pace)
            skipped = {n: k for n, k in state["skipped"].items() if n not in state["closed"]}
            if not state.get("handed"):  # the drain on the new code tells the owner when it ends
                drain_io.notify(cmd_status.banner(time.time(), began, (len(state["closed"]), len(blamed(state)), len(skipped)), [], f"{ended}{skipped_summary(skipped, repo.name)}"))
        if code == 130:
            run_scope.stop_all()  # the exit below runs no finally block, so a builder's processes and temp folder end here
        drain_io.announcer = None
        for sig, handler in previous.items():  # put back after stop_all, so a second hangup cannot end the process while it works
            signal.signal(sig, handler)
    if code == 130:  # builder threads would hold the exit until their sessions end, so a stopped run ends the process here
        sys.stdout.flush()
        sys.stderr.flush()
        exit_now(130)
    if restart:  # the lock is gone, so the new process can take it
        return start_again(argv, repo, state, spawn)
    return code


def start_again(argv: list[str], repo: Path, state: dict, spawn) -> int:
    """Start the drain on the new code with the stopped stories, the end time and the spend."""
    ends = {END_ENV: state["end_file"]} if state["end_file"] else {}
    stopped = {n: [state["texts"][n], *stop] for n, stop in state["stops"].items()}
    spend = {k: state["spend"][k] for k in ("start", "spent")} if "spend" in state else None
    spent = {SPEND_ENV: json.dumps(spend)} if spend else {}
    env = {**os.environ, **ends, **spent, STOPPED_ENV: json.dumps(stopped)}
    return detach([a for a in argv if a != "--foreground"], repo, spawn, env=env)


def hand_off(argv: list[str], repo: Path, slug: str, pid: int, state: dict, spawn, held=()) -> bool:
    """Let the drain on the new code take the lock and the free slots now, while this run finishes its builders.
    False while an earlier drain still finishes, since the lock counts one finishing drain's builders."""
    if run_lock.finisher(slug) or run_lock.stopping(slug, pid):  # a stopped drain hands nothing on
        return False
    run_lock.hand_off(slug, pid, held)
    agent_loop.log_stage(f"run-{repo.name}", repo.name, "handing-off",
                         reason=f"OliverCode moved to {state['moved'][:8]}, "
                                "so a drain on the new code starts now.")
    start_again(argv, repo, state, spawn)
    return True
