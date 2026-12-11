"""One story's build, land and close within a drain, and the stops that end it."""

from __future__ import annotations

import re
import threading
from datetime import datetime
from pathlib import Path

from lib import agent_loop, cmd_dispatch, drain_io, gh_budget, local_config, placement, run_scope
from lib.drain_io import FINDING, HELD, REFUSED, NotTheStorys

def is_audit(issue: dict) -> bool:
    """An audit story: its title starts with Audit and it names the audit skill."""
    return (issue.get("title") or "").lower().startswith("audit") and "audit skill" in (issue.get("body") or "").lower()


IDLE = "Drain stopped for the owner:"  # how the comment on a story whose rounds changed nothing starts
POLICY = "Stopped by the policy"  # how the comment, and so the stopped row, of a story a policy ask stopped starts
SAVED = "Builder stopped without landing, and its work is kept on branch"  # how the comment on a story with saved partial work starts
WAYS_OUT = ("Your commit was refused. Fix it in this round, by one of two ways: restore each removed assertion in the file and test named, or add the "
            "`Removes assertions: file::test` (or `Removes tests:`) line that names it to the story, which you do by ending your reply with that line, with the file in the Files area.")  # the builder's one second round
PINS_OUT = ("Your commit was refused as unproven: a new test passes on the base. If it guards "
            "behavior that already worked, end your reply with a `Pins behavior: file::test` "
            "line for each such test, and the drain adds it to the story.")
NO_RUN_OUTPUT = "Your report has no line starting `Run output:`. Run the story's own tests and paste the real output on such a line, and for a removed name paste the output of a search that finds no trace of it on another."
UNPROVEN = "Your report was not accepted. For each scenario below, run it now and paste the real output on a line starting `Run output:`."
AGAIN = "Your last build of this story stopped, and this is its one more round in this run. Fix what stopped it. The stop:"  # the brief of a stopped story's one retry
SPEND_LOCK = threading.Lock()  # builder threads and the drain's loop each read the spend, and no row may count twice


def past_end(io, state: dict, say=print) -> bool:
    """True once the time in the run's end-time file has passed. Each call reads the file again, so a moved time counts at the next check. A file
    that cannot be read or holds no time leaves the last time read in force, and the run says so once. A run with no end-time file never ends this way."""
    if not (path := state.get("end_file")):
        return False
    try:
        at = datetime.fromisoformat(Path(path).read_text(encoding="utf-8").strip())
        state["end"] = at.replace(tzinfo=at.tzinfo or local_config.zone()).timestamp()
    except (OSError, ValueError, OverflowError) as exc:
        if not state.get("end_unread"):
            state["end_unread"] = True
            say(f"The end time was not read from {path}: {exc}. The last time read, if any, still holds.")
    return "end" in state and io.now() >= state["end"]


def at_cap(state: dict, say=print) -> str:
    """The sentence that says the drain reached its cap, with the spend recorded since it started, else "". The first call that finds it so says
    it. A heads down run's drain holds no spend record, so only the run's cap applies to it."""
    if not (record := state.get("spend")):
        return ""
    from lib import cmd_headsdown, cmd_status  # both import cmd_drain, which imports this module
    with SPEND_LOCK:
        cmd_headsdown.read_spend(record, state["counted"])
        if record["cap"] and record["spent"] >= record["cap"]:
            first = "capped" not in state
            state["capped"] = f"{cmd_headsdown.CAP_REACHED} ${record['spent']:.2f} of ${record['cap']:.2f} ({cmd_status.PRICE_NOTE})."
            if first:
                say(f"No new story starts. {state['capped']}")
    return state.get("capped", "")


def limit_stop(state: dict) -> str:
    """The notification's sentence for a drain that stopped at a usage limit, with the reset when one was read. It promises no restart."""
    resets = f", which resets {local_config.local_time(state['reset'], '%b %-d at %-I:%M %p %Z')}" if "reset" in state else ""
    return f"Drain stopped at the Claude usage limit{resets}."


class CloseRefused(RuntimeError):
    """complete_story.py refused the close of a landed story. The story stays open with the gate's message on it."""


class CloseWaits(CloseRefused):
    """GitHub's write limit stopped the close of a landed story. Nothing is commented or logged: the story waits in state["waiting"] for the limit's end."""

    def __init__(self, reason: str, held: tuple):
        super().__init__(reason)
        self.held = held  # (worktree, why, stage), what the later close needs


def land_and_close(io, worktree: Path, n: int) -> tuple[bool, str]:
    """The sequence after a passing builder: land the worktree's new commits, or accept an earlier landing when the worktree has none, then close
    through complete_story.py with no model call. New commits land first, so an older commit on main that names the story never stands in for them.
    Returns (landed, why or the blocker). A refused close comments the gate's message on the story and raises CloseRefused."""
    if io.commits(worktree) > 0:
        if blocker := io.checkout_blocker():  # the checkout gained an edit since the run began, so nothing lands until the owner clears it
            return False, blocker
        ok, why = io.land(worktree, n)
        if not ok:
            return False, f"Landing failed: {why}"
        if not io.landed(n):  # the story closes only on a commit that origin's default branch holds
            return False, f"Landing reported success but no commit for (#{n}) is on the default branch: {why}"
    elif io.landed(n):
        why = "already on the default branch"
    else:
        return False, "The builder finished with no commit on the branch."
    finish(io, worktree, n, why)
    placement.remove_landed(worktree)  # the story landed, so its clean folder goes in the same step; git refuses the main checkout
    return True, why


def finish(io, worktree: Path, n: int, why: str, stage: str = "landed") -> None:
    """Close a landed story, or with stage "met" one whose report a reader passed, through complete_story.py, which accepts a commit on the engine branch as well as the default branch.
    A refused close comments the gate's message, logs its one stopped row and raises CloseRefused."""
    closed, reason = io.close_by_script(worktree, n, why, stage=stage)
    if not closed and "installed checkout" in reason and io.update_checkout():  # the checkout lacked the commit: update it and close once more
        closed, reason = io.close_by_script(worktree, n, why, stage=stage)
    if not closed and gh_budget.is_limit(reason):  # a story that landed is not a failure of the story: it closes when the limit ends
        raise CloseWaits(reason, (worktree, why, stage))
    repeat = False
    if not closed and "installed checkout" in reason and (blocker := io.checkout_blocker()):  # an update that changed nothing means an edit: ask the owner once and name the file
        reason, repeat, io.checkout_held = blocker, getattr(io, "checkout_held", False), True  # a repeat adds no second "left open" line
    if not closed:
        if not repeat:
            io.comment(n, f"Close refused by complete_story.py: {reason}")
            io.stopped(n, f"Close refused: {reason}")  # the refusal is the reason status shows, and bug intake reads its prefix
        # no notification: the gate's message stays in the comment and the stopped row
        raise CloseRefused(reason)


def close_held(io, state: dict, say=print) -> None:
    """Close the landed stories the write limit held, in the order they landed, once the limit's time has passed. The first refusal by the limit stops the pass."""
    for n, (worktree, why, stage) in list(state.get("waiting", {}).items()):
        if gh_budget.blocked_until("rest"):
            return
        try:
            finish(io, worktree, n, why, stage)
        except CloseWaits:
            return
        except CloseRefused as exc:  # finish has commented and logged the refusal
            state["blocked"].append(n)
            say(f"Left open #{n}: {exc}")
        else:
            state["closed"].append(n)
            placement.remove_landed(worktree)
        del state["waiting"][n]
        io.release(n)


def restart_hold(io, state: dict, say) -> str:
    """The warning that a restart of the computer is required, or "" when it is not. It is read only while memory pressure is at warning or worse,
    said once and kept as the one owner line until a reading is clear (#2157)."""
    from lib import health_machine, maintain
    low = (health_machine.memory_pressure()[0] or 0) >= health_machine.LOW
    need = health_machine.restart_text(health_machine.memory_report()[0]) if low else ""
    if state.get("restart_on") is not bool(need):
        state["restart_on"] = bool(need)
        maintain.sync_restart(need)
        if need:
            say(f"No builder starts: {need}")
    return need


class _Declaring:
    """The builder's io for one story. After a fix round, the reply's lines the brief asked
    for join the story: Removes lines after WAYS_OUT, Pins behavior lines after PINS_OUT."""

    def __init__(self, io):
        vars(self)["io"] = io

    def __getattr__(self, name):
        return getattr(self.io, name)

    def __setattr__(self, name, value):  # state the story sets on io stays on io
        setattr(self.io, name, value)

    def build(self, issue: dict, worktree, note: str) -> dict:
        out = self.io.build(issue, worktree, note)
        if note.startswith((WAYS_OUT, PINS_OUT)):
            weak = note.startswith(WAYS_OUT)
            ask = r"\s*Removes (tests|assertions):" if weak else r"\W*Pins behavior:"
            lines = out.get("summary", "").splitlines()
            self.io.declare(issue["number"], [x.strip() for x in lines if re.match(ask, x, re.I)])
        return out


def work_story(io, issue: dict, state: dict, queue) -> tuple[bool | None, int]:
    """Drive one story to landed, restarting a crashed or timed-out builder once on the same worktree. Returns (closed, tokens used here). A story that did not land is left open on Ready, and the claim is released on every exit. Each builder takes one story, so no commit carries two stories' work.
    The builder's slot ends at its commit: the story is handed to `queue`, the landing queue, closed comes back None and the claim stays until the queue settles it."""
    n, handed = issue["number"], False
    fix = state.get("fix", {})
    if fix.get(n, "").startswith(AGAIN) and "RESULT unproven-test" in fix[n]:  # pins way out
        fix[n] = fix[n].replace(AGAIN, PINS_OUT, 1)
    try:
        closed, used = _work_story(_Declaring(io), issue, state, queue)
        handed = closed is None
        if closed is False:
            io.keep_open(n)  # a story that did not land stays open with its card in Ready
        return closed, used
    except NotTheStorys as exc:
        put_back(io, state, n, exc)
        return False, 0
    except CloseWaits as exc:
        state.setdefault("waiting", {})[n] = exc.held
        handed = True  # the claim stays until the close settles, so no other session takes a landed story
        return False, 0
    except CloseRefused:  # a refused close leaves the story with the gate's message and its one stopped row
        return False, 0
    finally:
        if not handed and n not in state.get("again", {}) and not run_scope.stopped():  # a stopped drain has released its claims already, and the drain settles a retry's claim
            io.release(n)


def put_back(io, state: dict, n: int, exc: NotTheStorys) -> None:
    """Record a story whose failed validation it did not cause, comment the reason and the line and put the story back on Ready. No builder restarts for it, and this run does not take it again."""
    state.setdefault(exc.key, {})[n] = str(exc)
    io.comment(n, f"Drain stopped: {exc.cause}, so this story counts no failure. Line: {exc}")
    io.keep_open(n)


def held_comment(worktree: Path, finding: str, earlier: str = "") -> str:
    """The one comment a held story gets: that nothing was pushed, where the branch is kept, and the finding itself. An earlier finding
    goes ahead of FINDING, so the next build reads back only the latest."""
    before = f"\n\nEarlier finding:\n{earlier[:2000]}" if earlier else ""
    return f"{HELD}, so nothing was pushed. The branch is kept in {worktree} and the story goes back to Ready.{before}{FINDING}{finding[:2000]}"


def policy_stop_comment(stop: dict) -> str:
    """The one comment a policy-stopped story gets: the rule and gate, the last finding, the file it named and the one next action."""
    return (f"{POLICY}, so drain starts no restart: {stop['rule']} answered this builder's commit with ask, and a headless session cannot answer it.\n"
            f"- Gate: {stop['gate'] or 'none'}\n"
            f"- Last finding: {stop['finding'] or 'none'}\n"
            f"- File: {stop['file'] or 'none named'}\n"
            f"- Command: {stop.get('command') or 'none logged'}\n"
            "- Next: run the diagnosing-bugs loop on the gate's finding, then return this story to Ready.")


def policy_stopped(io, n: int, worktree: Path) -> bool:
    """True when a policy ask stopped the builder, after commenting why and queuing the owner: the ask answers a headless builder with no one to
    answer it, so a restart would hit the same ask. A builder that got past its ask and committed is not stopped by it: its commit lands,
    or its landing failure is the reason."""
    if io.commits(worktree) > 0:
        return False
    stop = io.policy_stop(n, worktree)
    if stop:
        io.comment(n, policy_stop_comment(stop))
        io.queue_owner(n, stop)
        return True
    return False


def _precheck(io, issue: dict, state: dict) -> tuple[Path | None, bool]:
    """The worktree to build the story in, or None and its closed value when no builder starts."""
    n = issue["number"]
    if lead := io.landed_lead(issue):  # a fresh build would repeat it on main; the owner decides
        return None, _stop(io, n, f"Not built: commit {lead[0][:12]} ({lead[1]}) on the default "
                           "branch changed this story's files, so its work most likely landed "
                           "under that story. The owner decides whether this story closes.")
    if not io.pending(n) and io.landed(n):  # landed with no unlanded work, so it closes unbuilt
        finish(io, io.repo, n, "already on the default branch")
        return None, True
    if io.validation() is None:  # no builder starts in a repo that nothing can validate
        return None, _stop(io, n, f"Drain blocked: {agent_loop.NO_VALIDATION}")
    try:
        return io.worktree(n), False
    except RuntimeError as exc:
        return None, _stop(io, n, f"Drain blocked: the worktree was not created: {exc}")


def _stop(io, n: int, comment: str) -> bool:
    """Comment why the story stops, and return its closed value."""
    io.comment(n, comment)
    return False


def _audit_note(io, n: int, worktree: Path, state: dict) -> str:
    """The runner starts the readers a builder cannot, and the builder reports their findings."""
    texts, unread = io.read_waves(worktree)
    findings = state.setdefault("findings", {})  # kept, since a retry finds no file pending
    if any(texts) or unread or n not in findings:
        note = "Reader findings from the runner's waves:\n\n"
        note += "\n\n".join(t for t in texts if t)[:cmd_dispatch.EXCERPT_CHARS]
        note += ("\n\nThe runner marked the files read in docs/AUDITED.txt, "
                 "so commit that file by path with the report.")
        if unread:
            left = ", ".join(unread)
            io.comment(n, "Audit readers left these files unread, "
                          f"so they stay pending in the ledger: {left}")
            note += ("\n\nUnread, so claim no full coverage and end the report with a "
                     f"Deferred line naming them: {left}")
        findings[n] = note
    return findings[n]


def _work_story(io, issue: dict, state: dict, queue) -> tuple[bool | None, int]:
    n = issue["number"]
    worktree, closed = _precheck(io, issue, state)
    if worktree is None:
        return closed, 0
    note = _audit_note(io, n, worktree, state) if is_audit(issue) else ""
    fix = state.get("fix", {}).pop(n, "")  # the drain's brief for a stopped story's one retry
    once = {"fix"} if fix else set()  # the free rounds already used
    note = "\n\n".join(t for t in (fix, note) if t)
    return _rounds(io, issue, worktree, state, queue, note, once)


def _rounds(io, issue: dict, worktree: Path, state: dict, queue,
            note: str, once: set) -> tuple[bool | None, int]:
    """Build until a round gives a result, with one restart after a crash or a timeout."""
    n, tokens, tries = issue["number"], 0, 0
    while tries < 2:
        if tries and (why := _no_restart(io, state, n)):  # a later run's builder finds the work
            return _stop(io, n, f"Drain stopped: {why}, so the builder was not restarted. "
                                f"Last reason: {note}"), tokens
        state["sessions"] += 1
        out = io.build(issue, worktree, note)
        tokens += out.get("tokens", 0)
        try:
            result = _outcome(io, issue, worktree, state, queue, out, once)
        except CloseRefused:  # work_story logs no second row, so the tokens are counted here
            state["tokens"] += tokens
            raise
        if not isinstance(result, tuple):
            return result, tokens
        note, free = result
        tries += not free
    if saved := io.save_work(worktree, n):  # the comment names where the work is, for a split
        return _stop(io, n, f"{SAVED} story/{n} on this computer, which no drain lands by itself.\n"
                            f"- Stop reason: {note}\n- Files changed: {', '.join(saved)}"), tokens
    return _stop(io, n, "Drain blocked: the builder crashed or timed out again after its one "
                        f"restart. Last reason: {note} Worktree: {worktree}"), tokens


def _no_restart(io, state: dict, n: int) -> str:
    """Why this run restarts no builder, else ""."""
    if over := "end time" if past_end(io, state) else "spending cap" if at_cap(state) else "":
        return f"the {over} was reached"
    if state.get("limited"):  # another session met the limit, so this story counts no failure
        state["limited"].append(n)
        return f"{agent_loop.USAGE_LIMIT_REASON} in another session"
    return ""


def _outcome(io, issue: dict, worktree: Path, state: dict, queue, out: dict, once: set):
    """One round's result: the story's closed value (None once queued to land), or a tuple of
    the next round's note and whether that round is free of the restart."""
    n = issue["number"]
    if out.get("no_commit") and not io.policy_stop(n, worktree):  # the work may already be met
        report = out.get("summary", "").strip()
        verdict = io.read_report(issue, worktree, report)
        if verdict["verdict"] == "pass":
            return _met(io, n, worktree, report, state)
        if verdict["verdict"] == "findings":
            return _unproven(io, n, report, verdict["text"], once)
        out = ({**verdict, "done": False,
                "reason": f"{agent_loop.USAGE_LIMIT_REASON}: {verdict['text']}"}
               if verdict.get("usage_limit") else {"done": False, "reader_failed": verdict["text"]})
    if out.get("grew"):
        return io.drop(worktree, n, out["grew"])
    if out.get("held"):  # a second findings verdict holds the story, so no restart
        return _held(io, n, worktree, state, out)
    if out.get("reader_failed"):  # no finding, so the comment never starts with HELD
        return _stop(io, n, "Drain stopped: reader failed, so nothing was pushed. The branch is "
                            f"kept in {worktree} and the story goes back to Ready. "
                            f"{out['reader_failed']}")
    if out.get("refused"):
        return _refused(io, n, out["refused"], once)
    if out.get("usage_limit"):
        return _limited(io, n, state, out)
    if out.get("fatal"):  # a reason a restart cannot fix
        return _stop(io, n, f"Drain blocked: {out['reason']}")
    if out["done"]:
        return _done(io, issue, worktree, state, queue, out, once)
    return _unlanded(io, n, worktree, state, out, out["reason"])


def _met(io, n: int, worktree: Path, report: str, state: dict) -> bool:
    """Close a story a fresh reader passed as already met."""
    try:
        finish(io, worktree, n, report, stage="met")
    except CloseRefused:  # a rebuild would meet the same refusal, so it waits in Backlog
        io.set_card(n, {"status": "Backlog"})
        raise
    return True


def _unproven(io, n: int, report: str, finding: str, once: set):
    """The first findings verdict on a report goes back to the builder; the second stops it."""
    if "fix" not in once:
        once.add("fix")
        return f"{UNPROVEN}\n\n{finding[:2000]}", True
    io.saved.add(n)
    return _stop(io, n, f"{IDLE} its builder left no commit on the branch, and the fresh reader "
                        "did not pass the report as proof that the work is already met.\n\n"
                        f"Unproven:\n{finding[:2000]}\n\n"
                        f"The builder's report:\n{report[:2000] or 'none'}")


def _held(io, n: int, worktree: Path, state: dict, out: dict) -> bool:
    held = held_comment(worktree, out["held"], out.get("earlier", ""))
    state.setdefault("again", {})[n] = f"{AGAIN}\n\n{held}"  # the drain may build it once more
    return _stop(io, n, held)


def _refused(io, n: int, refused: str, once: set):
    """The first refusal goes back to the builder, which keeps the story In Progress; a later one
    parks it as a refused landing does, with no reader paid."""
    if "fix" not in once:
        once.add("fix")
        word, _, text = refused.partition("\n\n")  # the gate names the check that refused
        return f"{WAYS_OUT if word == 'weakened-test' else AGAIN}\n\n{text}", True
    io.saved.add(n)
    return _stop(io, n, f"Drain blocked: Landing failed: {REFUSED} {refused}")


def _limited(io, n: int, state: dict, out: dict) -> bool:
    """The story goes back to Ready unblocked, and the drain starts no new builder."""
    state.setdefault("limited", []).append(n)
    if "reset" in out:  # the latest reset any session named, since the run waits for it
        state["reset"] = max(out["reset"], state.get("reset", 0))
    io.comment(n, f"Drain stopped: {out['reason']}")
    drain_io.notify(limit_stop(state))
    return False


def _done(io, issue: dict, worktree: Path, state: dict, queue, out: dict, once: set):
    """Queue or land a finished round, once its report has a run output line."""
    n, summary = issue["number"], out.get("summary", "")
    if not re.search(r"^\s*(?:[-*]\s+)?(?:\*\*)?Run output:", summary, re.M):
        if "ask" not in once:  # ask once, and never send a report with no run output on
            once.add("ask")
            return NO_RUN_OUTPUT, True
        io.saved.add(n)
        return _stop(io, n, "Drain blocked: the builder's report has no line starting "
                            "`Run output:` after it was asked once.\n\n"
                            f"The builder's report:\n{summary.strip()[:2000] or 'none'}")
    if io.commits(worktree) > 0:  # the slot ends at the commit, and the landing queue lands it
        queue(issue, worktree)
        return None
    closed, why = land_and_close(io, worktree, n)
    return True if closed else _unlanded(io, n, worktree, state, out, why)


def _unlanded(io, n: int, worktree: Path, state: dict, out: dict, note: str):
    """A round that landed nothing stops the story, or spends the restart on it."""
    summary = out.get("summary", "").strip()[:2000] or "none"
    if out.get("idle"):  # no later drain rebuilds a story whose rounds changed nothing
        io.saved.add(n)
        io.comment(n, f"{IDLE} {note}\n\nThe builder's last reply:\n{summary}")
        io.queue_owner(n, {"why": "its builder's rounds changed nothing, so it waits in Backlog. "
                                  "The story comment holds the builder's last reply."})
        return False
    if policy_stopped(io, n, worktree):
        return False
    if out["done"]:  # a failed landing is neither a crash nor a timeout
        report = f"\n\nThe builder's last report:\n{summary}"  # may say why it is unfinished
        state.setdefault("again", {})[n] = f"{AGAIN}\n\n{note}{report}"  # it committed nothing
        return _stop(io, n, f"Drain blocked: {note}{report}")
    if out.get("stuck") or out.get("capped"):  # the stopped row takes this comment as its reason
        return _stop(io, n, f"Drain stopped: {note}")
    return note, False


def land_batch(io, batch: list[tuple[dict, Path]], say=print) -> list[tuple[dict, str, str]]:
    """Validate and land the committed stories of one batch, one batch at a time. Two or more first stack and pass one quick validation, which
    each story's own land reuses. A batch that fails that validation lands each story on its own, so each is validated alone and only the failing one fails.
    One story lands as it always did. Returns (issue, "closed" | "failed" | "refused" | "blameless" | "waits", note) per story, where a
    blameless story's note is the NotTheStorys that says why and a waiting story's note is the CloseWaits held tuple (worktree, why, stage)."""
    if len(batch) > 1:
        io.stack([(wt, issue["number"]) for issue, wt in batch])
    rows = []
    for issue, wt in batch:
        n = issue["number"]
        try:
            closed, note = land_and_close(io, wt, n)
            rows.append((issue, "closed" if closed else "failed", note))
        except CloseWaits as exc:
            rows.append((issue, "waits", exc.held))
        except CloseRefused:  # the refusal is already on the story with its one stopped row
            rows.append((issue, "refused", ""))
        except NotTheStorys as exc:
            rows.append((issue, "blameless", exc))
    return rows
